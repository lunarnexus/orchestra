"""Behavior tests for Orchestra 2 subagent-subtree metrics queries (US2).

A subagent-session query must return only that session and its descendants,
with ancestors and siblings excluded, and fail simply for unknown session IDs.

Fixtures are real: a real ``JobQueue`` in ``tmp_path`` builds the tree, real
``artifacts.append`` records back each job, and a complete config directory is
written to disk. The only substituted piece is the discovered plugin bundle
(monkeypatched via ``orchestra.plugins.discover``), exposing the optional
``native_session_id`` and ``session_usage`` plugin exports per
``contracts/plugin-usage.md``.
"""

from __future__ import annotations

import json
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from orchestra import artifacts, plugins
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

# Canonical usage observation shape from data-model.md; provider_calls is
# null for this plugin (unsupported, like Pi).
USAGE = {
    "input_tokens": 120,
    "output_tokens": 80,
    "cache_read_tokens": 10,
    "cache_write_tokens": 5,
    "reasoning_tokens": 20,
    "total_tokens": 215,
    "cost_usd": 0.01,
    "provider_calls": None,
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


def install_fake_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point plugin discovery at one fake bundle with the two optional exports.

    ``native_session_id`` maps a job to a deterministic plugin-native worker
    session id; ``session_usage`` returns a fixed canonical observation for
    every session it is asked about.
    """
    module = types.ModuleType("fake_plugin")
    module.native_session_id = lambda job_id: f"native-{job_id}"  # type: ignore[attr-defined]
    module.session_usage = lambda session_id: dict(USAGE)  # type: ignore[attr-defined]
    monkeypatch.setattr("orchestra.plugins.discover", lambda: {"fake": module})


class Tree:
    """A real queue-backed session tree with known session identities."""

    def __init__(
        self,
        config_dir: Path,
        state_dir: Path,
        queue: JobQueue,
        jobs: dict[str, Job],
        sessions: dict[str, str],
    ) -> None:
        self.config_dir = config_dir
        self.state_dir = state_dir
        self.queue = queue
        self.jobs = jobs
        self.sessions = sessions

    def session(self, name: str) -> str:
        return self.sessions[name]

    def job(self, name: str) -> Job:
        return self.jobs[name]


def build_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tree:
    """Orchestrator ``orch-root`` with three children; child A has two grandchildren.

    Tree (job -> native worker session via the fake plugin export)::

        orch-root
        |- J1 -> worker_a
        |   |- J4 -> worker_a1   (owned by worker_a)
        |   `- J5 -> worker_a2   (owned by worker_a)
        |- J2 -> worker_b        (leaf)
        `- J3 -> worker_c        (leaf sibling)
    """
    config_dir, state_dir = write_config(tmp_path)
    install_fake_plugin(monkeypatch)
    queue = JobQueue(state_dir / "queue.db")

    orch_root = "orch-root"
    j1 = queue.add_job(run_id="run-a", parent_session=orch_root, role="builder", model="m1")
    j2 = queue.add_job(run_id="run-a", parent_session=orch_root, role="builder", model="m1")
    j3 = queue.add_job(
        run_id="run-a",
        parent_session=orch_root,
        role="verifier",
        model="m1",
        prerequisites=(j1.job_id,),
    )
    worker_a = f"native-{j1.job_id}"
    j4 = queue.add_job(run_id="run-b", parent_session=worker_a, role="builder", model="m1")
    j5 = queue.add_job(
        run_id="run-b",
        parent_session=worker_a,
        role="verifier",
        model="m1",
        prerequisites=(j4.job_id,),
    )

    # Run every job to a terminal state so the snapshot has real timings.
    while True:
        job = queue.claim_next(global_limit=6, per_session_limit=3)
        if job is None:
            break
        queue.complete_job(job.job_id, "succeeded")

    # Real artifact records for every job, so the snapshot has task/response
    # sources alongside the queue rows.
    stamp = datetime.now(UTC).isoformat()
    jobs = {"j1": j1, "j2": j2, "j3": j3, "j4": j4, "j5": j5}
    for job in jobs.values():
        artifacts.append(
            state_dir,
            job.run_id,
            artifacts.Task(
                job_id=job.job_id, timestamp=stamp, prompt=f"do {job.role} work", role=job.role
            ),
        )
        artifacts.append(
            state_dir,
            job.run_id,
            artifacts.Response(job_id=job.job_id, timestamp=stamp, response="done"),
        )

    sessions = {
        "orch_root": orch_root,
        "worker_a": worker_a,
        "worker_a1": f"native-{j4.job_id}",
        "worker_a2": f"native-{j5.job_id}",
        "worker_b": f"native-{j2.job_id}",
        "worker_c": f"native-{j3.job_id}",
    }
    return Tree(config_dir, state_dir, queue, jobs, sessions)


def query_session(config_dir: Path, session_id: str) -> dict[str, Any]:
    """Call the public metrics entry; imported lazily so unimplemented metrics
    fails the tests for the right reason (missing metrics), not a collection
    import error."""
    from orchestra.metrics import session_metrics

    return session_metrics(session_id, config_dir=config_dir)


def test_subagent_query_includes_session_and_descendants_excluding_ancestors_and_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_tree(tmp_path, monkeypatch)
    try:
        report = query_session(tree.config_dir, tree.session("worker_a"))

        # Queried root identity, and JSON-compatible report shape.
        assert report["session_id"] == tree.session("worker_a")
        json.dumps(report)  # must not raise: report is JSON-capable

        # Detail-only shape: exactly the top-level keys, no summaries/counts.
        assert set(report) == {"session_id", "sessions", "runs"}
        assert "summary" not in report

        sessions = report["sessions"]
        # The queried session and its descendants are included.
        assert set(sessions) == {
            tree.session("worker_a"),
            tree.session("worker_a1"),
            tree.session("worker_a2"),
        }
        # The orchestrator parent and sibling subagents are excluded.
        assert tree.session("orch_root") not in sessions
        assert tree.session("worker_b") not in sessions
        assert tree.session("worker_c") not in sessions

        # Every session detail is exactly {kind, parent_session_id, usage}:
        # no duplicated map-key field, no per-session tasks, no summary. Usage
        # lives only on the session (never on a task), from the plugin.
        for session in sessions.values():
            assert set(session) == {"kind", "parent_session_id", "usage"}
            assert session["kind"] in ("orchestrator", "subagent")
            assert isinstance(session["usage"], dict)
            assert session["usage"] == USAGE
        assert sessions[tree.session("worker_a")]["kind"] == "subagent"

        # Parent links: descendants point at the queried session; the queried
        # session points at the excluded orchestrator root.
        assert sessions[tree.session("worker_a1")]["parent_session_id"] == tree.session(
            "worker_a"
        )
        assert sessions[tree.session("worker_a2")]["parent_session_id"] == tree.session(
            "worker_a"
        )
        assert sessions[tree.session("worker_a")]["parent_session_id"] == tree.session(
            "orch_root"
        )

        # Runs are keyed by run id, each exactly {returned, category, tasks}.
        # Shared run-a also owns sibling jobs j2/j3: those must not leak in.
        # Runs cover only included jobs, so run-a holds just the producing job
        # and is returned (all included jobs are terminal).
        assert set(report["runs"]) == {"run-a", "run-b"}
        for run in report["runs"].values():
            assert set(run) == {"returned", "category", "tasks"}
        run_a = report["runs"]["run-a"]
        assert run_a["returned"] is True
        assert run_a["category"] == "all_succeeded"
        assert [task["job_id"] for task in run_a["tasks"]] == [tree.job("j1").job_id]
        run_b = report["runs"]["run-b"]
        assert run_b["returned"] is True
        assert run_b["category"] == "all_succeeded"

        # Transitive descendant traversal: the producing job of the queried
        # session appears in its run, and the jobs owned by the queried
        # session map to the grandchild sessions. Each task appears exactly
        # once, in sequence order, with the exact detail-only task fields.
        tasks = [task for run in report["runs"].values() for task in run["tasks"]]
        assert {task["job_id"] for task in tasks} == {
            tree.job("j1").job_id,
            tree.job("j4").job_id,
            tree.job("j5").job_id,
        }
        assert [task["job_id"] for task in run_b["tasks"]] == [
            tree.job("j4").job_id,
            tree.job("j5").job_id,
        ]
        by_id = {task["job_id"]: task for task in tasks}
        for task in tasks:
            assert set(task) == {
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
            assert "usage" not in task
            assert "run_id" not in task
            assert task["failure_category"] is None  # no Response category recorded
            assert task["status"] == "succeeded"
            assert task["duration_seconds"] is not None
        assert by_id[tree.job("j1").job_id]["parent_session_id"] == tree.session("orch_root")
        assert by_id[tree.job("j1").job_id]["session_id"] == tree.session("worker_a")
        assert by_id[tree.job("j1").job_id]["sequence"] == 1
        assert by_id[tree.job("j1").job_id]["auto_verify"] is False
        assert by_id[tree.job("j4").job_id]["parent_session_id"] == tree.session("worker_a")
        assert by_id[tree.job("j4").job_id]["session_id"] == tree.session("worker_a1")
        assert by_id[tree.job("j4").job_id]["sequence"] == 1
        assert by_id[tree.job("j5").job_id]["parent_session_id"] == tree.session("worker_a")
        assert by_id[tree.job("j5").job_id]["session_id"] == tree.session("worker_a2")
        assert by_id[tree.job("j5").job_id]["sequence"] == 2
        assert by_id[tree.job("j5").job_id]["auto_verify"] is True
        assert by_id[tree.job("j5").job_id]["auto_verify_disagreement"] is False
    finally:
        tree.queue.close()


def test_subagent_without_descendants_returns_only_that_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_tree(tmp_path, monkeypatch)
    try:
        report = query_session(tree.config_dir, tree.session("worker_b"))

        # A leaf subagent query returns only that session.
        assert report["session_id"] == tree.session("worker_b")
        assert set(report["sessions"]) == {tree.session("worker_b")}

        session = report["sessions"][tree.session("worker_b")]
        # A session that owns no jobs is a plugin-native subagent.
        assert session["kind"] == "subagent"
        assert session["parent_session_id"] == tree.session("orch_root")

        # Detail-only session shape: exactly {kind, parent_session_id, usage},
        # with the plugin's canonical usage on the session itself.
        assert set(session) == {"kind", "parent_session_id", "usage"}
        assert session["usage"] == USAGE
        assert "summary" not in session
        assert "tasks" not in session
        assert set(report) == {"session_id", "sessions", "runs"}
        assert "summary" not in report

        # The leaf's run is shared with ancestor/sibling jobs j1/j3: only the
        # producing job appears, once, in its own run record, and the run is
        # returned (runs cover only included jobs, all terminal here).
        assert set(report["runs"]) == {"run-a"}
        run = report["runs"]["run-a"]
        assert set(run) == {"returned", "category", "tasks"}
        assert run["returned"] is True
        assert run["category"] == "all_succeeded"
        assert len(run["tasks"]) == 1
        task = run["tasks"][0]
        assert task["job_id"] == tree.job("j2").job_id
        assert "run_id" not in task
        assert task["role"] == tree.job("j2").role
        assert task["model"] == tree.job("j2").model
        assert task["status"] == "succeeded"
        assert task["failure_category"] is None
        assert task["session_id"] == tree.session("worker_b")
        assert task["parent_session_id"] == tree.session("orch_root")
        assert task["duration_seconds"] is not None
        assert task["auto_verify"] is False
        assert task["auto_verify_disagreement"] is False
        # Usage is linked via session_id -> sessions, not duplicated on the task.
        assert "usage" not in task
    finally:
        tree.queue.close()


def test_unknown_session_id_raises_simple_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = build_tree(tmp_path, monkeypatch)
    try:
        # Make the stub plugin's usage recognition selective -- a canonical
        # observation only for the sessions this test creates, None for
        # everything else -- so an unknown ID has no recognizing source and
        # the rejection below is about the unknown ID, not a permissive stub.
        known_ids = set(tree.sessions.values())
        monkeypatch.setattr(
            plugins.discover()["fake"],
            "session_usage",
            lambda session_id: dict(USAGE) if session_id in known_ids else None,
        )

        # Anchor: the metrics entry works for a known session, so the failure
        # below is about the unknown ID, not a broken entry point.
        worker_c = tree.session("worker_c")
        known = query_session(tree.config_dir, worker_c)
        assert known["session_id"] == worker_c

        # No fallback resolution or partial report: an unknown session ID
        # fails simply with the metrics module's simple error.
        from orchestra.metrics import MetricsError

        with pytest.raises(MetricsError):
            query_session(tree.config_dir, "no-such-session")
    finally:
        tree.queue.close()