"""Read-only metrics report for Orchestra session trees.

``session_metrics`` resolves the Orchestra config and reads one
point-in-time snapshot of queue, artifact, and plugin usage data under
``runtime.state_dir``, returning a single JSON-compatible dict:
``{session_id, sessions, runs}`` — detail only, with no counts,
summaries, or cross-record aggregates. The report shape is defined in
``specs/001-orchestra-metrics/contracts/metrics-report.md``.

The module performs only reads; it never waits, locks, reconciles, or
mutates state.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from orchestra import artifacts, plugins
from orchestra.artifacts import Response, recall
from orchestra.config import HarnessConfig, OrchestraConfig, load_orchestra_config
from orchestra.dispatcher import resolve_answer
from orchestra.guidance import BUILDER_ROLE, VERIFIER_ROLE, categorize, is_semantic_failure
from orchestra.plugin_interface import QUEUE_FILENAME
from orchestra.queue import Job


class MetricsError(ValueError):
    """Raised for unknown sessions or malformed/unreadable required sources."""


def session_metrics(session_id: str, *, config_dir: str | Path | None = None) -> dict[str, Any]:
    """Return the JSON-compatible metrics report for a session tree.

    Accepts an orchestrator parent session ID or a plugin-native
    subagent session ID. The Orchestra config is resolved from
    ``config_dir`` and ``runtime.state_dir`` provides the read-only
    data sources for the report.
    """
    config = load_orchestra_config(config_dir)
    return _build_report(session_id, config)


def _build_report(session_id: str, config: OrchestraConfig) -> dict[str, Any]:
    """Assemble the top-level report for ``session_id`` under ``config``.

    Tree traversal collects the root and every descendant session with
    its single usage observation and the jobs owned by included sessions
    (for a subagent root, including the job that produced it); only those
    jobs feed the ``runs`` records, grouped once per run in sequence
    order with each task's ``failure_category`` from the already-read
    response records and its derived ``auto_verify_disagreement`` flag.
    """
    jobs = _load_jobs(config.runtime.state_dir)
    discovered = plugins.discover()
    native_ids: dict[str, str | None] = {}
    usage_cache: dict[str, tuple[dict[str, float | int | None], bool]] = {}
    sessions, included = _snapshot_sessions(
        session_id, jobs, discovered, config, native_ids, usage_cache
    )
    return {
        "session_id": session_id,
        "sessions": sessions,
        "runs": _snapshot_runs(included, config.runtime.state_dir, discovered, config, native_ids),
    }


def _load_jobs(state_dir: Path) -> tuple[Job, ...]:
    """Every queued job as public records, read-only from the queue database.

    Opens ``<state_dir>/queue.db`` through sqlite3 in read-only URI mode:
    no writes, no schema creation, no migrations. A WAL-mode read leaves
    ``-shm``/``-wal`` sidecar files beside the database, so the sidecars this
    read creates are removed afterwards and the query leaves no trace (a
    live queue's own pre-existing sidecars are never touched). Rows map to
    the public :class:`orchestra.queue.Job` dataclass.
    """
    path = state_dir / QUEUE_FILENAME
    if not path.is_file():
        raise MetricsError(f"no queue database at {path}")
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-shm", "-wal")]
    preexisting = {sidecar: sidecar.exists() for sidecar in sidecars}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM jobs ORDER BY run_id, sequence").fetchall()
        prerequisites: dict[str, list[str]] = {}
        for row in conn.execute(
            "SELECT job_id, prerequisite_id FROM job_prerequisites"
            " ORDER BY prerequisite_id"
        ).fetchall():
            prerequisites.setdefault(str(row["job_id"]), []).append(
                str(row["prerequisite_id"])
            )
        jobs = tuple(_job_from_row(row, prerequisites) for row in rows)
    except sqlite3.Error as exc:
        raise MetricsError(f"cannot read queue database {path}: {exc}") from exc
    finally:
        conn.close()
        for sidecar, existed in preexisting.items():
            if not existed and sidecar.exists():
                sidecar.unlink()
    return jobs


def _job_from_row(row: sqlite3.Row, prerequisites: dict[str, list[str]]) -> Job:
    """Map one ``jobs`` row to the public :class:`Job` dataclass."""
    job_id = str(row["job_id"])
    return Job(
        job_id=job_id,
        run_id=str(row["run_id"]),
        sequence=int(row["sequence"]),
        parent_session=str(row["parent_session"]),
        role=str(row["role"]),
        model=str(row["model"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        prerequisites=tuple(prerequisites.get(job_id, ())),
        created_at=str(row["created_at"]),
        started_at=None if row["started_at"] is None else str(row["started_at"]),
        finished_at=(
            None if row["finished_at"] is None else str(row["finished_at"])
        ),
        soft_timeout=(
            None if row["soft_timeout"] is None else int(row["soft_timeout"])
        ),
        hard_timeout=(
            None if row["hard_timeout"] is None else int(row["hard_timeout"])
        ),
        turn_limit=(
            None if row["turn_limit"] is None else int(row["turn_limit"])
        ),
        dispatcher_token=(
            None if row["dispatcher_token"] is None else str(row["dispatcher_token"])
        ),
        child_pgid=None if row["child_pgid"] is None else int(row["child_pgid"]),
        child_start=None if row["child_start"] is None else float(row["child_start"]),
    )


def _snapshot_sessions(
    session_id: str,
    jobs: tuple[Job, ...],
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    native_ids: dict[str, str | None],
    usage_cache: dict[str, tuple[dict[str, float | int | None], bool]],
) -> tuple[dict[str, dict[str, Any]], tuple[Job, ...]]:
    """Traverse the session tree rooted at ``session_id`` and build details.

    The root is queue ownership (a job whose ``parent_session`` is it), a
    plugin-recognized native session (the job whose ``native_session_id``
    export maps to it, even when it owns no jobs), or a plugin-recognized
    source (a discovered plugin's ``session_usage`` returns a non-``None``
    observation for it, looked up once and reused as the root's usage);
    every included session's owned jobs map to their worker native
    sessions, which become child sessions traversed transitively, so a
    subagent query keeps that session and its descendants while excluding
    ancestors and siblings. Each detail carries only ``kind``,
    ``parent_session_id`` (for a plugin-native root, the producing job's
    parent; ``None`` for a true orchestrator root), and ``usage`` — the
    session's single usage observation. For a subagent root, the job that
    produced the root session belongs to the root session. Returns the
    sessions mapping and the tuple of jobs owned by included sessions, in
    traversal order.
    """
    root_owned = _owned_jobs(session_id, jobs)
    root_producer = _producing_job(session_id, jobs, discovered, config, native_ids)
    if (
        not root_owned
        and root_producer is None
        and not _plugin_recognized(session_id, discovered, config, usage_cache)
    ):
        raise MetricsError(
            f"unknown session {session_id!r}: no jobs, native mapping, or plugin usage source"
        )
    root_kind = "subagent" if root_producer is not None else "orchestrator"
    sessions: dict[str, dict[str, Any]] = {}
    included: list[Job] = []
    pending: list[tuple[str, str | None, Job | None]] = [
        (session_id, root_producer.parent_session if root_producer else None, None)
    ]
    while pending:
        current_id, parent_id, source_job = pending.pop()
        if current_id in sessions:
            continue  # a worker session already reached; no duplicate nodes
        current_jobs = _owned_jobs(current_id, jobs)
        if current_id == session_id and root_producer is not None:
            current_jobs = (root_producer, *current_jobs)
        included.extend(current_jobs)
        sessions[current_id] = {
            "kind": root_kind if current_id == session_id else "subagent",
            "parent_session_id": parent_id,
            "usage": _session_usage(
                current_id, source_job, discovered, config, usage_cache
            ),
        }
        for job in current_jobs:
            worker_id = _native_session_id(job, discovered, config, native_ids)
            if worker_id is not None:
                pending.append((worker_id, current_id, job))
    return sessions, tuple(included)


def _owned_jobs(session_id: str, jobs: tuple[Job, ...]) -> tuple[Job, ...]:
    """Jobs whose ``parent_session`` is ``session_id``."""
    return tuple(job for job in jobs if job.parent_session == session_id)


def _plugin_recognized(
    session_id: str,
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    usage_cache: dict[str, tuple[dict[str, float | int | None], bool]],
) -> bool:
    """True when a discovered plugin's ``session_usage`` recognizes the session.

    The data model's third root-acceptance path: a plugin-recognized source is
    an existing session even when it owns zero jobs and no job maps natively
    to it. This is the simplest consistent acceptance rule: per
    contracts/plugin-usage.md a plugin returns ``None`` when it cannot find a
    session source for an ID, so a selective plugin (like Pi) keeps unknown
    session IDs failing simply; a plugin that returns an observation for every
    ID accepts every ID, which is the plugin's contract behavior, not a core
    fallback. Sessions no source recognizes still raise a simple error. The
    lookup is cached, so the root session's usage reuses it.
    """
    return _lookup_usage(session_id, None, discovered, config, usage_cache)[1]


def _producing_job(
    session_id: str,
    jobs: tuple[Job, ...],
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    native_ids: dict[str, str | None],
) -> Job | None:
    """The job whose mapped native session is ``session_id``, or ``None``.

    A job whose resolved runtime's ``native_session_id`` export returns
    ``session_id`` recognizes it as a plugin-native source; ``None`` when no
    job maps to the session.
    """
    for job in jobs:
        if _native_session_id(job, discovered, config, native_ids) == session_id:
            return job
    return None


def _resolve_harness(config: OrchestraConfig, role: str) -> HarnessConfig | None:
    """The role's harness config, or ``None`` for an unknown role."""
    role_config = config.catalog.roles.get(role)
    if role_config is None:
        return None
    return config.harnesses.get(role_config.harness_config)


def _native_session_id(
    job: Job,
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    cache: dict[str, str | None],
) -> str | None:
    """The job's worker native session id, or ``None`` (cached per job).

    Resolution follows the role -> harness config -> discovered bundle chain;
    a job whose runtime is not a discovered bundle, or whose bundle exports no
    ``native_session_id``, yields ``None`` rather than a guessed id.
    """
    if job.job_id in cache:
        return cache[job.job_id]
    harness = _resolve_harness(config, job.role)
    result: str | None = None
    if harness is not None and harness.harness in discovered:
        export: Callable[[str], str] | None = getattr(
            discovered[harness.harness], "native_session_id", None
        )
        if export is not None:
            result = export(job.job_id)
    cache[job.job_id] = result
    return result


def _lookup_usage(
    session_id: str,
    job: Job | None,
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    cache: dict[str, tuple[dict[str, float | int | None], bool]],
) -> tuple[dict[str, float | int | None], bool]:
    """One session's normalized usage observation, read once per session.

    A task session calls its resolved runtime's optional ``session_usage``
    export; the orchestrator root (no job runtime) tries each discovered
    plugin exporting ``session_usage`` until one returns a non-``None``
    observation. Returns the normalized observation and whether any source
    found the session. Unavailable fields stay ``None``; core holds no
    harness-specific logic.
    """
    if session_id in cache:
        return cache[session_id]
    observation: dict[str, float | int | None] | None = None
    if job is not None:
        harness = _resolve_harness(config, job.role)
        if harness is not None and harness.harness in discovered:
            export = getattr(discovered[harness.harness], "session_usage", None)
            if export is not None:
                observation = export(session_id)
    else:
        for entry in discovered.values():
            export = getattr(entry, "session_usage", None)
            if export is None:
                continue
            observation = export(session_id)
            if observation is not None:
                break
    normalized = _normalize_usage(observation)
    cache[session_id] = (normalized, observation is not None)
    return normalized, observation is not None


def _session_usage(
    session_id: str,
    job: Job | None,
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    cache: dict[str, tuple[dict[str, float | int | None], bool]],
) -> dict[str, float | int | None]:
    """One session's normalized usage observation from the plugin contract."""
    return _lookup_usage(session_id, job, discovered, config, cache)[0]


# Canonical usage keys from contracts/plugin-usage.md.
_USAGE_KEYS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "total_tokens",
    "cost_usd",
    "provider_calls",
)


def _normalize_usage(
    observation: dict[str, float | int | None] | None,
) -> dict[str, float | int | None]:
    """Canonical usage observation from an optional plugin ``session_usage`` export.

    A ``None`` return means no session source was found, so every canonical
    key is ``None`` (unavailable). Otherwise each canonical key is taken as
    observed, with missing keys filled as ``None``; observed numbers stay
    numbers and are never recomputed -- ``total_tokens`` is kept exactly as
    the plugin provides it.
    """
    if observation is None:
        return dict.fromkeys(_USAGE_KEYS)
    return {key: observation.get(key) for key in _USAGE_KEYS}


def _duration_seconds(job: Job) -> float | None:
    """``finished_at - started_at`` when both exist, else ``None``."""
    if job.started_at is None or job.finished_at is None:
        return None
    return (
        datetime.fromisoformat(job.finished_at) - datetime.fromisoformat(job.started_at)
    ).total_seconds()


def _snapshot_runs(
    jobs: tuple[Job, ...],
    state_dir: Path,
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    native_ids: dict[str, str | None],
) -> dict[str, dict[str, Any]]:
    """Run records for the included jobs, grouped once per run in sequence order.

    Each run's response records are read once through
    :func:`orchestra.artifacts.recall` and feed both the task records'
    ``failure_category`` values and the run's returned/category and
    disagreement classification. A run with every job terminal is
    ``returned`` and categorized by :func:`orchestra.guidance.categorize`
    over the recorded failure categories of its response records; a run
    with any non-terminal job is ``returned: false`` with a null category.
    """
    grouped: dict[str, list[Job]] = {}
    for job in jobs:
        grouped.setdefault(job.run_id, []).append(job)
    return {
        run_id: _run_record(
            run_id,
            sorted(run_jobs, key=lambda job: job.sequence),
            state_dir,
            recall(state_dir, run_id),
            discovered,
            config,
            native_ids,
        )
        for run_id, run_jobs in grouped.items()
    }


def _run_record(
    run_id: str,
    run_jobs: list[Job],
    state_dir: Path,
    artifact_records: tuple[artifacts.Record, ...],
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    native_ids: dict[str, str | None],
) -> dict[str, Any]:
    """One run's record: ``returned``, ``category``, and its task records.

    Task records carry exactly the data-model ``Task`` fields; each task's
    ``failure_category`` is its matching ``Response.failure_category`` or
    ``None``, never synthesized, and ``auto_verify_disagreement`` is
    derived from the run's disagreement facts using existing guidance
    semantics.
    """
    responses = {
        record.job_id: record
        for record in artifact_records
        if isinstance(record, Response)
    }
    returned = all(job.is_terminal for job in run_jobs)
    category: str | None = None
    disagreements: set[str] = set()
    if returned:
        causes = {
            job.job_id: (
                (responses[job.job_id].failure_category or "hard_failure")
                if job.job_id in responses
                else "hard_failure"
            )
            for job in run_jobs
            if job.status == "failed"
        }
        category = categorize(run_jobs, causes)
        disagreements = _disagreements(run_id, run_jobs, state_dir, responses)
    return {
        "returned": returned,
        "category": category,
        "tasks": [
            _task_record(job, responses, disagreements, discovered, config, native_ids)
            for job in run_jobs
        ],
    }


def _task_record(
    job: Job,
    responses: dict[str, Response],
    disagreements: set[str],
    discovered: dict[str, ModuleType],
    config: OrchestraConfig,
    native_ids: dict[str, str | None],
) -> dict[str, Any]:
    """One job row as a task record of the data model (exactly 14 fields)."""
    response = responses.get(job.job_id)
    return {
        "job_id": job.job_id,
        "sequence": job.sequence,
        "session_id": _native_session_id(job, discovered, config, native_ids),
        "parent_session_id": job.parent_session,
        "role": job.role,
        "model": job.model,
        "status": job.status,
        "failure_category": response.failure_category if response is not None else None,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "duration_seconds": _duration_seconds(job),
        "auto_verify": job.role == VERIFIER_ROLE,
        "auto_verify_disagreement": job.job_id in disagreements,
    }


def _disagreements(
    run_id: str,
    run_jobs: list[Job],
    state_dir: Path,
    responses: dict[str, Response],
) -> set[str]:
    """Verifier job ids disagreeing under existing guidance semantics.

    A hard disagreement is a failed verifier whose builder-style prerequisite
    succeeded; a semantic disagreement is a hard-succeeded verifier whose
    resolved answer (:func:`orchestra.dispatcher.resolve_answer`, the Results
    convention) reports a non-success verdict per
    :func:`orchestra.guidance.is_semantic_failure`. Non-terminal jobs never
    disagree.
    """
    if not all(job.is_terminal for job in run_jobs):
        return set()
    by_id = {job.job_id: job for job in run_jobs}
    disagreements: set[str] = set()
    for job in run_jobs:
        if job.role != VERIFIER_ROLE or not job.is_terminal:
            continue
        for prerequisite in job.prerequisites:
            builder = by_id.get(prerequisite)
            if (
                builder is not None
                and builder.role == BUILDER_ROLE
                and builder.status == "succeeded"
                and job.status == "failed"
            ):
                disagreements.add(job.job_id)
                break
        else:
            response = responses.get(job.job_id)
            if (
                job.status == "succeeded"
                and response is not None
                and is_semantic_failure(resolve_answer(state_dir, run_id, response))
            ):
                disagreements.add(job.job_id)
    return disagreements
