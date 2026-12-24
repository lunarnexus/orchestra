"""Whole-run retention pruning for Orchestra 2."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from .queue import Job, JobQueue

Mode = Literal["dry_run", "delete"]


@dataclass(frozen=True)
class PruneCandidate:
    """One whole run selected by the retention window."""

    run_id: str
    job_ids: tuple[str, ...]
    reference_at: datetime
    artifact_paths: tuple[Path, ...]
    stop_path: Path


@dataclass(frozen=True)
class PruneSkip:
    """A run retained because it is active, recent, or still referenced."""

    run_id: str
    reason: str


@dataclass(frozen=True)
class PruneResult:
    """Candidates selected and runs deleted by one pruning pass."""

    mode: Mode
    cutoff: datetime
    candidates: tuple[PruneCandidate, ...]
    skipped: tuple[PruneSkip, ...]
    deleted_runs: tuple[str, ...] = ()


class Prune:
    """Select and, when explicitly requested, delete complete old runs."""

    def __init__(
        self,
        *,
        queue: JobQueue,
        state_dir: str | Path,
        retention_days: int,
        project_root: str | Path,
        now: datetime | None = None,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days must be a positive integer")
        self._queue = queue
        self._state_dir = Path(state_dir)
        self._project_root = Path(project_root)
        self._retention_days = retention_days
        self._now = now or datetime.now(UTC)
        if self._now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        self._now = self._now.astimezone(UTC)
        self._root = self._project_root.resolve()
        self._state = self._state_dir.resolve()
        if not self._state.is_relative_to(self._root):
            raise ValueError("state directory must be inside the project root")
        queue_path = Path(queue._path).resolve()
        if not queue_path.is_relative_to(self._root):
            raise ValueError("queue database must be inside the project root")

    def run(self, mode: Mode = "dry_run") -> PruneResult:
        """Report old whole runs, or delete exactly those runs when requested."""
        if mode not in {"dry_run", "delete"}:
            raise ValueError(f"unsupported prune mode {mode!r}; expected 'dry_run' or 'delete'")
        cutoff = self._now - timedelta(days=self._retention_days)
        if not self._token_allows_run():
            return PruneResult(
                mode=mode,
                cutoff=cutoff,
                candidates=(),
                skipped=(PruneSkip("*", "prune already ran within the last 24 hours"),),
            )
        if mode == "dry_run":
            return self._plan(self._queue.list_jobs(), cutoff, mode)

        with self._queue._transaction():
            jobs = self._queue.list_jobs()
            result = self._plan(jobs, cutoff, mode)
            cleaned, errors = self._delete_files(result.candidates)
            # A failed run stays in the queue along with its prerequisites.
            blocked = self._retained_dependent_runs(jobs, {c.run_id for c in cleaned})
            deleted = tuple(c for c in cleaned if c.run_id not in blocked)
            self._delete_rows(deleted)
        if errors:
            raise RuntimeError("prune file cleanup failed: " + "; ".join(errors))
        return replace(result, deleted_runs=tuple(c.run_id for c in deleted))

    def _token_allows_run(self) -> bool:
        """Claim the 24-hour window at ``state/prune.lock``; False if another
        caller already pruned within the last 24 hours.

        Missing token: claim it (now + 24h) and proceed. Existing token still
        in the future: exit without pruning. Expired token: claim it and proceed.
        """
        path = self._checked_path(self._state / "prune.lock")
        if path.exists():
            try:
                expiry = datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
            except ValueError as exc:
                raise ValueError(f"invalid prune token in {path}: {exc}") from exc
            if expiry.tzinfo is None:
                raise ValueError(f"prune token in {path} is not timezone-aware")
            if expiry.astimezone(UTC) > self._now:
                return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((self._now + timedelta(hours=24)).isoformat(), encoding="utf-8")
        return True

    def _plan(
        self, jobs: tuple[Job, ...], cutoff: datetime, mode: Mode
    ) -> PruneResult:
        jobs_by_run: dict[str, list[Job]] = {}
        for job in jobs:
            jobs_by_run.setdefault(job.run_id, []).append(job)

        candidates: list[PruneCandidate] = []
        skipped: list[PruneSkip] = []
        for run_id in sorted(jobs_by_run):
            run_jobs = jobs_by_run[run_id]
            if any(not job.is_terminal for job in run_jobs):
                skipped.append(PruneSkip(run_id, "run has active jobs"))
                continue

            # A run with any recent activity remains intact as a whole.
            reference_at = max(self._job_timestamp(job) for job in run_jobs)
            if reference_at >= cutoff:
                skipped.append(PruneSkip(run_id, "run is within the retention window"))
                continue

            candidates.append(
                PruneCandidate(
                    run_id=run_id,
                    job_ids=tuple(job.job_id for job in run_jobs),
                    reference_at=reference_at,
                    artifact_paths=self._artifact_paths(run_id),
                    stop_path=self._checked_path(self._state / "stops" / run_id),
                )
            )

        candidate_ids = {candidate.run_id for candidate in candidates}
        blocked = self._retained_dependent_runs(jobs, candidate_ids)
        if blocked:
            candidates = [
                candidate for candidate in candidates if candidate.run_id not in blocked
            ]
            skipped.extend(
                PruneSkip(run_id, "run is a prerequisite of a retained run")
                for run_id in sorted(blocked)
            )
        skipped.sort(key=lambda skip: skip.run_id)
        return PruneResult(
            mode=mode,
            cutoff=cutoff,
            candidates=tuple(candidates),
            skipped=tuple(skipped),
        )

    @staticmethod
    def _job_timestamp(job: Job) -> datetime:
        value = job.finished_at
        if value is None:
            raise ValueError(
                f"job {job.job_id!r} has status {job.status!r} but finished_at is missing"
            )
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid timestamp for job {job.job_id!r}: {value!r}") from exc
        if timestamp.tzinfo is None:
            raise ValueError(f"timestamp for job {job.job_id!r} is not timezone-aware")
        return timestamp.astimezone(UTC)

    @staticmethod
    def _retained_dependent_runs(
        jobs: tuple[Job, ...], candidate_run_ids: set[str]
    ) -> set[str]:
        """Find candidates needed directly or transitively by retained runs."""
        if not candidate_run_ids:
            return set()
        jobs_by_id = {job.job_id: job for job in jobs}
        candidate_run_ids = set(candidate_run_ids)
        retained_run_ids = {job.run_id for job in jobs} - candidate_run_ids
        run_prerequisites: dict[str, set[str]] = {}
        for job in jobs:
            for prerequisite_id in job.prerequisites:
                prerequisite = jobs_by_id.get(prerequisite_id)
                if prerequisite is not None:
                    run_prerequisites.setdefault(job.run_id, set()).add(
                        prerequisite.run_id
                    )

        # Walk backwards from every retained run through its prerequisites.
        # Anything reachable in the candidate set must remain, otherwise its
        # retained dependent would be left with a missing prerequisite.
        blocked: set[str] = set()
        pending = list(retained_run_ids)
        seen = set(retained_run_ids)
        while pending:
            run_id = pending.pop()
            for prerequisite_run_id in run_prerequisites.get(run_id, ()):
                if prerequisite_run_id in seen:
                    continue
                seen.add(prerequisite_run_id)
                if prerequisite_run_id in candidate_run_ids:
                    blocked.add(prerequisite_run_id)
                pending.append(prerequisite_run_id)
        return blocked

    def _checked_path(self, path: Path) -> Path:
        resolved = path.resolve()
        if not resolved.is_relative_to(self._state) or not resolved.is_relative_to(self._root):
            raise ValueError(f"prune path escapes the project root: {path}")
        return path

    def _artifact_paths(self, run_id: str) -> tuple[Path, ...]:
        if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
            raise ValueError(f"unsafe run id for artifact paths: {run_id!r}")
        artifact_root = self._state / "artifacts"
        resolved_root = artifact_root.resolve()
        paths: list[Path] = []
        for path in (artifact_root / run_id, artifact_root / f"{run_id}.jsonl"):
            resolved = path.resolve()
            if not resolved.is_relative_to(resolved_root) or not resolved.is_relative_to(
                self._root
            ):
                raise ValueError(f"artifact path escapes the project root: {path}")
            if path.exists() or path.is_symlink():
                paths.append(path)
        return tuple(paths)

    def _delete_rows(self, candidates: tuple[PruneCandidate, ...]) -> None:
        if not candidates:
            return
        run_ids = tuple(candidate.run_id for candidate in candidates)
        placeholders = ",".join("?" for _ in run_ids)
        self._queue._conn.execute(
            f"DELETE FROM job_prerequisites WHERE job_id IN "
            f"(SELECT job_id FROM jobs WHERE run_id IN ({placeholders})) "
            f"OR prerequisite_id IN "
            f"(SELECT job_id FROM jobs WHERE run_id IN ({placeholders}))",
            (*run_ids, *run_ids),
        )
        deleted = self._queue._conn.execute(
            f"DELETE FROM jobs WHERE run_id IN ({placeholders})", run_ids
        ).rowcount
        expected = sum(len(candidate.job_ids) for candidate in candidates)
        if deleted != expected:
            raise ValueError(
                f"expected to delete {expected} jobs, deleted {deleted}; rolling back"
            )

    def _delete_files(
        self, candidates: tuple[PruneCandidate, ...]
    ) -> tuple[list[PruneCandidate], list[str]]:
        cleaned: list[PruneCandidate] = []
        errors: list[str] = []
        for candidate in candidates:
            previous_errors = len(errors)
            for path in (*candidate.artifact_paths, candidate.stop_path):
                try:
                    self._checked_path(path)
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    elif path.is_dir():
                        shutil.rmtree(path)
                except (OSError, ValueError) as exc:
                    errors.append(f"run {candidate.run_id!r}, {path}: {exc}")
            if len(errors) == previous_errors:
                cleaned.append(candidate)
        return cleaned, errors
