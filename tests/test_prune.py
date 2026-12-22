"""Retention pruning behavior for Orchestra 2, using temporary fixture state."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from orchestra.prune import Prune
from orchestra.queue import JobQueue

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


def _add_run(
    queue: JobQueue,
    db_path: Path,
    run_id: str,
    age_days: int,
    *,
    terminal: bool = True,
) -> None:
    job = queue.add_job(
        run_id=run_id,
        parent_session="session",
        role="builder",
        model="m1",
    )
    if terminal:
        claimed = queue.claim_next(
            global_limit=10, per_session_limit=10, run_id=run_id
        )
        assert claimed is not None
        queue.complete_job(claimed.job_id, "succeeded")
    timestamp = (NOW - timedelta(days=age_days)).isoformat()
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
            (timestamp, timestamp if terminal else None, job.job_id),
        )


def _add_artifacts(state_dir: Path, run_id: str, *, whole_file: bool = False) -> None:
    run_dir = state_dir / "artifacts" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{run_id}:1.output").write_text("output\n", encoding="utf-8")
    if whole_file:
        (state_dir / "artifacts" / f"{run_id}.jsonl").write_text(
            "{}\n", encoding="utf-8"
        )


def _prune(
    queue: JobQueue,
    state_dir: Path,
    root: Path,
    days: int,
    *,
    now: datetime = NOW,
) -> Prune:
    return Prune(
        queue=queue,
        state_dir=state_dir,
        retention_days=days,
        project_root=root,
        now=now,
    )


def test_dry_run_selects_incremental_whole_runs_without_changes(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_run(queue, db_path, "middle", 45)
        _add_run(queue, db_path, "recent", 10)
        _add_run(queue, db_path, "active", 200, terminal=False)
        for run_id in ("old", "middle", "recent", "active"):
            _add_artifacts(state_dir, run_id, whole_file=run_id == "old")
        before_jobs = queue.list_jobs()
        before_artifacts = {
            path: path.read_bytes()
            for path in (state_dir / "artifacts").rglob("*")
            if path.is_file()
        }

        first = _prune(queue, state_dir, tmp_path, 90).run()
        assert {candidate.run_id for candidate in first.candidates} == {"old"}
        old = next(candidate for candidate in first.candidates if candidate.run_id == "old")
        assert set(old.artifact_paths) == {
            state_dir / "artifacts" / "old",
            state_dir / "artifacts" / "old.jsonl",
        }
        assert "active" in {skip.run_id for skip in first.skipped}

        second = _prune(
            queue, state_dir, tmp_path, 30, now=NOW + timedelta(hours=25)
        ).run(mode="dry_run")
        assert {candidate.run_id for candidate in second.candidates} == {
            "old",
            "middle",
        }

        third = _prune(
            queue, state_dir, tmp_path, 5, now=NOW + timedelta(hours=50)
        ).run()
        assert {candidate.run_id for candidate in third.candidates} == {
            "old",
            "middle",
            "recent",
        }
        assert "active" in {skip.run_id for skip in third.skipped}
        assert first.deleted_runs == second.deleted_runs == third.deleted_runs == ()

        assert queue.list_jobs() == before_jobs
        assert {
            path: path.read_bytes()
            for path in (state_dir / "artifacts").rglob("*")
            if path.is_file()
        } == before_artifacts
    finally:
        queue.close()


def test_dry_run_keeps_a_run_with_any_recent_job(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "mixed", 120)
        second = queue.add_job(
            run_id="mixed", parent_session="session", role="verifier", model="m1"
        )
        claimed = queue.claim_next(
            global_limit=10, per_session_limit=10, run_id="mixed"
        )
        assert claimed is not None
        queue.complete_job(claimed.job_id, "succeeded")
        recent = NOW - timedelta(days=2)
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "UPDATE jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
                (recent.isoformat(), recent.isoformat(), second.job_id),
            )

        result = _prune(queue, state_dir, tmp_path, 30).run()

        assert result.candidates == ()
        assert {skip.run_id for skip in result.skipped} == {"mixed"}
    finally:
        queue.close()


def test_dry_run_rejects_queue_outside_project_root(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    queue = JobQueue(tmp_path / "outside" / "queue.db")
    try:
        with pytest.raises(ValueError, match="queue database"):
            Prune(
                queue=queue,
                state_dir=project_root / "state",
                retention_days=90,
                project_root=project_root,
                now=NOW,
            )
    finally:
        queue.close()


def test_dry_run_rejects_state_outside_project_root(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    queue = JobQueue(tmp_path / "outside" / "queue.db")
    try:
        with pytest.raises(ValueError, match="project root"):
            Prune(
                queue=queue,
                state_dir=tmp_path / "outside" / "state",
                retention_days=90,
                project_root=project_root,
                now=NOW,
            ).run()
    finally:
        queue.close()


def test_delete_mode_removes_selected_whole_runs_only(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_run(queue, db_path, "middle", 45)
        _add_run(queue, db_path, "recent", 10)
        for run_id in ("old", "middle", "recent"):
            _add_artifacts(state_dir, run_id, whole_file=run_id == "old")
        stop = state_dir / "stops" / "old"
        stop.parent.mkdir(parents=True)
        stop.write_text("stop\n", encoding="utf-8")

        result = _prune(queue, state_dir, tmp_path, 90).run(mode="delete")

        assert result.deleted_runs == ("old",)
        assert {job.run_id for job in queue.list_jobs()} == {"middle", "recent"}
        assert not (state_dir / "artifacts" / "old").exists()
        assert not (state_dir / "artifacts" / "old.jsonl").exists()
        assert not stop.exists()
        assert (state_dir / "artifacts" / "middle").exists()
        assert (state_dir / "artifacts" / "middle.jsonl").exists() is False
        assert (state_dir / "artifacts" / "recent").exists()
    finally:
        queue.close()


def test_delete_mode_preserves_active_and_recent_runs(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_run(queue, db_path, "active", 200, terminal=False)
        _add_run(queue, db_path, "recent", 10)
        for run_id in ("old", "active", "recent"):
            _add_artifacts(state_dir, run_id)

        result = _prune(queue, state_dir, tmp_path, 30).run(mode="delete")

        assert result.deleted_runs == ("old",)
        assert {job.run_id for job in queue.list_jobs()} == {"active", "recent"}
        assert (state_dir / "artifacts" / "active").exists()
        assert (state_dir / "artifacts" / "recent").exists()
    finally:
        queue.close()


def test_delete_mode_keeps_old_prerequisites_of_retained_runs(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        old_job = queue.list_jobs("old")[0]
        recent_job = queue.add_job(
            run_id="recent",
            parent_session="session",
            role="verifier",
            model="m1",
            prerequisites=(old_job.job_id,),
        )
        claimed = queue.claim_next(
            global_limit=10, per_session_limit=10, run_id="recent"
        )
        assert claimed is not None
        queue.complete_job(claimed.job_id, "succeeded")
        recent = (NOW - timedelta(days=10)).isoformat()
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "UPDATE jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
                (recent, recent, recent_job.job_id),
            )
        _add_artifacts(state_dir, "old")
        _add_artifacts(state_dir, "recent")

        result = _prune(queue, state_dir, tmp_path, 30).run(mode="delete")

        assert result.deleted_runs == ()
        assert {job.run_id for job in queue.list_jobs()} == {"old", "recent"}
        assert (state_dir / "artifacts" / "old").exists()
    finally:
        queue.close()


def test_file_failure_keeps_run_rows_and_continues_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    with JobQueue(db_path) as queue:
        for run_id in ("blocked", "other"):
            _add_run(queue, db_path, run_id, 120)
            _add_artifacts(state_dir, run_id, whole_file=True)
        blocked_file = state_dir / "artifacts" / "blocked.jsonl"
        unlink = Path.unlink

        def fail_one_path(path: Path) -> None:
            if path == blocked_file:
                raise PermissionError("fixture denied deletion")
            unlink(path)

        monkeypatch.setattr(Path, "unlink", fail_one_path)
        with pytest.raises(RuntimeError, match=r"blocked.*blocked\.jsonl.*fixture denied deletion"):
            _prune(queue, state_dir, tmp_path, 90).run(mode="delete")

        assert [job.run_id for job in queue.list_jobs()] == ["blocked"]
        assert set(blocked_file.parent.iterdir()) == {blocked_file}


def test_database_failure_leaves_rows_after_files_are_removed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    with JobQueue(db_path) as queue:
        _add_run(queue, db_path, "old", 120)
        _add_artifacts(state_dir, "old", whole_file=True)
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TRIGGER reject_prune BEFORE DELETE ON jobs "
                "BEGIN SELECT RAISE(ABORT, 'fixture denied row deletion'); END"
            )

        with pytest.raises(sqlite3.IntegrityError, match="fixture denied row deletion"):
            _prune(queue, state_dir, tmp_path, 90).run(mode="delete")

        assert [job.run_id for job in queue.list_jobs()] == ["old"]
        assert not list((state_dir / "artifacts").iterdir())

        with sqlite3.connect(db_path) as connection:
            connection.execute("DROP TRIGGER reject_prune")
        later = _prune(queue, state_dir, tmp_path, 90, now=NOW + timedelta(days=1))
        assert later.run(mode="delete").deleted_runs == ("old",)
        assert queue.list_jobs() == ()


def test_delete_mode_applies_retention_to_unreported_history(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        queue.open_session("session")
        _add_run(queue, db_path, "old", 120)
        assert queue.snapshot("session").ready_run_ids == ("old",)

        result = _prune(queue, state_dir, tmp_path, 90).run(mode="delete")

        assert result.deleted_runs == ("old",)
        assert queue.list_jobs("old") == ()
        assert queue.snapshot("session").ready_run_ids == ()
    finally:
        queue.close()


def test_terminal_job_without_finished_at_raises_error(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "inconsistent", 120)
        job = queue.list_jobs("inconsistent")[0]
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "UPDATE jobs SET finished_at = NULL WHERE job_id = ?", (job.job_id,)
            )

        with pytest.raises(
            ValueError,
            match=f"job {job.job_id!r} has status 'succeeded' but finished_at is missing",
        ):
            _prune(queue, state_dir, tmp_path, 90).run()
    finally:
        queue.close()


def test_dry_run_remains_read_only(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_artifacts(state_dir, "old", whole_file=True)

        result = _prune(queue, state_dir, tmp_path, 90).run()

        assert result.deleted_runs == ()
        assert [job.run_id for job in queue.list_jobs()] == ["old"]
        assert (state_dir / "artifacts" / "old").exists()
        assert (state_dir / "artifacts" / "old.jsonl").exists()
    finally:
        queue.close()


def test_second_caller_within_24_hours_exits_without_pruning(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_run(queue, db_path, "recent", 10)
        _add_artifacts(state_dir, "old")

        first = _prune(queue, state_dir, tmp_path, 90).run(mode="delete")
        assert first.deleted_runs == ("old",)
        token = state_dir / "prune.lock"
        assert token.exists()
        assert datetime.fromisoformat(token.read_text(encoding="utf-8")) == NOW + timedelta(hours=24)

        # A second caller inside the window exits without planning or deleting.
        _add_run(queue, db_path, "another_old", 120)
        second = _prune(queue, state_dir, tmp_path, 90).run(mode="delete")
        assert second.candidates == ()
        assert second.deleted_runs == ()
        assert [skip.reason for skip in second.skipped] == [
            "prune already ran within the last 24 hours"
        ]
        assert {job.run_id for job in queue.list_jobs()} == {"recent", "another_old"}
    finally:
        queue.close()


def test_expired_token_lets_the_next_caller_proceed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "queue.db"
    queue = JobQueue(db_path)
    try:
        _add_run(queue, db_path, "old", 120)
        _add_run(queue, db_path, "recent", 10)

        first = _prune(queue, state_dir, tmp_path, 90).run(mode="delete")
        assert first.deleted_runs == ("old",)

        # The token has expired for a caller arriving more than 24 hours later.
        _add_run(queue, db_path, "another_old", 120)
        later = _prune(
            queue, state_dir, tmp_path, 90, now=NOW + timedelta(hours=25)
        ).run(mode="delete")
        assert later.deleted_runs == ("another_old",)
        token = state_dir / "prune.lock"
        assert datetime.fromisoformat(token.read_text(encoding="utf-8")) == NOW + timedelta(
            hours=25 + 24
        )
    finally:
        queue.close()
