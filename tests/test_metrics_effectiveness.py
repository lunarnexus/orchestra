"""Behavior tests for Orchestra 2 feature/orchestration effectiveness metrics (US3).

The report is detail-only: top level exactly ``session_id``/``sessions``/
``runs``; each session exactly ``kind``/``parent_session_id``/``usage`` with
canonical nullable usage once per session; each run exactly
``returned``/``category``/``tasks`` with tasks in sequence order carrying
only per-record fields, including derived ``auto_verify_disagreement`` and
``failure_category`` from the matching recorded response.

Fixtures are real: a real ``JobQueue`` in ``tmp_path`` builds a tree with
mixed statuses (succeeded/failed/skipped/pending), verifier-role tasks, and
``artifacts.append`` Task/Response records carry verdict text and failure
categories. The only substituted piece is the discovered plugin bundle
(monkeypatched via ``orchestra.plugins.discover``), exposing the optional
``native_session_id`` and ``session_usage`` plugin exports per
``contracts/plugin-usage.md``.
"""

from __future__ import annotations

import types
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest

from orchestra import artifacts
from orchestra.queue import Job, JobQueue

CONFIG_YAML = """
state_dir: {state_dir}
log_dir: logs
default_timeout: 1500
soft_timeout: 1200
turn_limit: 60
concurrency:
  global: 6
  per_session: 3
retention_days: 90
default_mode: 'on'
"""

HARNESSES_YAML = """
fake:
  harness: fake
  command:
    - fake-agent
    - -p
    - '{prompt}'
"""

CATALOG_YAML = """
default_role: builder
model_limits: {}
roles:
  builder:
    enabled: true
    harness_config: fake
    model: "m1"
    env: {}
    skills: []
    auto_verify: true
    dispatch_hint: build it
  verifier:
    enabled: true
    harness_config: fake
    model: "m1"
    env: {}
    skills: []
    auto_verify: false
    dispatch_hint: verify it
"""

PROMPTS_YAML = """
delegation_guidance: delegate advice
dispatch_ack: ack text
budget_intervention: budget
return_hint_all_succeeded: ok
return_hint_verification_disagreement: disagree
return_hint_budget_exhausted: budget
return_hint_hard_failure: failed
return_hint_cancelled_by_request: cancelled
"""

# Canonical Pi-shaped usage observation from contracts/plugin-usage.md.
# ``provider_calls`` is deliberately absent: Pi does not expose provider call
# counts, so core must report it as null (unsupported, never estimated).
PI_USAGE = {
    "input_tokens": 120,
    "output_tokens": 80,
    "cache_read_tokens": 10,
    "cache_write_tokens": 5,
    "reasoning_tokens": 20,
    "total_tokens": 215,
    "cost_usd": 0.01,
}


def write_config(tmp_path: Path) -> tuple[Path, Path]:
    """Write a complete Orchestra config dir; return (config_dir, state_dir)."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (config_dir / "config.yaml").write_text(
        CONFIG_YAML.format(state_dir=state_dir), encoding="utf-8"
    )
    (config_dir / "harnesses.yaml").write_text(HARNESSES_YAML, encoding="utf-8")
    (config_dir / "agent-catalog.yaml").write_text(CATALOG_YAML, encoding="utf-8")
    (config_dir / "prompts.yaml").write_text(PROMPTS_YAML, encoding="utf-8")
    return config_dir, state_dir


def install_plugin(
    monkeypatch: pytest.MonkeyPatch, usage_fn: Callable[[str], dict[str, Any] | None]
) -> None:
    """Point plugin discovery at one fake bundle with the optional exports.

    ``native_session_id`` maps a job to a deterministic plugin-native worker
    session id; ``session_usage`` is the supplied observation function.
    """
    module = types.ModuleType("fake_pi_plugin")
    module.native_session_id = lambda job_id: f"native-{job_id}"  # type: ignore[attr-defined]
    module.session_usage = usage_fn  # type: ignore[attr-defined]
    monkeypatch.setattr("orchestra.plugins.discover", lambda: {"fake": module})


def query_session(config_dir: Path, session_id: str) -> dict[str, Any]:
    """Call the public metrics entry; imported lazily so unimplemented metrics
    fails the tests for the right reason (missing metrics), not a collection
    import error."""
    from orchestra.metrics import session_metrics

    return session_metrics(session_id, config_dir=config_dir)


class EffectivenessTree:
    """A real queue-backed tree with known job names and identities."""

    def __init__(
        self,
        config_dir: Path,
        state_dir: Path,
        queue: JobQueue,
        jobs: dict[str, Job],
        root: str,
    ) -> None:
        self.config_dir = config_dir
        self.state_dir = state_dir
        self.queue = queue
        self.jobs = jobs
        self.root = root

    def job_id(self, name: str) -> str:
        return self.jobs[name].job_id


def build_effectiveness_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage_fn: Callable[[str], dict[str, Any] | None] = lambda sid: dict(PI_USAGE),
) -> EffectivenessTree:
    """Orchestrator root owning six runs with mixed statuses and outcomes::

    run-success   B1(builder m1 succeeded)  -> V1(verifier m1 succeeded,
                                                      "Verdict: PASS")
    run-disagree  B2(builder m1 succeeded)  -> V2(verifier m1 FAILED with
                                                  succeeded builder prereq)
                  V4(verifier m1 succeeded but response "Verdict: fail")
    run-budget    B3(builder m2 FAILED, budget wrap-up) -> V3 skipped
    run-hard      B4(builder m1 FAILED, generic failure)
    run-cancelled B5(builder m1 FAILED, cancelled by request)
    run-pending   P1(builder m1 left pending, never claimed)
    """
    config_dir, state_dir = write_config(tmp_path)
    install_plugin(monkeypatch, usage_fn)
    queue = JobQueue(state_dir / "queue.db")
    root = "orch-eff"

    b1 = queue.add_job(run_id="run-success", parent_session=root, role="builder", model="m1")
    v1 = queue.add_job(
        run_id="run-success",
        parent_session=root,
        role="verifier",
        model="m1",
        prerequisites=(b1.job_id,),
    )
    b2 = queue.add_job(run_id="run-disagree", parent_session=root, role="builder", model="m1")
    v2 = queue.add_job(
        run_id="run-disagree",
        parent_session=root,
        role="verifier",
        model="m1",
        prerequisites=(b2.job_id,),
    )
    v4 = queue.add_job(run_id="run-disagree", parent_session=root, role="verifier", model="m1")
    b3 = queue.add_job(run_id="run-budget", parent_session=root, role="builder", model="m2")
    v3 = queue.add_job(
        run_id="run-budget",
        parent_session=root,
        role="verifier",
        model="m2",
        prerequisites=(b3.job_id,),
    )
    b4 = queue.add_job(run_id="run-hard", parent_session=root, role="builder", model="m1")
    b5 = queue.add_job(run_id="run-cancelled", parent_session=root, role="builder", model="m1")
    p1 = queue.add_job(run_id="run-pending", parent_session=root, role="builder", model="m1")

    # Drive runs to their intended statuses; run-pending is never claimed.
    success_outcomes: tuple[Literal["succeeded", "failed"], ...] = (
        "succeeded",
        "succeeded",
    )
    for outcome in success_outcomes:
        job = queue.claim_next(global_limit=6, per_session_limit=3, run_id="run-success")
        assert job is not None
        queue.complete_job(job.job_id, outcome)
    disagreed: tuple[Literal["succeeded", "failed"], ...] = (
        "succeeded",
        "failed",
        "succeeded",
    )
    for outcome in disagreed:
        job = queue.claim_next(global_limit=6, per_session_limit=3, run_id="run-disagree")
        assert job is not None
        queue.complete_job(job.job_id, outcome)
    while True:
        job = queue.claim_next(global_limit=6, per_session_limit=3, run_id="run-budget")
        if job is None:
            break
        queue.complete_job(job.job_id, "failed")
    for run_id in ("run-hard", "run-cancelled"):
        job = queue.claim_next(global_limit=6, per_session_limit=3, run_id=run_id)
        assert job is not None
        queue.complete_job(job.job_id, "failed")

    # Real artifact records for every job, so the snapshot has task/response
    # sources (verdict text and failure categories) alongside the queue rows.
    stamp = datetime.now(UTC).isoformat()
    responses: dict[str, tuple[str, str | None]] = {
        b1.job_id: ("Built the feature.", None),
        v1.job_id: ("Verdict: PASS", None),
        b2.job_id: ("Built the feature.", None),
        v2.job_id: ("Verification found gaps.", "verification_disagreement"),
        v4.job_id: ("## Verification\nVerdict: fail", None),
        b3.job_id: ("Ran out of turns.", "budget_exhausted"),
        v3.job_id: ("Did not run.", None),
        b4.job_id: ("Command crashed.", "hard_failure"),
        b5.job_id: ("Stopped at the owner's request.", "cancelled_by_request"),
        p1.job_id: ("Queued, not started.", None),
    }
    jobs_by_name = {
        "b1": b1,
        "v1": v1,
        "b2": b2,
        "v2": v2,
        "v3": v3,
        "v4": v4,
        "b3": b3,
        "b4": b4,
        "b5": b5,
        "p1": p1,
    }
    for job in jobs_by_name.values():
        artifacts.append(
            state_dir,
            job.run_id,
            artifacts.Task(
                job_id=job.job_id, timestamp=stamp, prompt=f"do {job.role} work", role=job.role
            ),
        )
        text, failure_category = responses[job.job_id]
        artifacts.append(
            state_dir,
            job.run_id,
            artifacts.Response(
                job_id=job.job_id,
                timestamp=stamp,
                response=text,
                failure_category=failure_category,
            ),
        )

    # ``add_job`` snapshots predate claim/complete transitions; refresh from
    # the authoritative queue so assertions see final status/timestamps.
    jobs_by_name = {
        name: queue.get_job(job.job_id) for name, job in jobs_by_name.items()
    }

    return EffectivenessTree(config_dir, state_dir, queue, jobs_by_name, root)


def all_tasks(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map job_id -> task detail across every run, in sequence order."""
    tasks: dict[str, dict[str, Any]] = {}
    for run in report["runs"].values():
        for task in run["tasks"]:
            tasks[task["job_id"]] = task
    return tasks


def run_tasks(report: dict[str, Any], run_id: str) -> list[dict[str, Any]]:
    return report["runs"][run_id]["tasks"]  # type: ignore[no-any-return]


def test_report_shape_is_detail_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        report = query_session(tree.config_dir, tree.root)

        assert report["session_id"] == tree.root
        assert set(report) == {"session_id", "sessions", "runs"}
        assert "summary" not in report

        # Sessions are keyed by canonical id and carry exactly kind,
        # parent_session_id, and usage -- once per session.
        assert set(report["sessions"]) == {
            tree.root,
            *(f"native-{tree.job_id(name)}" for name in tree.jobs),
        }
        for session_id, session in report["sessions"].items():
            assert set(session) == {"kind", "parent_session_id", "usage"}
            assert "tasks" not in session
            assert "summary" not in session
        root = report["sessions"][tree.root]
        assert root["kind"] == "orchestrator"
        assert root["parent_session_id"] is None
        for name, session_id in (
            (name, f"native-{tree.job_id(name)}") for name in tree.jobs
        ):
            session = report["sessions"][session_id]
            assert session["kind"] == "subagent"
            assert session["parent_session_id"] == tree.root

        # Runs carry exactly returned/category/tasks; tasks sit in sequence
        # order, and task key fields are not repeated on the session level.
        assert set(report["runs"]) == {job.run_id for job in tree.jobs.values()}
        for run in report["runs"].values():
            assert set(run) == {"returned", "category", "tasks"}
            sequences = [task["sequence"] for task in run["tasks"]]
            assert sequences == sorted(sequences)
            assert all(task["sequence"] >= 1 for task in run["tasks"])
            for task in run["tasks"]:
                assert "run_id" not in task
                assert "usage" not in task
    finally:
        tree.queue.close()


def test_run_categories_and_returned_cover_every_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        runs = query_session(tree.config_dir, tree.root)["runs"]

        # Terminal runs are returned with the category from recorded
        # responses/statuses; the never-claimed pending run is not returned.
        expected = {
            "run-success": (True, "all_succeeded"),
            "run-disagree": (True, "verification_disagreement"),
            "run-budget": (True, "budget_exhausted"),
            "run-hard": (True, "hard_failure"),
            "run-cancelled": (True, "cancelled_by_request"),
            "run-pending": (False, None),
        }
        assert set(runs) == set(expected)
        for run_id, (returned, category) in expected.items():
            assert runs[run_id]["returned"] is returned
            assert runs[run_id]["category"] == category

        # Non-terminal (pending) task stays pending, with null timestamps
        # and a null duration -- no fabricated timing or cause.
        pending = run_tasks({"runs": runs}, "run-pending")[0]
        assert pending["status"] == "pending"
        assert pending["started_at"] is None
        assert pending["finished_at"] is None
        assert pending["duration_seconds"] is None
    finally:
        tree.queue.close()


def test_task_records_carry_precise_per_record_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        report = query_session(tree.config_dir, tree.root)
        tasks = all_tasks(report)
        task_keys = {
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
        assert set(tasks) == {job.job_id for job in tree.jobs.values()}

        # Mixed statuses across the snapshot, with per-record identity.
        statuses = {name: tasks[tree.job_id(name)]["status"] for name in tree.jobs}
        assert statuses == {
            "b1": "succeeded",
            "v1": "succeeded",
            "b2": "succeeded",
            "v2": "failed",
            "v4": "succeeded",
            "b3": "failed",
            "v3": "skipped",
            "b4": "failed",
            "b5": "failed",
            "p1": "pending",
        }

        for name, job in tree.jobs.items():
            task = tasks[tree.job_id(name)]
            assert set(task) == task_keys, name
            assert task["job_id"] == job.job_id
            assert task["sequence"] == job.sequence
            assert task["session_id"] == f"native-{job.job_id}"
            assert task["parent_session_id"] == tree.root
            assert task["role"] == job.role
            assert task["model"] == job.model
            assert task["status"] == job.status
            assert task["created_at"] == job.created_at
            assert task["started_at"] == job.started_at
            assert task["finished_at"] == job.finished_at
            if job.started_at is None or job.finished_at is None:
                assert task["duration_seconds"] is None
            else:
                assert task["duration_seconds"] is not None
                assert task["duration_seconds"] >= 0
            assert task["auto_verify"] is (job.role == "verifier")
            assert isinstance(task["auto_verify_disagreement"], bool)

        # Sequence order is preserved within each run.
        for run in report["runs"].values():
            assert [task["sequence"] for task in run["tasks"]] == sorted(
                task["sequence"] for task in run["tasks"]
            )
            assert [task["job_id"] for task in run["tasks"]] == sorted(
                task["job_id"] for task in run["tasks"]
            )
    finally:
        tree.queue.close()


def test_failure_category_comes_only_from_matching_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        tasks = all_tasks(query_session(tree.config_dir, tree.root))

        # Each recorded Response.failure_category lands on exactly its job;
        # every other task is null -- no synthesized cause from status/role.
        expected = {
            "b1": None,
            "v1": None,
            "b2": None,
            "v2": "verification_disagreement",
            "v4": None,
            "b3": "budget_exhausted",
            "v3": None,
            "b4": "hard_failure",
            "b5": "cancelled_by_request",
            "p1": None,
        }
        for name, failure_category in expected.items():
            assert tasks[tree.job_id(name)]["failure_category"] == failure_category, name
    finally:
        tree.queue.close()


def test_derived_auto_verify_disagreement_in_run_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        report = query_session(tree.config_dir, tree.root)
        tasks = all_tasks(report)

        # Hard disagreement: verifier job failed while its covered builder
        # prerequisite succeeded.
        v2 = tasks[tree.job_id("v2")]
        assert v2["role"] == "verifier"
        assert v2["status"] == "failed"
        assert v2["auto_verify"] is True
        assert v2["auto_verify_disagreement"] is True

        # Semantic disagreement: hard-succeeded verifier whose response
        # reports a non-success verdict.
        v4 = tasks[tree.job_id("v4")]
        assert v4["status"] == "succeeded"
        assert v4["auto_verify_disagreement"] is True

        # Non-disagreements: a succeeded verifier with a success verdict, and
        # a verifier that never ran (skipped).
        assert tasks[tree.job_id("v1")]["auto_verify_disagreement"] is False
        assert tasks[tree.job_id("v3")]["auto_verify_disagreement"] is False

        # Builder tasks are never verifier disagreements.
        for name in ("b1", "b2", "b3", "b4", "b5", "p1"):
            assert tasks[tree.job_id(name)]["auto_verify_disagreement"] is False
    finally:
        tree.queue.close()


def test_pi_usage_on_linked_sessions_provider_calls_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The discovered plugin exports session_usage returning canonical keys
    # (provider_calls omitted, as Pi does not expose it).
    tree = build_effectiveness_tree(
        tmp_path, monkeypatch, usage_fn=lambda session_id: dict(PI_USAGE)
    )
    try:
        report = query_session(tree.config_dir, tree.root)

        canonical = {
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "total_tokens",
            "cost_usd",
            "provider_calls",
        }
        # Usage appears once per linked session (root and each worker
        # session), never on tasks.
        assert set(report["sessions"]) == {
            tree.root,
            *(f"native-{tree.job_id(name)}" for name in tree.jobs),
        }
        for session in report["sessions"].values():
            assert set(session["usage"]) == canonical
            assert session["usage"]["total_tokens"] == PI_USAGE["total_tokens"]
            assert session["usage"]["input_tokens"] == PI_USAGE["input_tokens"]
            assert session["usage"]["cost_usd"] == PI_USAGE["cost_usd"]
            # Pi does not expose provider call counts: unavailable, not zero.
            assert session["usage"]["provider_calls"] is None
        for run in report["runs"].values():
            for task in run["tasks"]:
                assert "usage" not in task
    finally:
        tree.queue.close()


def test_missing_or_unsupported_usage_fields_stay_null_never_estimated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The plugin recognizes the source but observes only a subset of the
    # canonical keys; core must fill the rest with null, not zero or estimates.
    partial = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
    tree = build_effectiveness_tree(
        tmp_path, monkeypatch, usage_fn=lambda session_id: dict(partial)
    )
    try:
        report = query_session(tree.config_dir, tree.root)
        for session in report["sessions"].values():
            usage = session["usage"]
            assert usage["input_tokens"] == 100
            assert usage["output_tokens"] == 50
            assert usage["total_tokens"] == 150
            for key in (
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "cost_usd",
                "provider_calls",
            ):
                assert usage[key] is None, f"{key} must be null, never estimated"
    finally:
        tree.queue.close()


def test_zero_job_session_returns_only_its_session_and_no_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_effectiveness_tree(tmp_path, monkeypatch)
    try:
        # An existing session that owns no jobs.
        tree.queue.open_session("empty-session")
        report = query_session(tree.config_dir, "empty-session")

        assert report["session_id"] == "empty-session"
        assert set(report) == {"session_id", "sessions", "runs"}
        assert set(report["sessions"]) == {"empty-session"}
        session = report["sessions"]["empty-session"]
        assert set(session) == {"kind", "parent_session_id", "usage"}
        assert session["kind"] == "orchestrator"
        assert session["parent_session_id"] is None
        # The stub plugin observes the session, so usage is populated once.
        assert session["usage"]["total_tokens"] == PI_USAGE["total_tokens"]
        assert session["usage"]["provider_calls"] is None
        assert report["runs"] == {}
    finally:
        tree.queue.close()
