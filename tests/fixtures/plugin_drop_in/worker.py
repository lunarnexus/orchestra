"""Test-only drop-in harness fixture for Orchestra 2.

A minimal ``Harness`` implementation the plugin drop-in tests use to prove
a third runtime can run without editing core. It launches no host, calls no
model, and runs no external command: ``execute`` answers every job
deterministically from the submitted prompt, behind a distinctive marker and
a valid ``Task status`` line, so a connected test can prove this fixture --
not a real runtime -- produced the answer. All budgets are ignored; the run
is instantaneous. This is a test fixture, not a shipped runtime.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from orchestra.harness import Budgets, CommandJob, Handle, HarnessError, Outcome

#: Prefix of the fixture's answer line; a connected test greps for it.
MARKER = "PLUGIN-DROP-IN-FIXTURE ANSWER:"


class DropInHandle:
    """Handle for :class:`DropInHarness`; nothing is ever launched.

    The fixture executes synchronously, so there is no process to track and
    ``on_launch`` is never invoked. The dispatcher may still assign its
    callbacks and hand the handle to :meth:`DropInHarness.terminate`.
    """

    def __init__(self) -> None:
        self.on_launch: Callable[[int, float | None], None] | None = None
        self.terminated = False
        self.stop_reason: str | None = None


class DropInHarness:
    """Test-only ``Harness`` that answers each job from its prompt."""

    def execute(
        self, job: CommandJob, budgets: Budgets, handle: Handle | None = None
    ) -> Outcome:
        """Answer from the submitted prompt without running anything.

        The agent payload arrives as a single argv token holding the prompt.
        It is flattened onto one line so an echoed prompt can never parse as
        extra ``Task status`` lines alongside the fixture's own.
        """
        if not job.argv:
            raise HarnessError(f"job {job.job_id!r} has an empty prompt payload")
        prompt = job.argv[0].replace("\r", " ").replace("\n", " ")
        started_at = time.time()
        return Outcome(
            success=True,
            exit_status=0,
            output=f"{MARKER} {prompt}\nTask status: succeeded\n",
            error="",
            started_at=started_at,
            finished_at=time.time(),
            transcript=None,
        )

    def new_handle(self) -> Handle:
        """Return a fresh handle the dispatcher can pass to execute."""
        return DropInHandle()

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        """Record the termination; there is no process to kill.

        ``reason`` is the dispatcher-recorded cause for the termination,
        persisted on the handle like a real harness's recorded reason.
        """
        if not isinstance(handle, DropInHandle):
            raise HarnessError("terminate expects a DropInHandle from this harness")
        handle.terminated = True
        if reason is not None and handle.stop_reason is None:
            handle.stop_reason = reason