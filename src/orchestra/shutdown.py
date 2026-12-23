"""Clean up work launched by the current Orchestra connection."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from orchestra.dispatcher import record_response
from orchestra.guidance import CANCEL_REASON_MARK, CANCELLED_BY_REQUEST
from orchestra.queue import JobQueue
from orchestra.reconcile import reconcile_abandoned
from orchestra.terminate import Termination, terminate_group


@dataclass(frozen=True)
class OwnedWorker:
    proc: subprocess.Popen[bytes]
    launch_start: float | None
    run_id: str


def shutdown_session(
    queue: JobQueue,
    state_dir: Path | str,
    parent_session: str,
    *,
    workers: Sequence[OwnedWorker],
) -> None:
    """Stop the dispatchers this connection launched and cancel their jobs."""
    from orchestra.plugin_interface import stop_sentinel

    reason = f"failed: {CANCEL_REASON_MARK}"
    runs = {worker.run_id for worker in workers}
    for run_id in runs:
        stop_sentinel(state_dir, run_id).write_text("stop\n", encoding="utf-8")
        for job in queue.fail_pending(parent_session, run_id):
            record_response(
                state_dir, run_id, job.job_id, reason, "",
                failure_category=CANCELLED_BY_REQUEST,
            )

    deadline = time.monotonic() + 15.0
    while any(worker.proc.poll() is None for worker in workers) and time.monotonic() < deadline:
        time.sleep(0.05)

    errors = []
    for worker in workers:
        if worker.proc.poll() is None:
            result = terminate_group(worker.proc.pid, worker.launch_start, grace=5.0)
            if result.outcome is not Termination.GONE:
                errors.append(f"dispatcher {worker.proc.pid}: {result.detail}")
            else:
                worker.proc.poll()

    for run_id in runs:
        reconcile_abandoned(
            queue, state_dir, run_id=run_id, parent_session=parent_session,
            reason=reason, failure_category=CANCELLED_BY_REQUEST,
        )
        errors.extend(
            f"{job.job_id} is {job.status}"
            for job in queue.list_jobs(run_id)
            if job.parent_session == parent_session and not job.is_terminal
        )
    if errors:
        raise RuntimeError("; ".join(errors))
