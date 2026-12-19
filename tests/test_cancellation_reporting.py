"""Requested-stop cancellation reporting, end to end over the real core.

Real boundaries: the real SQLite ``JobQueue``, the real dispatcher stop path
(sentinel watcher + ``plugin_interface.control_stop`` + ``harness.terminate``), and the real
results assembly. The only controlled boundary is the harness (a shell sleep
holds the job durably RUNNING so the stop injects into live execution, never a
run that already finished) and the controlled prompts mapping (configured
guidance is asserted as a controlled input, never pinned default prose).

The contract under test: a dispatcher-recorded requested-stop cause is
persisted at execution stop and surfaces as a distinct ``cancelled_by_request``
report category — never as ``hard_failure`` merely because a stop happened —
while genuine failures, hard timeouts, and completed successes keep their
existing classification.
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from orchestra import plugin_interface
from orchestra.artifacts import Response, recall
from orchestra.config import (
    AgentCatalog,
    ConcurrencyConfig,
    OrchestraConfig,
    RuntimeConfig,
)
from orchestra.dispatcher import recorded_reasons
from orchestra.dispatcher import run as run_dispatcher
from orchestra.queue import JobQueue
from orchestra.results import assemble, assemble_session
from orchestra.shell import ShellHarness

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "pi:CANCEL"

# Controlled prompts: the new category's hint is a controlled test input. The
# assertion asserts the FUNCTIONALITY (configured cancellation guidance is
# selected and forwarded verbatim, with no corrective-redispatch advice for
# stopped work), never repository default wording.
PROMPTS = {
    "dispatch_ack": "ack",
    "budget_intervention": "wrap up",
    "delegation_guidance": "delegate",
    "return_hint_all_succeeded": "all good",
    "return_hint_verification_disagreement": "disagree",
    "return_hint_budget_exhausted": "budget hit",
    "return_hint_hard_failure": "hard failed",
    "return_hint_cancelled_by_request": (
        "The owner requested this stop; completed work is preserved."
    ),
}


def _wait_status(queue: JobQueue, job_id: str, status: str) -> None:
    for _ in range(500):
        if queue.get_job(job_id).status == status:
            return
        time.sleep(0.01)
    pytest.fail(f"job {job_id} never reached {status!r}")


def _responses(state_dir: Path, run_id: str) -> dict[str, str]:
    return {
        r.job_id: r.response
        for r in recall(state_dir, run_id)
        if isinstance(r, Response)
    }


def _config(state_dir: Path) -> OrchestraConfig:
    """Minimal real typed config: the stop watcher reads runtime.state_dir."""
    return OrchestraConfig(
        config_dir=state_dir,
        runtime=RuntimeConfig(
            state_dir=state_dir,
            log_dir=state_dir,
            default_timeout=60,
            soft_timeout=40,
            turn_limit=20,
            concurrency=ConcurrencyConfig(global_limit=1, per_session_limit=1),
            retention_days=90,
            default_mode="off",
        ),
        catalog=AgentCatalog(default_role="shell", roles={}, model_limits={}),
        harnesses={},
        prompts={},
    )


def test_requested_running_stop_reports_cancelled_by_request(
    tmp_path: Path,
) -> None:
    """A live running job stopped by owner request persists the requested-stop
    cause durably and assembles as cancelled_by_request — connected over the
    real sentinel/stop/dispatcher/SQLite/report path, with the durable RUNNING
    overlap proving a real cancellation."""
    state = tmp_path / "state"
    state.mkdir()
    queue = JobQueue(state / "queue.db")
    running = queue.add_job(run_id="rstop", parent_session=SESSION, role="shell", model="sh")
    dependent = queue.add_job(
        run_id="rstop",
        parent_session=SESSION,
        role="shell",
        model="sh",
        prerequisites=(running.job_id,),
    )
    stop_event = plugin_interface._stop_event(_config(state), "rstop")
    worker = threading.Thread(
        target=run_dispatcher,
        args=(queue, state, ShellHarness(), "rstop"),
        kwargs={
            "global_limit": 1,
            "per_session_limit": 1,
            "payloads": {running.job_id: ["sleep", "30"]},
            "stop_event": stop_event,
        },
        daemon=True,
    )
    worker.start()
    try:
        # Real cancellation overlap: the job is durably RUNNING in SQLite when
        # the stop is issued, so the stop injects into live execution.
        _wait_status(queue, running.job_id, "running")
        result = plugin_interface.control_stop(queue, state, SESSION, "rstop")
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert result["stopped"] is True

        # Persisted end-state: existing terminal statuses are unchanged, and
        # the dispatcher-recorded cause names the requested stop — never the
        # shared hard-timeout/cancellation wording.
        assert queue.get_job(running.job_id).status == "failed"
        assert queue.get_job(dependent.job_id).status == "skipped"
        reasons = recorded_reasons(state, "rstop")
        assert reasons[running.job_id] == "failed: cancelled by request"

        # Observable report: a cancellation-only run is a truthful
        # cancellation, not hard_failure, with the configured cancellation
        # hint and no corrective-redispatch advice.
        assembled = assemble(queue, state, PROMPTS, "rstop")
        assert assembled.category == "cancelled_by_request"
        assert assembled.hint == PROMPTS["return_hint_cancelled_by_request"]
        statuses = {block.job_id: block.status for block in assembled.jobs}
        assert statuses == {running.job_id: "failed", dependent.job_id: "skipped"}
    finally:
        queue.close()


def test_stop_racing_full_completion_preserves_the_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stop signal that arrives only after every job completed must not
    discard the assembled return: the run's real outcome is delivered."""
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nlog_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 60\nsoft_timeout: 40\nturn_limit: 20\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'off'\n",
        encoding="utf-8",
    )
    # Stub pi RPC agent: answers the prompt successfully, settles, and serves
    # the transcript text request — so the CLI dispatch path runs to completion
    # without a real model (the goal travels as prompt data, never argv).
    stub = tmp_path / "stub_pi.py"
    stub.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    try:\n"
        "        msg = json.loads(line)\n"
        "    except ValueError:\n"
        "        continue\n"
        "    if msg.get('type') == 'prompt':\n"
        "        print(json.dumps({'type': 'response', 'id': msg.get('id'),"
        "                          'success': True}), flush=True)\n"
        "        print(json.dumps({'type':'message_end','message':{'role':'assistant','stopReason':'stop',"
        "'content':[{'type':'text','text':'done'+chr(10)+'Task status: succeeded'}]}}), flush=True)\n"
        "        print(json.dumps({'type': 'agent_settled', 'aborted': False}),"
        "              flush=True)\n"
        "    elif msg.get('type') == 'get_last_assistant_text':\n"
        "        print(json.dumps({'type': 'response',"
        "                          'command': 'get_last_assistant_text',"
        "                          'data': {'text': 'done'}}), flush=True)\n",
        encoding="utf-8",
    )
    (d / "harnesses.yaml").write_text(
        'shell:\n  harness: pi\n  command: ['
        f'"{sys.executable}", "{stub}"]\n',
        encoding="utf-8",
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: manual\n    harness_config: shell\n"
        '    model: "sh"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(d))

    # The fake stop event reports a requested stop only AFTER the dispatcher
    # has already run every job to completion: a pure stop-vs-completion race.
    class _LateStop:
        def is_set(self) -> bool:
            return False

        stop_requested = True

    monkeypatch.setattr(plugin_interface, "_stop_event", lambda *a, **kw: _LateStop())
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(""))

    assert plugin_interface.main(["dispatch", "--session-id", SESSION, "--goal", "true"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    returns = [line for line in lines if line.get("type") == "return"]
    assert len(returns) == 1
    payload = returns[0]
    assert payload["stopped"] is True, "the requested stop is reported truthfully"
    assert payload["return"] is not None, (
        "a stop that raced full completion preserves the assembled return"
    )
    assert payload["return"]["category"] == "all_succeeded"
    statuses = {job["status"] for job in payload["return"]["jobs"]}
    assert statuses == {"succeeded"}, "the completed job keeps its real success"


def test_session_consolidation_reports_mixed_success_and_cancellation(
    tmp_path: Path,
) -> None:
    """A session whose run succeeded alongside a requested-stop run identifies
    BOTH truthfully: the category reports the cancellation, succeeded work
    stays succeeded, and neither all_succeeded nor a failure headline hides
    either fact."""
    state = tmp_path / "state"
    state.mkdir()
    queue = JobQueue(state / "queue.db")
    ok = queue.add_job(run_id="rok", parent_session=SESSION, role="shell", model="sh")
    queue.claim_next(global_limit=4, per_session_limit=4, run_id="rok")
    queue.complete_job(ok.job_id, "succeeded")
    stopped = queue.add_job(run_id="rstop", parent_session=SESSION, role="shell", model="sh")
    queue.claim_next(global_limit=4, per_session_limit=4, run_id="rstop")
    queue.complete_job(stopped.job_id, "failed")

    # Persist outcomes exactly as the dispatcher records them: one succeeded
    # run and one requested-stop cancellation.
    from orchestra.dispatcher import record_response

    record_response(state, "rok", ok.job_id, "succeeded", "ok work")
    record_response(state, "rstop", stopped.job_id, "failed: cancelled by request", "", failure_category="cancelled_by_request")

    session = assemble_session(queue, state, PROMPTS, SESSION, ["rok", "rstop"])
    assert session.category == "cancelled_by_request"
    assert session.hint == PROMPTS["return_hint_cancelled_by_request"]
    statuses = {block.job_id: block.status for block in session.jobs}
    assert statuses == {ok.job_id: "succeeded", stopped.job_id: "failed"}
    reasons = {block.job_id: block.summary for block in session.jobs}
    assert reasons[stopped.job_id] == "failed: cancelled by request"
    queue.close()
