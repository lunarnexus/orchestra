"""Shell command harness plugin for Orchestra 2.

Runs an external command as argv (never shell syntax) in its own process
group via ``start_new_session=True``. ``terminate`` kills the whole group;
``request_wrap_up`` is a no-op because commands cannot cooperate. The hard
timeout is enforced inside ``execute``: on expiry the process group is
killed and the outcome reports failure. ``soft_timeout`` and ``turn_limit``
have no meaning for commands and are ignored.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

from orchestra.harness import Budgets, CommandJob, Handle, HarnessError, Outcome
from orchestra.terminate import launch_start_time, terminate_group


class ShellHandle:
    """Execution state for one running shell command."""

    def __init__(self) -> None:
        self.job_id: str | None = None
        self.process: subprocess.Popen[str] | None = None
        self.terminated = False
        # Dispatcher-recorded cause for the termination itself (a requested
        # stop); None when the termination was a hard timeout or unsourced.
        self.stop_reason: str | None = None
        self.on_launch: Callable[[int, float | None], None] | None = None

    @property
    def pgid(self) -> int | None:
        """Process group id once the command has started, else None."""
        if self.process is None or self.process.pid is None:
            return None
        return self.process.pid  # start_new_session makes pgid equal to pid


class ShellHarness:
    """Harness plugin for external command jobs."""

    def execute(
        self,
        job: CommandJob,
        budgets: Budgets,
        handle: Handle | None = None,
    ) -> Outcome:
        """Run the command, capturing stdout/stderr, enforcing the hard timeout."""
        if not isinstance(handle, ShellHandle):
            # Preserve any launch-registration callback the dispatcher set on
            # the incoming handle even when it is not a ShellHandle.
            on_launch = getattr(handle, "on_launch", None)
            handle = ShellHandle()
            handle.on_launch = on_launch
        assert isinstance(handle, ShellHandle)
        shell_handle = handle

        if not job.argv:
            raise HarnessError(f"job {job.job_id!r} has an empty command")
        shell_handle.job_id = job.job_id
        started_at = time.time()
        try:
            process: subprocess.Popen[str] = subprocess.Popen(
                job.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise HarnessError(
                f"failed to launch command for job {job.job_id!r}: "
                f"{job.argv[0]!r}: {exc}"
            ) from exc
        shell_handle.process = process
        if shell_handle.on_launch is not None:
            shell_handle.on_launch(process.pid, launch_start_time(process.pid))

        terminated = False
        deadline = (
            time.monotonic() + budgets.hard_timeout
            if budgets.hard_timeout is not None
            else None
        )
        output = ""
        error = ""
        while True:
            remaining = None if deadline is None else max(deadline - time.monotonic(), 0)
            try:
                output, error = process.communicate(timeout=remaining)
                break
            except subprocess.TimeoutExpired:
                self.terminate(shell_handle)
                terminated = True
                output, error = process.communicate()
                break

        terminated = terminated or shell_handle.terminated
        finished_at = time.time()
        exit_status: int | None = (
            process.returncode if process.returncode is not None and not terminated else None
        )
        success = process.returncode == 0 and not terminated
        return Outcome(
            success=success,
            exit_status=exit_status,
            output=output,
            error=error,
            started_at=started_at,
            finished_at=finished_at,
            terminated=terminated,
            transcript=None,
            reason=shell_handle.stop_reason,
        )

    def new_handle(self) -> Handle:
        """Return a fresh handle the dispatcher can pass to execute."""
        return ShellHandle()

    def request_wrap_up(self, handle: Handle) -> None:
        """No-op: shell commands cannot cooperatively wrap up."""
        assert isinstance(handle, ShellHandle)

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        """Hard-terminate the job's whole process group via the shared helper.

        ``reason`` is a dispatcher-recorded cause (e.g. a requested stop);
        when supplied and the job has no other recorded cause, it is persisted
        as the outcome's recorded reason.
        """
        if not isinstance(handle, ShellHandle):
            raise HarnessError("terminate expects a ShellHandle from this harness")
        pgid = handle.pgid
        if pgid is None:
            raise HarnessError("cannot terminate a command that has not started")
        already_terminated = handle.terminated
        handle.terminated = True
        # Never relabel a job that already carries an earlier termination
        # (e.g. a hard timeout): the stop mark only describes a termination
        # the dispatcher is causing now.
        if (
            reason is not None
            and handle.stop_reason is None
            and not already_terminated
        ):
            handle.stop_reason = reason
        # Bounded SIGTERM then SIGKILL; the group is this harness's own child,
        # so identity is inherent and no start token is needed.
        terminate_group(pgid)
