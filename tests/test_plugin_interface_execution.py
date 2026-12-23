"""Connected regression tests for the core entry point's execution wiring.

Covers the inline ``dispatch`` path and the detached ``__run`` worker path
through the real config, queue, dispatcher, and a stub Pi worker: agent jobs
keep the Task-status requirement, and each executed job leaves exactly one
dispatcher response whose evidence link is the native transcript when the
worker reported one (captured output otherwise). The dispatcher's first
response is the whole record.
"""

from __future__ import annotations

import importlib
import io
import json
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import cast

import pytest

from orchestra import plugin_interface
from orchestra.artifacts import Response, recall
from orchestra.config import load_orchestra_config
from orchestra.dispatcher import recorded_reasons
from orchestra.plugins import discover
from orchestra.queue import JobQueue
from orchestra.submit import Assignment, submit
from tests.test_pi_harness import STUB_PI

# Pi runtime symbols come from the discovered pi bundle's worker module,
# retrieved through the same loader production routing uses.
_pi_worker = importlib.import_module(f"{discover()['pi'].__package__}.worker")
JobExecutionNote = _pi_worker.JobExecutionNote
PiHarness = _pi_worker.PiHarness

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "pi:CLI-EXEC"
NO_STATUS_TEXT = "evidence only, no status line"
DONE_TEXT = "Task status: succeeded"


def _config_dir(tmp_path: Path, stub_script: Path) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 300\nsoft_timeout: 240\nturn_limit: 60\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    (d / "harnesses.yaml").write_text(
        "pi:\n  harness: pi\n"
        f"  command: [\"python3\", \"{stub_script}\"]\n",
        encoding="utf-8",
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: true\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


@pytest.fixture()
def stub_script(tmp_path: Path) -> Path:
    path = tmp_path / "stub_pi.py"
    path.write_text(STUB_PI, encoding="utf-8")
    return path


@pytest.fixture()
def sessions_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "sessions"
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(directory))
    return directory


def _dispatch(
    tmp_path: Path,
    stub_script: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    text: str,
) -> dict[str, object]:
    """Run one inline dispatch of the builder role; return the return line."""
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path, stub_script)))
    monkeypatch.setenv("STUB_TEXT", text)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert plugin_interface.main(["dispatch", "--session-id", SESSION, "--goal", "Build", "--role", "builder"]) == 0
    lines = [
        json.loads(line)
        for line in capsys.readouterr().out.strip().split("\n")
        if line.strip()
    ]
    return next(line for line in lines if line["type"] == "return")


def _run_detached(
    tmp_path: Path,
    stub_script: Path,
    monkeypatch: pytest.MonkeyPatch,
    assignments: list[Assignment],
) -> str:
    """Submit ``assignments`` then run the detached ``__run`` worker for them."""
    config_dir = _config_dir(tmp_path, stub_script)
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(config_dir))
    config = load_orchestra_config(config_dir)
    state = Path(config.runtime.state_dir)
    with JobQueue(state / "queue.db") as queue:
        submission = submit(state, queue, config, SESSION, assignments)
    plan = {"run_id": submission.run_id, "payloads": dict(submission.payloads)}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(plan)))
    assert plugin_interface.main(["__run", "--run-id", submission.run_id]) == 0
    return submission.run_id


def _responses(state: Path, run_id: str) -> list[Response]:
    return [
        record
        for record in recall(state, run_id)
        if isinstance(record, Response)
    ]


def test_inline_dispatch_agent_job_requires_task_status(
    tmp_path: Path,
    stub_script: Path,
    sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ret = _dispatch(
        tmp_path, stub_script, monkeypatch, capsys, text=NO_STATUS_TEXT
    )
    result = ret["return"]
    assert isinstance(result, dict)
    assert result["category"] == "hard_failure"
    assert result["jobs"][0]["status"] == "failed"
    assert "no valid Task status was returned" in json.dumps(result)


def test_detached_run_agent_job_requires_task_status(
    tmp_path: Path, stub_script: Path, sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STUB_TEXT", NO_STATUS_TEXT)
    run_id = _run_detached(
        tmp_path, stub_script, monkeypatch,
        [Assignment(goal="Build", role="builder")],
    )
    reasons = recorded_reasons(tmp_path / "state", run_id)
    job_id = f"{run_id}:1"
    assert "no valid Task status was returned" in reasons[job_id]
    with JobQueue(tmp_path / "state" / "queue.db") as queue:
        assert queue.get_job(job_id).status == "failed"


def test_inline_dispatch_records_one_response_linked_to_native_transcript(
    tmp_path: Path,
    stub_script: Path,
    sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ret = _dispatch(tmp_path, stub_script, monkeypatch, capsys, text=DONE_TEXT)
    result = ret["return"]
    assert isinstance(result, dict)
    assert result["category"] == "all_succeeded"
    run_id = str(ret["run_id"])
    records = _responses(tmp_path / "state", run_id)
    assert len(records) == 1
    native = next(sessions_dir.glob("*.jsonl"))
    assert records[0].transcript == str(native)
    assert DONE_TEXT in records[0].response


def test_inline_dispatch_adds_no_followup_record_from_harness_notes(
    tmp_path: Path,
    stub_script: Path,
    sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The dispatcher's first response is the whole record.

    A harness note pointing at a DIFFERENT transcript must not produce a
    follow-up record: the entry point never consults harness execution
    notes, so the single dispatcher response (linked to the native
    transcript) is all the run leaves behind.
    """
    monkeypatch.setattr(
        PiHarness,
        "note_for",
        lambda self, job_id: JobExecutionNote(transcript="/divergent/other.jsonl"),
    )
    ret = _dispatch(tmp_path, stub_script, monkeypatch, capsys, text=DONE_TEXT)
    run_id = str(ret["run_id"])
    records = _responses(tmp_path / "state", run_id)
    assert len(records) == 1
    assert records[0].transcript == str(next(sessions_dir.glob("*.jsonl")))


def test_run_execution_maps_every_agent_job_to_its_runtime_adapter(
    tmp_path: Path, stub_script: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent-job identification comes from the resolved plans, not a harness.

    Planning resolves every job's role to a discovered runtime, and each
    planned job is mapped to that runtime's adapter, so the dispatcher runs
    no job of this run on its default adapter.
    """
    config_dir = _config_dir(tmp_path, stub_script)
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(config_dir))
    config = load_orchestra_config(config_dir)
    state = Path(config.runtime.state_dir)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        plugin_interface, "run_dispatcher", lambda *a, **kw: captured.update(kw)
    )
    with JobQueue(state / "queue.db") as queue:
        submission = submit(
            state, queue, config, SESSION,
            [Assignment(goal="Build one", role="builder"), Assignment(goal="Build two", role="builder")],
        )
        jobs = queue.list_jobs(submission.run_id)
        plugin_interface._run_execution(config, queue, submission.run_id, jobs, dict(submission.payloads))
    agent_ids = {f"{submission.run_id}:1", f"{submission.run_id}:2"}
    assert captured["agent_job_ids"] == frozenset(agent_ids)
    assert set(cast(Iterable[str], captured["job_harnesses"])) == agent_ids