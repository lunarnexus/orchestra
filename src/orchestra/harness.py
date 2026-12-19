"""Shared harness plugin contract for Orchestra 2.

One plugin per supported runtime implements this contract: run the assigned
work to completion and hard-terminate it on demand. The dispatcher owns the
hard-timeout clock and cancellation, terminating a running job by handle;
each plugin owns its cooperative budgets — the soft timeout and turn limit —
steering the running work to wrap up from inside ``execute``. This module
never reads configuration or the job queue; budgets arrive as arguments.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


class HarnessError(ValueError):
    """Raised when a harness plugin cannot launch or execute assigned work."""


@dataclass(frozen=True)
class Budgets:
    """Execution budgets taken verbatim from the job record values."""

    soft_timeout: int | None = None
    hard_timeout: int | None = None
    turn_limit: int | None = None


@dataclass(frozen=True)
class CommandJob:
    """A job executed as an external command; assignment text is argv data."""

    job_id: str
    argv: tuple[str, ...]


@dataclass(frozen=True)
class AgentPlan:
    """Per-job execution plan resolved by the caller from configuration."""

    command: tuple[str, ...]
    model: str
    env: Mapping[str, str] = field(default_factory=dict)
    skill_paths: tuple[str, ...] = ()
    missing_skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class Outcome:
    """Result of one execution.

    ``success`` is False for nonzero exit status, termination, or hard
    timeout. ``exit_status`` is None when the process did not exit on its
    own (terminated or killed). ``output`` and ``error`` carry captured
    stdout and stderr. ``transcript`` locates the harness's native
    transcript; None when the harness has none (shell commands).
    ``started_at``/``finished_at`` are wall-clock Unix timestamps.
    ``reason`` is the harness-owned diagnostic for a failed run (a budget
    wrap-up or a rejected prompt); the dispatcher records it before the
    queue releases dependents, so guidance and follow-ups read the real
    reason without waiting for the run to end.
    """

    success: bool
    exit_status: int | None
    output: str
    error: str
    started_at: float
    finished_at: float
    terminated: bool = False
    transcript: str | None = None
    reason: str | None = None
    # Machine-readable cause when it selects specialized return guidance.
    failure_category: str | None = None


@runtime_checkable
class Handle(Protocol):
    """Execution state the dispatcher can use between contract calls.

    ``on_launch`` is an optional callback the dispatcher sets so a harness
    reports the child's process-group id and creation identity immediately
    after launch, before the child's first prompt. It is invoked as
    ``on_launch(pgid, child_start)`` where ``child_start`` is None when the
    identity could not be read.

    ``on_session_identity`` is an optional callback the dispatcher attaches to
    a handle (via attribute, duck-typed) only when an origin observer has opted
    in to receiving the harness's native session identity for the running job.
    A harness that can learn a native session id and its confirmed on-disk
    session file reports them exactly once, after launch, by invoking
    ``on_session_identity(native_session_id, native_session_file)``. It is a
    native-identity report, NOT a readiness signal: ``native_session_file`` may
    be None (the harness could not confirm a path) or may point at a file the
    harness has not yet written to disk. A harness with no native session
    concept, or one whose callback is unset, simply never invokes it. The
    callback must never affect execution; the dispatcher suppresses its errors
    at the call site. It is intentionally not a required protocol member so
    harnesses without a native session (e.g. shell) need not declare it.
    """

    on_launch: Callable[[int, float | None], None] | None


@runtime_checkable
class Harness(Protocol):
    """Contract every harness plugin implements."""

    def execute(
        self, job: CommandJob, budgets: Budgets, handle: Handle | None = None
    ) -> Outcome:
        """Run the job to completion and return the outcome.

        ``handle`` lets the dispatcher hold execution state before the call
        returns, so it can terminate the job while it runs. Cooperative
        budgets (``budgets.soft_timeout`` and ``budgets.turn_limit``) are
        enforced by the harness inside ``execute``; the hard timeout is
        enforced by the dispatcher calling ``terminate`` on this handle.
        Passing None has the plugin create its own handle.
        """
        ...

    def new_handle(self) -> Handle:
        """Return a fresh handle the dispatcher can pass to execute."""
        ...

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        """Hard-terminate a running job, including its process group.

        ``reason`` is a dispatcher-recorded cause for the termination itself
        (e.g. a requested stop). When supplied, the harness persists it as the
        outcome's recorded reason unless the job already carries its own
        recorded cause; the dispatcher never infers the cause from generic
        termination wording after the fact.
        """
        ...
