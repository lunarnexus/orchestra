"""Behavior tests for Orchestra metrics detail-only reports.

Covers ``orchestra.metrics.session_metrics`` against real JobQueue state and
real artifact records in a temporary state directory, per the approved
normalized detail-only report: top level exactly ``{session_id, sessions,
runs}``; each session exactly ``{kind, parent_session_id, usage}`` with one
canonical nullable usage observation per session; each run exactly
``{returned, category, tasks}`` with tasks ordered by sequence and carrying
no usage, counts, summaries, or cross-record aggregation. Every queue job
appears exactly once, grouped under its run.

The Pi plugin's optional ``session_usage`` export is owned by another builder,
so most tests run with the export absent or ``None`` (all usage null) and
selected tests monkeypatch it to exercise observed usage via ``sessions``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orchestra.artifacts import Response, Task, append
from orchestra.metrics import MetricsError, session_metrics
from orchestra.plugins import discover
from orchestra.queue import Job, JobQueue
from tests.test_config import CATALOG_YAML, CONFIG_YAML, HARNESSES_YAML, PROMPTS_YAML

ROOT = "sess-parent"
# The harness name doubles as the discovered plugin bundle name, so job ->
# native session mapping resolves through plugins.discover() exactly like core.
RUNTIME = "pi"
MODEL = "example/model-a"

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
SESSION_KEYS = {"kind", "parent_session_id", "usage"}
RUN_KEYS = {"returned", "category", "tasks"}
TOP_LEVEL_KEYS = {"session_id", "sessions", "runs"}

# Canonical observation subset the fake plugin export below reports; total is
# input + output + cache_read + cache_write (reasoning excluded per data model).
FAKE_USAGE = {
    "input_tokens": 100,
    "output_tokens": 40,
    "cache_read_tokens": 10,
    "cache_write_tokens": 5,
    "total_tokens": 155,
    "cost_usd": 0.01,
}


def expected_usage() -> dict[str, Any]:
    """Canonical usage dict: observed FAKE_USAGE values, other keys null."""
    usage: dict[str, Any] = dict.fromkeys(USAGE_KEYS)
    usage.update(FAKE_USAGE)
    return usage


def write_config(config_dir: Path, state_dir: Path) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        CONFIG_YAML.format(state_dir=state_dir, mode="off"), encoding="utf-8"
    )
    (config_dir / "agent-catalog.yaml").write_text(CATALOG_YAML, encoding="utf-8")
    (config_dir / "harnesses.yaml").write_text(HARNESSES_YAML, encoding="utf-8")
    (config_dir / "prompts.yaml").write_text(PROMPTS_YAML, encoding="utf-8")
    return config_dir


def dispatch_chain(
    queue: JobQueue,
    state_dir: Path,
    run_id: str,
    chain: tuple[tuple[Any, ...], ...],
) -> tuple[tuple[Job, ...], dict[str, str | None]]:
    """Add one prerequisite chain of jobs under ROOT; complete when told.

    Each entry is ``(role, outcome)`` plus optional ``failure_category`` and
    ``response`` text. ``outcome`` of ``None`` leaves the job pending (or
    skipped when its prerequisite failed). Claimed jobs record real
    start/finish timestamps through the queue itself, and every job gets real
    Task/Response artifact records.
    """
    jobs: list[Job] = []
    failure_categories: dict[str, str | None] = {}
    prerequisites: tuple[str, ...] = ()
    # Add the whole chain first so a failed prerequisite's skip cascade
    # reaches its dependents; then claim/complete in sequence order.
    planned: list[tuple[Job, tuple[Any, ...]]] = []
    for entry in chain:
        job = queue.add_job(
            run_id=run_id,
            parent_session=ROOT,
            role=entry[0],
            model=MODEL,
            prerequisites=prerequisites,
        )
        planned.append((job, entry))
        prerequisites = (str(job.job_id),)
    for job, entry in planned:
        outcome = entry[1]
        failure_category = entry[2] if len(entry) > 2 else None
        response_text = entry[3] if len(entry) > 3 else None
        if outcome is not None:
            claimed = queue.claim_next(
                global_limit=4, per_session_limit=4, run_id=run_id
            )
            assert claimed is not None and claimed.job_id == job.job_id
            job = queue.complete_job(job.job_id, outcome)
        else:
            # May have been skipped by a failed prerequisite; re-read it.
            job = queue.get_job(job.job_id)
        append(
            state_dir,
            run_id,
            Task(job_id=job.job_id, timestamp=job.created_at, prompt=f"{entry[0]} work", role=entry[0]),
        )
        append(
            state_dir,
            run_id,
            Response(
                job_id=job.job_id,
                timestamp=job.finished_at or job.created_at,
                response=(
                    response_text
                    if response_text is not None
                    else ("Verdict: PASS" if outcome != "failed" else "Verdict: FAIL")
                ),
                failure_category=failure_category,
            ),
        )
        failure_categories[job.job_id] = failure_category
        jobs.append(job)
    return tuple(jobs), failure_categories


@pytest.fixture()
def tree(tmp_path: Path) -> SimpleNamespace:
    """A parent session with an all-succeeded run, a pending run, and a failed run.

    run1: builder + verifier, both succeeded. run2: one pending builder.
    run3: builder failed with ``failure_category="budget_exhausted"``, whose
    dependent verifier is skipped by the queue.
    """
    config_dir = write_config(tmp_path / "config", tmp_path / "state")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    queue = JobQueue(state_dir / "queue.db")
    run1, failures1 = dispatch_chain(
        queue, state_dir, "run1", (("builder", "succeeded"), ("verifier", "succeeded"))
    )
    run2, failures2 = dispatch_chain(queue, state_dir, "run2", (("builder", None),))
    run3, failures3 = dispatch_chain(
        queue,
        state_dir,
        "run3",
        (("builder", "failed", "budget_exhausted"), ("verifier", None)),
    )
    queue.close()
    return SimpleNamespace(
        config_dir=config_dir,
        state_dir=state_dir,
        jobs=run1 + run2 + run3,
        failure_categories={**failures1, **failures2, **failures3},
    )


def worker_session(job: Job) -> str:
    """The native worker session id for a job, from the discovered plugin export."""
    entry = discover()[RUNTIME]
    native_session_id = entry.native_session_id
    return native_session_id(job.job_id)  # type: ignore[no-any-return]


def duration_of(job: Job) -> float:
    started = datetime.fromisoformat(job.started_at)  # type: ignore[arg-type]
    finished = datetime.fromisoformat(job.finished_at)  # type: ignore[arg-type]
    return (finished - started).total_seconds()


def task_in_run(report: dict[str, Any], run_id: str, job_id: str) -> dict[str, Any]:
    for task in report["runs"][run_id]["tasks"]:
        if task["job_id"] == job_id:
            return task  # type: ignore[no-any-return]
    raise AssertionError(f"no task detail for job {job_id!r} in run {run_id!r}")


def all_tasks(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [task for run in report["runs"].values() for task in run["tasks"]]


def test_report_has_exactly_the_approved_shape(tree: SimpleNamespace) -> None:
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    assert set(report) == TOP_LEVEL_KEYS
    assert report["session_id"] == ROOT
    for session_id, node in report["sessions"].items():
        # Session values are keyed by canonical id; no session_id echo, no
        # tasks, no summary — usage is the only per-session payload.
        assert set(node) == SESSION_KEYS, session_id
        assert set(node["usage"]) == USAGE_KEYS
        assert "tasks" not in node and "summary" not in node
    for run_id, run in report["runs"].items():
        assert set(run) == RUN_KEYS, run_id
        assert isinstance(run["returned"], bool)
        for task in run["tasks"]:
            assert set(task) == TASK_KEYS
            assert "usage" not in task
            assert "run_id" not in task
    assert "summary" not in report


def test_every_queue_job_appears_exactly_once_under_its_run(tree: SimpleNamespace) -> None:
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    assert set(report["runs"]) == {job.run_id for job in tree.jobs}
    tasks = all_tasks(report)
    # Exactly once overall, no duplicates, no extras, no omissions.
    assert len(tasks) == len(tree.jobs)
    assert len({task["job_id"] for task in tasks}) == len(tasks)
    assert {task["job_id"] for task in tasks} == {job.job_id for job in tree.jobs}
    for run_id, run in report["runs"].items():
        expected = [job for job in tree.jobs if job.run_id == run_id]
        # Grouped under the correct run and ordered by sequence (add order).
        assert [task["job_id"] for task in run["tasks"]] == [job.job_id for job in expected]
        assert [task["sequence"] for task in run["tasks"]] == [
            job.sequence for job in expected
        ]
        assert [task["sequence"] for task in run["tasks"]] == sorted(
            task["sequence"] for task in run["tasks"]
        )


def test_task_fields_match_queue_job_and_response(tree: SimpleNamespace) -> None:
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    for job in tree.jobs:
        task = task_in_run(report, job.run_id, job.job_id)
        assert task["sequence"] == job.sequence
        assert task["session_id"] == worker_session(job)
        assert task["parent_session_id"] == job.parent_session == ROOT
        assert task["role"] == job.role
        assert task["model"] == job.model
        assert task["status"] == job.status
        assert task["failure_category"] == tree.failure_categories[job.job_id]
        assert task["created_at"] == job.created_at
        assert task["started_at"] == job.started_at
        assert task["finished_at"] == job.finished_at
        if job.started_at and job.finished_at:
            assert task["duration_seconds"] == pytest.approx(duration_of(job))
        else:
            assert task["duration_seconds"] is None
        # Existing verifier-role convention: verifier jobs are automatic verifiers.
        assert task["auto_verify"] is (job.role == "verifier")
        assert isinstance(task["auto_verify_disagreement"], bool)


def test_session_membership_and_id_references(tree: SimpleNamespace) -> None:
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    sessions = report["sessions"]
    expected_workers = {worker_session(job) for job in tree.jobs}
    assert set(sessions) == {ROOT, *expected_workers}
    assert sessions[ROOT]["kind"] == "orchestrator"
    assert sessions[ROOT]["parent_session_id"] is None
    for worker_id in expected_workers:
        assert sessions[worker_id]["kind"] == "subagent"
        assert sessions[worker_id]["parent_session_id"] == ROOT
    # Every task session reference names a session in the report or is null,
    # and every session parent reference names a session in the report or null.
    for task in all_tasks(report):
        assert task["session_id"] is None or task["session_id"] in sessions
    for session_id, node in sessions.items():
        assert node["parent_session_id"] is None or node["parent_session_id"] in sessions
        assert session_id != node["parent_session_id"]


def test_runs_report_returned_and_category(tree: SimpleNamespace) -> None:
    runs = session_metrics(ROOT, config_dir=tree.config_dir)["runs"]
    assert runs["run1"]["returned"] is True
    assert runs["run1"]["category"] == "all_succeeded"
    assert runs["run2"]["returned"] is False
    assert runs["run2"]["category"] is None
    # run3 is terminal (builder failed, verifier skipped) and categorized from
    # the failed job's recorded Response.failure_category.
    assert runs["run3"]["returned"] is True
    assert runs["run3"]["category"] == "budget_exhausted"


def test_verifier_disagreement_is_flagged_in_task_detail(tmp_path: Path) -> None:
    config_dir = write_config(tmp_path / "config", tmp_path / "state")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    queue = JobQueue(state_dir / "queue.db")
    dispatch_chain(
        queue, state_dir, "runHard", (("builder", "succeeded"), ("verifier", "failed"))
    )
    dispatch_chain(
        queue,
        state_dir,
        "runSemantic",
        (
            ("builder", "succeeded"),
            ("verifier", "succeeded", None, "Verdict: fail"),
        ),
    )
    queue.close()
    report = session_metrics(ROOT, config_dir=config_dir)
    hard_builder = task_in_run(report, "runHard", "runHard:1")
    hard_verifier = task_in_run(report, "runHard", "runHard:2")
    # Hard disagreement: failed verifier whose builder prerequisite succeeded.
    assert hard_verifier["auto_verify_disagreement"] is True
    assert hard_builder["auto_verify_disagreement"] is False
    assert report["runs"]["runHard"]["category"] == "hard_failure"
    semantic_verifier = task_in_run(report, "runSemantic", "runSemantic:2")
    # Semantic disagreement: hard-succeeded verifier whose answer reports a failure.
    assert semantic_verifier["auto_verify_disagreement"] is True
    assert report["runs"]["runSemantic"]["category"] == "all_succeeded"


def test_session_usage_observed_once_per_session_including_root(
    tree: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        discover()[RUNTIME], "session_usage", lambda session_id: dict(FAKE_USAGE), raising=False
    )
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    sessions = report["sessions"]
    assert sessions, "fixture must produce sessions to check"
    # One canonical usage per session id, root included; missing canonical
    # keys (reasoning, provider_calls) are null, observed values pass through.
    for session_id, node in sessions.items():
        assert node["usage"] == expected_usage(), session_id
    # Usage lives only on sessions — never duplicated onto tasks.
    assert all("usage" not in task for task in all_tasks(report))


def test_session_usage_missing_is_nullable_for_every_session(
    tree: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(discover()[RUNTIME], "session_usage", raising=False)
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    assert report["sessions"], "fixture must produce sessions to check"
    for session_id, node in report["sessions"].items():
        assert set(node["usage"]) == USAGE_KEYS, session_id
        assert all(value is None for value in node["usage"].values()), session_id


def test_task_session_id_is_null_when_native_mapping_missing(
    tree: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        discover()[RUNTIME], "native_session_id", lambda job_id: None, raising=False
    )
    report = session_metrics(ROOT, config_dir=tree.config_dir)
    assert set(report["sessions"]) == {ROOT}
    tasks = all_tasks(report)
    assert {task["job_id"] for task in tasks} == {job.job_id for job in tree.jobs}
    assert all(task["session_id"] is None for task in tasks)


def test_subagent_query_returns_only_that_session_and_its_task(tree: SimpleNamespace) -> None:
    builder_job = tree.jobs[0]
    worker_id = worker_session(builder_job)
    report = session_metrics(worker_id, config_dir=tree.config_dir)
    assert set(report) == TOP_LEVEL_KEYS
    assert report["session_id"] == worker_id
    assert set(report["sessions"]) == {worker_id}
    node = report["sessions"][worker_id]
    assert set(node) == SESSION_KEYS
    assert node["kind"] == "subagent"
    assert node["parent_session_id"] == ROOT
    # Only the job that produced this worker session, under its own run.
    assert set(report["runs"]) == {builder_job.run_id}
    tasks = report["runs"][builder_job.run_id]["tasks"]
    assert [task["job_id"] for task in tasks] == [builder_job.job_id]
    assert tasks[0]["session_id"] == worker_id
    assert tasks[0]["parent_session_id"] == ROOT


def test_unknown_session_raises_simply(tmp_path: Path) -> None:
    config_dir = write_config(tmp_path / "config", tmp_path / "state")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    JobQueue(state_dir / "queue.db").close()
    # Unknown sessions raise the metrics module's simple error.
    with pytest.raises(MetricsError):
        session_metrics("sess-unknown", config_dir=config_dir)


def test_zero_job_session_returns_empty_runs_and_no_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = write_config(tmp_path / "config", tmp_path / "state")
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    JobQueue(state_dir / "queue.db").close()
    # The session exists as a plugin-recognized source even with no jobs.
    monkeypatch.setattr(
        discover()[RUNTIME], "session_usage", lambda session_id: dict(FAKE_USAGE), raising=False
    )
    report = session_metrics("sess-empty", config_dir=config_dir)
    assert set(report) == TOP_LEVEL_KEYS
    assert report["session_id"] == "sess-empty"
    assert set(report["sessions"]) == {"sess-empty"}
    node = report["sessions"]["sess-empty"]
    assert set(node) == SESSION_KEYS
    assert node["kind"] == "orchestrator"
    assert node["parent_session_id"] is None
    assert node["usage"] == expected_usage()
    assert report["runs"] == {}


def test_metrics_query_does_not_mutate_queue_or_artifacts(tree: SimpleNamespace) -> None:
    def snapshot() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in sorted(tree.state_dir.rglob("*")) if path.is_file()}

    before = snapshot()
    assert before, "fixture must produce queue and artifact files to compare"
    session_metrics(ROOT, config_dir=tree.config_dir)
    assert snapshot() == before
