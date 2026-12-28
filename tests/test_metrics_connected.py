"""Connected Pi dispatch workflow test for Orchestra metrics (T013).

Drives one real builder submission through the real Submit/queue/dispatcher
path with a stub Pi script that speaks the Pi RPC protocol over stdin/stdout,
honors ``--session-id``, and writes a native session transcript JSONL under
``PI_CODING_AGENT_SESSION_DIR`` with real message roles and native usage
entries so totals are observable through the real plugin ``session_usage``
export. ``provider_calls`` remains unavailable through the real metrics path.

The builder role has ``auto_verify`` enabled, so Submit queues the automatic
verifier follow-up itself; the stub answers the verifier with a non-success
verdict (``Verdict: fail``) while hard-succeeding, producing a semantic
auto_verify disagreement. The test then queries
:func:`orchestra.metrics.session_metrics` for the parent session (detail-only
tree, task detail, usage, disagreement, return category) and for the
builder worker session (only that session, plus the producing job's task),
asserting the queue database and artifact files are byte-identical after
the queries.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestra.config import load_orchestra_config
from orchestra.metrics import session_metrics
from orchestra.plugin_interface import _run_execution
from orchestra.plugins import discover
from orchestra.queue import Job, JobQueue
from orchestra.submit import Assignment, submit
from tests.test_config import CATALOG_YAML, CONFIG_YAML, PROMPTS_YAML

PARENT_NATIVE = "sess-connected-parent"
PARENT = f"pi:{PARENT_NATIVE}"

# Each worker transcript combines recorded usage from an assistant message,
# a tool that explicitly reported model usage, compaction, a branch summary,
# and standalone cache-warming usage. Raw tool output is not tokenized.
EXPECTED_INPUT = 260
EXPECTED_OUTPUT = 134
EXPECTED_CACHE_READ = 14
EXPECTED_CACHE_WRITE = 13
EXPECTED_REASONING = 42
EXPECTED_TOTAL = 421  # input + output + cacheRead + cacheWrite
EXPECTED_COST = 0.15

# Parent orchestrator transcript lives under the native id (no ``pi:`` prefix),
# matching Pi's ``*_<id>.jsonl`` naming on disk. Its top-level compaction usage
# is included just like Pi's native session totals.
PARENT_INPUT = 70
PARENT_OUTPUT = 41
PARENT_CACHE_READ = 5
PARENT_CACHE_WRITE = 8
PARENT_REASONING = 13
PARENT_TOTAL = 124  # 70 + 41 + 5 + 8 cacheRead + cacheWrite
PARENT_COST = 0.05

# Exact detail-only key sets of the approved report shape: no duplicated
# map-key fields, no task usage, no summaries, counts, or aggregates.
REPORT_KEYS = {"session_id", "sessions", "runs"}
SESSION_KEYS = {"kind", "parent_session_id", "usage"}
RUN_KEYS = {"returned", "category", "tasks"}
TASK_KEYS = {
    "job_id",
    "sequence",
    "session_id",
    "parent_session_id",
    "role",
    "model",
    "status",
    "failure_category",
    "created_at",
    "started_at",
    "finished_at",
    "duration_seconds",
    "auto_verify",
    "auto_verify_disagreement",
}
USAGE_KEYS = {
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cost_usd",
    "provider_calls",
}

# Stub Pi RPC script mirroring tests/test_pi_harness.py: answers ``prompt``,
# emits one assistant turn ending in a stop message_end, settles, answers
# ``get_last_assistant_text``, and writes a native session transcript with
# real message roles and the native entry categories used for usage totals.
STUB_PI = r"""
import json, os, sys

sid = sys.argv[sys.argv.index("--session-id") + 1]
session_dir = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "")
if session_dir:
    os.makedirs(session_dir, exist_ok=True)
    path = os.path.join(session_dir, "2025-01-01T00-00-00-000Z_" + sid + ".jsonl")
    with open(path, "w") as f:
        f.write(json.dumps({"session_id": sid}) + "\n")
        f.write(json.dumps({"type": "message", "message": {"role": "assistant", "usage": {
            "input": 120, "output": 80, "cacheRead": 10, "cacheWrite": 5,
            "reasoning": 20, "cost": {"total": 0.01}}}}) + "\n")
        f.write(json.dumps({"type": "message", "message": {"role": "toolResult", "usage": {
            "input": 20, "output": 7, "cacheRead": 4, "cacheWrite": 8,
            "reasoning": 9, "cost": {"total": 0.02}}}}) + "\n")
        f.write(json.dumps({"type": "message", "message": {"role": "toolResult",
            "content": [{"type": "text", "text": "raw output is not token usage"}]}}) + "\n")
        f.write(json.dumps({"type": "compaction", "usage": {
            "input": 30, "output": 11, "reasoning": 13, "cost": {"total": 0.03}}}) + "\n")
        f.write(json.dumps({"type": "branch_summary", "usage": {
            "input": 40, "output": 17, "cost": {"total": 0.04}}}) + "\n")
        f.write(json.dumps({"type": "usage", "kind": "cache_warm", "usage": {
            "input": 50, "output": 19, "cost": {"total": 0.05}}}) + "\n")
text = os.environ.get("STUB_TEXT", "stub ok")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


for line in sys.stdin:
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    kind = obj.get("type")
    if kind == "prompt":
        send({"id": obj.get("id"), "type": "response", "success": True})
        send({"type": "message", "message": {"role": "assistant"}})
        send({"type": "message_end", "message": {"role": "assistant",
              "stopReason": "stop", "content": [{"type": "text", "text": text}]}})
        send({"type": "agent_settled"})
    elif kind == "get_last_assistant_text":
        send({"type": "response", "command": "get_last_assistant_text",
              "data": {"text": text}})
"""


def dispatch_connected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One real builder submission driven to terminal jobs by the real dispatcher.

    Writes a self-contained config dir (stub Pi command, builder with
    ``auto_verify``, internal verifier), submits under :data:`PARENT`, and
    runs the run through ``_run_execution`` — the shared production dispatch
    path — with the stub transcripts landing in a temporary session dir.
    """
    stub_script = tmp_path / "stub_pi.py"
    stub_script.write_text(STUB_PI, encoding="utf-8")
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    (session_dir / f"2025-01-01T00-00-00-000Z_{PARENT_NATIVE}.jsonl").write_text(
        json.dumps({"session_id": PARENT_NATIVE})
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "usage": {
                        "input": 40,
                        "output": 30,
                        "cacheRead": PARENT_CACHE_READ,
                        "cacheWrite": PARENT_CACHE_WRITE,
                        "reasoning": 5,
                        "cost": {"total": 0.02},
                    },
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "compaction",
                "usage": {
                    "input": PARENT_INPUT - 40,
                    "output": PARENT_OUTPUT - 30,
                    "reasoning": PARENT_REASONING - 5,
                    "cost": {"total": PARENT_COST - 0.02},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(session_dir))
    config_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    config_dir.mkdir(parents=True)
    state_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        CONFIG_YAML.format(state_dir=state_dir, mode="on"), encoding="utf-8"
    )
    (config_dir / "agent-catalog.yaml").write_text(CATALOG_YAML, encoding="utf-8")
    (config_dir / "harnesses.yaml").write_text(
        "pi:\n"
        "  harness: pi\n"
        "  command:\n"
        "    - python3\n"
        f"    - {stub_script}\n",
        encoding="utf-8",
    )
    (config_dir / "prompts.yaml").write_text(PROMPTS_YAML, encoding="utf-8")

    config = load_orchestra_config(config_dir)
    roles = dict(config.catalog.roles)
    roles["builder"] = replace(
        roles["builder"],
        env={"STUB_TEXT": "Task status: succeeded\nBuilt the widget.\nVerdict: pass"},
    )
    roles["verifier"] = replace(
        roles["verifier"],
        env={"STUB_TEXT": "Task status: succeeded\nVerification done.\nVerdict: fail"},
    )
    config = replace(config, catalog=replace(config.catalog, roles=roles))

    with JobQueue(state_dir / "queue.db") as queue:
        submission = submit(
            state_dir, queue, config, PARENT,
            [Assignment(goal="Build the widget", role="builder")],
        )
        _run_execution(config, queue, submission.run_id, submission.jobs, submission.payloads)
        builder, verifier = submission.jobs
        assert queue.get_job(builder.job_id).status == "succeeded"
        assert queue.get_job(verifier.job_id).status == "succeeded"
        queue.close()
    return SimpleNamespace(
        config_dir=config_dir,
        state_dir=state_dir,
        submission=submission,
        builder=builder,
        verifier=verifier,
    )


def worker_session_id(job: Job) -> str:
    """The native worker session id for a job, through the real plugin export."""
    entry = discover()["pi"]
    return entry.native_session_id(job.job_id)  # type: ignore[no-any-return]


def snapshot_files(state_dir: Path) -> dict[Path, bytes]:
    """Every state file's bytes, for the read-only-after-query comparison."""
    return {
        path: path.read_bytes()
        for path in sorted(state_dir.rglob("*"))
        if path.is_file()
    }


def test_parent_query_returns_tree_usage_and_disagreement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatch_connected(tmp_path, monkeypatch)
    builder_session = worker_session_id(run.builder)
    verifier_session = worker_session_id(run.verifier)

    before = snapshot_files(run.state_dir)
    assert before, "dispatch must produce queue and artifact files to compare"
    report = session_metrics(PARENT, config_dir=run.config_dir)
    assert snapshot_files(run.state_dir) == before

    # Detail-only shape: exactly {session_id, sessions, runs}, with no
    # duplicated map-key fields, per-session tasks, or summaries anywhere.
    assert set(report) == REPORT_KEYS
    assert report["session_id"] == PARENT
    assert set(report["sessions"]) == {PARENT, builder_session, verifier_session}
    for node in report["sessions"].values():
        assert set(node) == SESSION_KEYS
        assert set(node["usage"]) == USAGE_KEYS

    # Parent is the orchestrator root with its own usage only; each worker
    # is a subagent of the parent and carries exactly its own usage.
    root = report["sessions"][PARENT]
    assert root["kind"] == "orchestrator"
    assert root["parent_session_id"] is None
    assert root["usage"]["input_tokens"] == PARENT_INPUT
    assert root["usage"]["output_tokens"] == PARENT_OUTPUT
    assert root["usage"]["cache_read_tokens"] == PARENT_CACHE_READ
    assert root["usage"]["cache_write_tokens"] == PARENT_CACHE_WRITE
    assert root["usage"]["reasoning_tokens"] == PARENT_REASONING
    assert root["usage"]["total_tokens"] == PARENT_TOTAL
    assert root["usage"]["cost_usd"] == pytest.approx(PARENT_COST)
    assert root["usage"]["provider_calls"] is None
    for session_id in (builder_session, verifier_session):
        node = report["sessions"][session_id]
        assert node["kind"] == "subagent"
        assert node["parent_session_id"] == PARENT
        assert node["usage"]["input_tokens"] == EXPECTED_INPUT
        assert node["usage"]["output_tokens"] == EXPECTED_OUTPUT
        assert node["usage"]["cache_read_tokens"] == EXPECTED_CACHE_READ
        assert node["usage"]["cache_write_tokens"] == EXPECTED_CACHE_WRITE
        assert node["usage"]["reasoning_tokens"] == EXPECTED_REASONING
        assert node["usage"]["total_tokens"] == EXPECTED_TOTAL
        assert node["usage"]["cost_usd"] == pytest.approx(EXPECTED_COST)
        # Pi transcripts do not provide an authoritative provider-call count.
        assert node["usage"]["provider_calls"] is None

    # Tasks live only in runs, grouped once in sequence order. Each task's
    # session_id links to the session holding its usage; no usage, summary,
    # or aggregate is duplicated on the task.
    assert set(report["runs"]) == {run.submission.run_id}
    run_record = report["runs"][run.submission.run_id]
    assert set(run_record) == RUN_KEYS
    assert run_record["returned"] is True
    assert run_record["category"] == "all_succeeded"
    tasks = run_record["tasks"]
    assert [task["job_id"] for task in tasks] == [
        run.builder.job_id,
        run.verifier.job_id,
    ]
    assert [task["sequence"] for task in tasks] == [1, 2]
    by_role = {task["role"]: task for task in tasks}
    assert set(by_role) == {"builder", "verifier"}
    worker_by_role = {"builder": builder_session, "verifier": verifier_session}
    for role, task in by_role.items():
        assert set(task) == TASK_KEYS
        assert task["session_id"] == worker_by_role[role]
        assert task["parent_session_id"] == PARENT
        assert task["model"] == "example/model-a"
        assert task["status"] == "succeeded"
        # Hard-succeeded responses carry no recorded failure category.
        assert task["failure_category"] is None
        assert isinstance(task["created_at"], str) and task["created_at"]
        assert task["started_at"] is not None
        assert task["finished_at"] is not None
        assert task["duration_seconds"] is not None
        assert task["duration_seconds"] >= 0
        # The linked session's usage is the task's only usage record.
        assert report["sessions"][task["session_id"]]["usage"]["total_tokens"] == (
            EXPECTED_TOTAL
        )
    # The succeeded verifier's "Verdict: fail" response is a semantic
    # auto_verify disagreement; the builder task never disagrees, and only
    # the verifier is an auto_verify task.
    assert by_role["verifier"]["auto_verify"] is True
    assert by_role["verifier"]["auto_verify_disagreement"] is True
    assert by_role["builder"]["auto_verify"] is False
    assert by_role["builder"]["auto_verify_disagreement"] is False


def test_worker_query_returns_only_that_session_and_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatch_connected(tmp_path, monkeypatch)
    builder_session = worker_session_id(run.builder)

    before = snapshot_files(run.state_dir)
    report = session_metrics(builder_session, config_dir=run.config_dir)
    assert snapshot_files(run.state_dir) == before

    # Only the queried worker session: no parent session, no sibling
    # verifier session. The producing builder job appears once in runs,
    # with its own usage only on the session record.
    assert set(report) == REPORT_KEYS
    assert report["session_id"] == builder_session
    assert set(report["sessions"]) == {builder_session}
    node = report["sessions"][builder_session]
    assert set(node) == SESSION_KEYS
    assert node["kind"] == "subagent"
    assert node["parent_session_id"] == PARENT
    assert node["usage"]["total_tokens"] == EXPECTED_TOTAL
    assert node["usage"]["provider_calls"] is None

    assert set(report["runs"]) == {run.submission.run_id}
    run_record = report["runs"][run.submission.run_id]
    assert set(run_record) == RUN_KEYS
    assert run_record["returned"] is True
    assert run_record["category"] == "all_succeeded"
    tasks = run_record["tasks"]
    assert [task["job_id"] for task in tasks] == [run.builder.job_id]
    assert len(tasks) == 1
    task = tasks[0]
    assert set(task) == TASK_KEYS
    assert task["sequence"] == 1
    assert task["session_id"] == builder_session
    assert task["parent_session_id"] == PARENT
    assert task["role"] == "builder"
    assert task["status"] == "succeeded"
    assert task["failure_category"] is None
    assert task["auto_verify"] is False
    assert task["auto_verify_disagreement"] is False