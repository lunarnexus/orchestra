"""Core session runtime for one attached native (Pi) session.

One ``SessionRuntime`` is bound to one runtime session. It speaks newline-framed
JSON over a stdio pair using the fixed message kinds of the transport contract
and is the core runtime for the attached session — not a user-facing CLI,
global daemon, socket service, or replacement job queue.

Responsibilities held here (all decisions about Orchestra state live in core,
not the adapter):

* Run exactly one evaluation path. Every relevant event — a host event, a
  native result, or the periodic backstop — wakes the same ``_evaluate`` pass:
  reconcile confirmed-dead dispatchers within the existing safe scope, read the
  authoritative queue ``snapshot``, render status, assemble at most one prepared
  session report from ``Results`` when the snapshot is ready, and request native
  delivery when the native session is available.
* Coalesce bursts: at most one evaluation runs with one queued follow-up.
* Run a single active-work timer while work is outstanding and stop it when no
  work is outstanding or the connection closes. It invokes the same ``_evaluate``;
  it never wakes the model and never retries a report on its own.
* Track native availability and compaction. A report is prepared in core and
  delivered only while the native session is available; compaction defers it.
* Acknowledge a report through the queue only after a real native ``accepted``
  result — native acceptance means the host queued the report, not that the
  model consumed it.
* Retain why a prepared report is not being delivered — the real assembly or
  native-rejection cause and the runs it covers — and report it through the
  existing status instead of discarding it.

Security invariants:

* The owning parent session is bound once from native adapter arguments when the
  runtime is created and is never accepted from request/model/prompt arguments.
  A request carrying its own ``parent_session`` cannot rebind it or read another
  session's state.
* Snapshot/status reads never claim, complete, reconcile, or acknowledge a job;
  reconciliation and acknowledgement only run on a real dead-dispatcher loss or a
  real native receipt.

Closing the connection stops only this observation loop and its timer. It never
touches independently-launched execution, which keeps its own process group and
outlives this connection.

An explicit ``shutdown`` request is the ONE path that does stop this session's
execution: it cancels the session's owned work and verifies the exit of its
owned dispatchers and execution groups before replying. It is a requested
cancellation, never a side effect of the connection ending.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from orchestra import reconcile, results
from orchestra.artifacts import ArtifactsError, Response, recall
from orchestra.config import OrchestraConfig
from orchestra.guidance import BUDGET_EXHAUSTED, CANCELLED_BY_REQUEST
from orchestra.queue import JobQueue, QueueError
from orchestra.shutdown import OwnedWorker
from orchestra.status import render_running_meter, render_status, running_role_counts
from orchestra.status import status as status_query
from orchestra.submit import SubmitError

# Fixed transport message kinds (the contract; not extensible here).
KIND_REQUEST = "request"
KIND_HOST_EVENT = "host_event"
KIND_NATIVE_RESULT = "native_result"
KIND_REPLY = "reply"
KIND_STATUS = "status"
KIND_NATIVE_REQUEST = "native_request"

# The single active-work backstop interval (seconds). Only while work is
# outstanding; catches events that never arrived by calling the same evaluator.
ACTIVE_WORK_INTERVAL = 10.0

# Operations the core session runtime answers directly from the authoritative
# queue snapshot. Read operations never mutate state; control operations reuse
# the existing core operations (plugin_interface helpers / queue API) without copying an
# action catalog. Execution (dispatch) launches independent workers.
READ_OPERATIONS = frozenset({"snapshot", "status"})
CONTROL_OPERATIONS = frozenset(
    {"dispatch", "history", "stop", "roles", "help", "doctor", "initial-mode", "mode", "orchestrator-instructions", "liveview", "shutdown"}
)
# Operations whose work performs a bounded wait that must never run under the
# evaluation lock (see ``handle``).
DEFERRED_OPERATIONS = frozenset({"liveview", "shutdown"})

# Native context capture: the operation name the runtime asks the host to
# perform, and how long an admission thread waits for the blocking native
# result before failing the submission loudly (never a fake capture).
NATIVE_CONTEXT_OPERATION = "get_parent_context"
NATIVE_CONTEXT_TIMEOUT = 120.0

# How long ``close`` waits for the connection's OWN admission threads to stop
# touching the queue before giving up (bounded teardown; never waits on the
# independent execution those threads launched, which is never joined).
ADMISSION_JOIN_TIMEOUT = 10.0

# Why a native capture stopped short: stated once so the refused admission, the
# release of a parked one, and a launch fence all name the same real cause.
SHUTDOWN_CAUSE = "the session is shutting down"


def _default_liveview_factory(config: OrchestraConfig) -> Any:
    """Build the core :class:`LiveView` for a native host + cmux attachment.

    The integration boundary: it constructs the core coordinator with one renderer
    per discovered runtime and the cmux presentation adapter and the cmux-derived
    caller context. The core coordinator itself imports neither a runtime nor
    cmux; only here, at the harness integration seam, are those native adapters
    wired in, so the same core policy can drive any harness. Returns ``None`` when
    there is no cmux caller context (e.g. a plain terminal), so LiveView is
    silently unavailable rather than guessing a target pane. Imports are deferred
    so an attachment without live-view configuration never pays for the native
    modules.
    """
    from orchestra.cmux import CmuxPresentationAdapter, caller_from_env
    from orchestra.liveview import LiveView, LiveViewSettings
    from orchestra.plugins import discover

    # Every discovered runtime MAY supply its own renderer through its bundle's
    # optional ``make_renderer`` export, so core names no runtime here: the
    # mapping is the registry, keyed by the runtime name each bundle was
    # discovered as. A bundle without the export is simply absent, and the
    # coordinator reports that runtime as having no live-view renderer when
    # one is requested.
    renderers = {
        runtime: entry.make_renderer()
        for runtime, entry in discover().items()
        if hasattr(entry, "make_renderer")
    }

    caller = caller_from_env()
    if caller is None:
        return None
    runtime = config.runtime
    settings = LiveViewSettings(
        enabled=runtime.liveview_enabled,
        follow_focus=runtime.liveview_follow_focus,
        autoclose=runtime.liveview_autoclose,
        autoclose_error=runtime.liveview_autoclose_error,
    )
    return LiveView(
        settings,
        renderers,
        CmuxPresentationAdapter(),
        caller,
    )


def _task_display_name(task_label: Any, goal: str) -> str:
    """The human tab-title name for a dispatch: the taskLabel whole, else a short goal.

    A caller-supplied ``taskLabel`` is preserved verbatim (it is the human's own
    chosen short label); only the goal fallback is shortened to a bounded first
    line. An empty/whitespace label is treated as not supplied, so the goal
    fallback drives the title. Returns "" only when there is neither a usable
    label nor goal text -- then the title degrades to the role alone.
    """
    from orchestra.liveview import shorten_display

    if isinstance(task_label, str) and task_label.strip():
        return task_label.strip()
    return shorten_display(goal)


class ConnectionClosed(RuntimeError):
    """Raised when an operation is attempted on a runtime whose stream ended."""


class ProtocolError(ValueError):
    """A frame violated the fixed wire contract (bad shape or unknown kind)."""


def encode_line(message: Mapping[str, Any]) -> str:
    """Serialize one message to a single newline-free JSON frame."""
    text = json.dumps(message, separators=(",", ":"))
    if "\n" in text or "\r" in text:
        # json never emits raw newlines, but guard the framing contract anyway.
        raise ValueError("frame must not contain newline characters")
    return text


def decode_line(line: str) -> dict[str, Any]:
    """Parse one JSON frame into an object; reject non-object frames."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError as exc:  # pragma: no cover - passthrough detail
        raise ProtocolError(f"frame is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        # Transport frame shape is external input; a non-object frame is a
        # malformed value on the wire, not a caller type error.
        raise ProtocolError("frame must be a JSON object")
    return obj


# Returned by a frame source's ``poll`` when no input arrived before its
# timeout (the timer is due). ``None`` from poll means the stream reached EOF.
class _Timeout:
    """Sentinel: ``poll`` timed out with no input; the loop should run the tick."""


TIMEOUT = _Timeout()


class StdinSource:
    """Production frame source: byte-buffered, burst-safe line reader.

    Two JSON frames can arrive in a single OS write. A selector watching the
    fd only fires once for that write, so a naive ``selector + readline``
    reads the first line and then blocks until the *next* write — silently
    losing the already-buffered second frame until unrelated traffic arrives.
    To never drop a buffered frame or add a per-message sleep, this source
    reads raw bytes with ``os.read`` into its own buffer and hands back one
    complete newline-framed line per ``poll`` call; buffered frames are
    returned immediately without touching the selector again.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._buf = b""
        self._eof = False
        self._fd: int | None = None
        self._readline = getattr(stream, "readline", None)
        fileno = getattr(stream, "fileno", None)
        if fileno is not None:
            try:
                self._fd = fileno()
            except (OSError, ValueError):
                self._fd = None

    def _take_line(self) -> str | None:
        """Pop one complete buffered line (without its newline), or None."""
        index = self._buf.find(b"\n")
        if index < 0:
            return None
        raw, self._buf = self._buf[:index], self._buf[index + 1 :]
        return raw.decode("utf-8", errors="replace")

    def poll(self, timeout: float | None) -> str | None | _Timeout:
        """Return the next raw line, ``TIMEOUT`` on no-input, or None at EOF.

        ``timeout=None`` blocks until a complete frame or EOF. A finite timeout
        lets the loop wake for the periodic backstop without a thread. A frame
        already in the buffer is returned immediately (no selector wait).
        """
        if self._fd is None:
            # Non-seekable test double (e.g. StringIO): readline is already
            # frame-complete, so no raw buffering is needed.
            line = self._readline() if self._readline is not None else ""
            return line if line else None
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            line = self._take_line()
            if line is not None:
                return line
            if self._eof:
                return None
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return TIMEOUT
            # Poll the fd for readability with the remaining budget.
            try:
                ready = _readable(self._fd, remaining)
            except OSError:
                self._eof = True
                continue
            if not ready:
                return None if deadline is None else TIMEOUT
            try:
                chunk = os.read(self._fd, 65536)
            except OSError:
                self._eof = True
                continue
            if not chunk:
                self._eof = True
                continue
            self._buf += chunk

    def close(self) -> None:
        return None


def _readable(fd: int, timeout: float | None) -> bool:
    """True when ``fd`` is readable within ``timeout`` (None blocks)."""
    readable, _, _ = select.select([fd], [], [], timeout)
    return bool(readable)


def _rejection_reason(message: Mapping[str, Any]) -> str:
    """The real cause a host reported with a rejected delivery.

    Read from the ``error`` field of the ``native_result`` frame, the reason the
    frozen wire contract carries. A rejection that states no reason is reported
    as having none rather than being given an invented cause.
    """
    error = message.get("error")
    if isinstance(error, str) and error.strip():
        return f"native host rejected the report: {error.strip()}"
    return "native host rejected the report (no reason reported)"


@dataclass(frozen=True)
class ReportDeliveryFailure:
    """Why one prepared report is not being delivered, and which runs it covers.

    In-memory session state for the existing status view: it records the real
    assembly or native-rejection cause rather than a bare failed flag, so the
    block stays diagnosable. Nothing here is persisted to the queue.
    """

    reason: str
    run_ids: tuple[str, ...]


class SessionRuntime:
    """One core session runtime bound to a single native runtime session.

    ``parent_session`` must come from native adapter arguments (the identity the
    host adapter captured at native ``session_start``), never from model output
    or request arguments.
    """

    def __init__(
        self,
        *,
        queue: JobQueue,
        parent_session: str,
        state_dir: Path | str,
        prompts: Mapping[str, str],
        send: Callable[[dict[str, Any]], None],
        mode: str = "on",
        monotonic: Callable[[], float] = time.monotonic,
        interval: float = ACTIVE_WORK_INTERVAL,
        config: OrchestraConfig | None = None,
        liveview_factory: Callable[[OrchestraConfig], Any] | None = None,
    ) -> None:
        if not parent_session:
            raise ValueError("parent_session must be bound from native adapter args")
        self._queue = queue
        self._parent_session = parent_session
        self._state_dir = Path(state_dir)
        self._prompts = prompts
        self._send_fn = send
        self._mode = mode
        # Set by an explicit shutdown: from then on this connection refuses new
        # dispatch admission, so nothing is accepted while its work is cancelled.
        self._shutting_down = False
        self._monotonic = monotonic
        self._interval = interval
        self._config = config
        self._closed = False

        # Serializes every outbound frame: the serve loop and any dispatch
        # admission thread share one connection stdout, so no two frames interleave.
        self._send_lock = threading.Lock()

        # Serializes evaluation state transitions: the serve loop, any dispatch
        # admission thread, and any worker-observer thread wake the same
        # evaluator. The lock guards the coherent snapshot -> prepared/report ->
        # delivery decision region as well as _evaluating/_followup, so at most
        # one thread runs _evaluate() and a concurrent native receipt cannot mutate
        # report state half-way through the snapshot decision (no duplicate
        # re-prepare of an acknowledged run).
        self._eval_lock = threading.RLock()

        # In-flight native parent-context captures (admission threads waiting
        # off the event loop for a blocking native result), keyed by request id.
        self._pending_context: dict[Any, dict[str, Any]] = {}
        self._ctx_seq = 0
        # References to launched execution workers so they are never GC'd while
        # running; workers outlive this connection (each in its own process group).
        # Each entry carries the launch-time process identity shutdown verifies.
        self._workers: list[OwnedWorker] = []
        # The connection's OWN admission threads (Submit + launch + ack + one
        # evaluation). ``close`` joins these so none touches the queue after
        # close returns. Tracked separately from observer threads because an
        # observer's lifetime is tied to independent execution, which ``close``
        # must never wait on or kill.
        self._admission_threads: list[threading.Thread] = []
        # Worker-observer threads: they reap an independent execution process
        # (``proc.wait``) so joining them would wait on execution. ``close``
        # leaves them alone; their post-exit wake is guarded by ``_closed``.
        self._observer_threads: list[threading.Thread] = []

        # Availability of the native session for delivery, plus compaction state.
        self._native_available = True
        self._compacting = False

        # At most one prepared report awaiting native delivery.
        self._prepared: dict[str, Any] | None = None
        self._delivery_request_id: str | None = None
        # The retained cause of the current delivery block (None while delivery
        # is proceeding normally). Set by a report-assembly failure or a native
        # rejection; cleared only by a real native acceptance.
        self._delivery_failure: ReportDeliveryFailure | None = None

        # Evaluation coalescing and the single active-work timer.
        self._evaluating = False
        self._followup = False
        self._next_due: float | None = None
        self._native_seq = 0

        # Bind the queue-owned session state (idempotent terminal baseline).
        self._queue.open_session(self._parent_session)

        # LiveView coordination (read-only subagent viewing). The core-owned
        # coordinator is built lazily once per attachment from the native
        # adapters (renderer + cmux presentation + cmux-derived caller context);
        # a no-config runtime or a non-cmux terminal yields None. Availability
        # is probed once and cached inside the coordinator. ``_liveview_lock``
        # serializes the coordinator's blocking native tab operations so they
        # never run under the evaluation lock (dispatch/report handling stays
        # responsive). ``_liveview_native`` maps a known job id to the native
        # session id its viewer was opened under (automatic AND user-requested
        # alike), so authoritative terminal transitions observed in the snapshot
        # publish exactly that viewer's completion footer. Whether the same
        # transition also closes the viewer is decided per-viewer by the
        # coordinator's autoclose-eligibility ownership, not by this mapping.
        self._liveview_factory = liveview_factory if liveview_factory is not None else _default_liveview_factory
        self._liveview: Any = None
        self._liveview_built = False
        self._liveview_lock = threading.Lock()
        self._liveview_warned = False
        self._liveview_native: dict[str, str] = {}
        # The latest subagent launch CONFIRMED for this attachment: the job id of
        # the most recent trusted identity frame for a job this session owns.
        # It is the default target of an id-less on-demand request (a native user
        # control's omission), recorded independently of whether any viewer
        # opened and never cleared, so it stays eligible after that subagent
        # completes. In-memory and attachment-scoped: no queue row, no durable
        # state, and no other attachment's launches.
        self._liveview_launch: str | None = None

        # Transient per-run task display names, captured at dispatch from the
        # caller-supplied taskLabel (preserved whole) or a shortened assignment
        # goal. Keyed by run id so a run's builder and automatic verifier share
        # one human task name while their tab roles differ. In-memory only: no
        # durable queue/schema field, and it is reused (not recomputed) by every
        # automatic open and on-demand view of the same run in this attachment.
        self._run_titles: dict[str, str] = {}

    # -- identity ----------------------------------------------------------

    @property
    def parent_session(self) -> str:
        return self._parent_session

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def native_available(self) -> bool:
        return self._native_available and not self._compacting

    @property
    def prepared_report(self) -> dict[str, Any] | None:
        """The single report prepared but not yet natively acknowledged (if any)."""
        return self._prepared

    # -- outbound framing --------------------------------------------------

    def _emit(self, message: dict[str, Any]) -> None:
        """Send one frame, serialized against every other outbound frame.

        The serve loop and dispatch admission threads share one connection
        stdout; the lock keeps each JSON line whole and never interleaves two
        frames (no global stdout redirection that would race wire sends).
        """
        with self._send_lock:
            self._send_fn(message)

    def _reply(self, req_id: Any, result: Any) -> dict[str, Any]:
        return {"kind": KIND_REPLY, "id": req_id, "result": result}

    def _error(self, req_id: Any, message: str) -> dict[str, Any]:
        return {"kind": KIND_REPLY, "id": req_id, "error": message}

    # -- message handling --------------------------------------------------

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Handle one inbound message; return an inline reply frame or None.

        Requests reply inline (result or error). Host events and native results
        drive evaluation/delivery as side effects and return None (their effect
        is emitted through ``send``), never a false success.
        """
        with self._eval_lock:
            if self._closed:
                raise ConnectionClosed("session runtime is closed")
            if not isinstance(message, dict):
                raise ProtocolError("frame must be a JSON object")
            kind = message.get("kind")
            if kind == KIND_REQUEST:
                # Two operations perform a bounded wait that must never run under
                # the evaluation lock: a live-view open (a native renderer probe
                # plus a cmux open) and an explicit shutdown (it joins this
                # connection's admission threads, which wake the same evaluator).
                # Both are validated here and their work runs after the lock is
                # released below — keeping dispatch, report delivery, and status
                # responsive to a slow viewer or a teardown in progress.
                deferred = self._deferred_request(message)
                if deferred is None:
                    return self._handle_request(message)
            elif kind == KIND_HOST_EVENT:
                self._handle_host_event(message)
                return None
            elif kind == KIND_NATIVE_RESULT:
                self._handle_native_result(message)
                return None
            else:
                raise ProtocolError(f"unknown message kind {kind!r}")
        # Out of the evaluation lock: run only the deferred operation's bounded
        # native work. It keeps the same reply/error framing the in-lock control
        # path would have produced.
        req_id, operation, arguments = deferred
        return self._finish_deferred(req_id, operation, arguments)

    def _deferred_request(
        self, message: Mapping[str, Any]
    ) -> tuple[Any, str, Mapping[str, Any]] | None:
        """Identify a validated deferred request for off-lock handling.

        Returns ``(req_id, operation, arguments)`` for a deferred operation, or
        ``None`` for any other operation so the normal in-lock path handles it
        unchanged. A malformed frame raises the SAME ``ProtocolError`` the
        ordinary request path would, so deferring never relaxes framing.
        """
        operation = message.get("operation")
        if not isinstance(operation, str) or operation not in DEFERRED_OPERATIONS:
            return None
        req_id = message.get("id")
        if not isinstance(req_id, (str, int)):
            raise ProtocolError("request id must be a string or integer")
        arguments = message.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ProtocolError("request arguments must be an object")
        return req_id, str(operation), arguments

    def _finish_deferred(
        self, req_id: Any, operation: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Run one deferred operation OUTSIDE the evaluation lock.

        The reply/error framing matches ``_handle_control``: a genuine core error
        is relayed as an error reply (never a fake success), while the runtime-
        closed signal propagates as ``ConnectionClosed`` exactly as the in-lock
        ``handle`` entry point would have raised it.
        """
        try:
            if operation == "shutdown":
                return self._reply(req_id, self._op_shutdown())
            return self._reply(req_id, self._op_liveview(arguments))
        except ConnectionClosed:
            raise
        except Exception as exc:  # noqa: BLE001 - relay the real core error, never fake success
            return self._error(req_id, str(exc))

    def _handle_request(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        req_id = message.get("id")
        if not isinstance(req_id, (str, int)):
            raise ProtocolError("request id must be a string or integer")
        operation = message.get("operation")
        if not isinstance(operation, str) or not operation:
            raise ProtocolError("request operation must be a non-empty string")
        arguments = message.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ProtocolError("request arguments must be an object")
        # Identity is taken ONLY from the bound session, never from arguments.
        if operation in READ_OPERATIONS:
            return self._reply(req_id, self._read_operation(operation, arguments))
        if operation in CONTROL_OPERATIONS:
            return self._handle_control(req_id, operation, arguments)
        # Unknown operations are never accepted as success.
        return self._error(
            req_id, f"operation {operation!r} is not handled by the session runtime"
        )

    def _read_operation(self, operation: str, arguments: Mapping[str, Any]) -> Any:
        # Status/snapshot render from the authoritative queue snapshot; every
        # other read reuses the existing core query. No parallel logic lives here.
        if operation == "snapshot":
            snap = self._queue.snapshot(self._parent_session)
            return {
                "parent_session": snap.parent_session,
                "counts": snap.counts,
                "active": snap.active,
                "ready": snap.ready,
                "ready_run_ids": list(snap.ready_run_ids),
                "open_admissions": list(snap.open_admissions),
                "reported_run_ids": list(snap.reported_run_ids),
                "jobs": [
                    {
                        "job_id": job.job_id,
                        "run_id": job.run_id,
                        "role": job.role,
                        "status": str(job.status),
                    }
                    for job in snap.jobs
                ],
            }
        if operation == "status":
            data = status_query(self._queue, self._parent_session)
            text = render_status(data, self._mode)
            failure = self._delivery_failure_lines()
            if failure:
                text += "\n" + "\n".join(failure) + "\n"
            return {"text": text}
        # Unreachable: _handle_request routes only READ_OPERATIONS here.
        raise ProtocolError(f"operation {operation!r} is not handled")  # pragma: no cover

    # -- control operations ------------------------------------------------

    def _require_config(self) -> OrchestraConfig:
        if self._config is None:
            raise RuntimeError("this session runtime has no configuration for the operation")
        return self._config

    def _handle_control(
        self, req_id: Any, operation: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Route a control operation; the reply may be inline or out-of-band.

        ``dispatch`` admits the request and returns ``None`` (its reply is sent
        once Submit durably accepts or definitively fails). Every other control
        operation reuses an existing core operation synchronously. A core error
        is relayed verbatim as an error reply — never replaced by a success.
        """
        if operation == "dispatch":
            return self._handle_dispatch(req_id, arguments)
        try:
            if operation == "history":
                return self._reply(req_id, self._op_history(arguments))
            if operation == "stop":
                return self._reply(req_id, self._op_stop(arguments))
            if operation == "roles":
                return self._reply(req_id, self._op_roles())
            if operation == "help":
                from orchestra import plugin_interface

                return self._reply(req_id, {"text": plugin_interface.HELP_TEXT})
            if operation == "doctor":
                return self._reply(req_id, self._op_doctor())
            if operation == "initial-mode":
                from orchestra import plugin_interface

                config = self._require_config()
                mode = config.runtime.default_mode
                # Reuse the existing initialization reply to also carry the
                # core-owned, capability-filtered management-tool metadata, so
                # the host advertises the live-view action only when the shared
                # availability check succeeds. One probe: this evaluates the
                # coordinator's cached availability once (the same result the
                # automatic and manual open paths later reuse), never a second
                # or per-request probe.
                tools = plugin_interface.project_tool_metadata(
                    config, liveview_available=self._liveview_available()
                )
                return self._reply(
                    req_id,
                    {
                        "mode": mode,
                        "text": mode,
                        "tools": {"actions": tools["actions"], "status": tools["status"]},
                    },
                )
            if operation == "mode":
                return self._reply(req_id, self._op_mode(arguments))
            if operation == "orchestrator-instructions":
                return self._reply(req_id, self._op_orchestrator_instructions())
        except Exception as exc:  # noqa: BLE001 - relay the real core error, never fake success
            return self._error(req_id, str(exc))
        return self._error(  # pragma: no cover - CONTROL_OPERATIONS is exhaustive
            req_id, f"operation {operation!r} is not handled by the session runtime"
        )

    def _op_history(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        from orchestra import plugin_interface

        limit = arguments.get("limit")
        if limit is not None and not isinstance(limit, int):
            raise ValueError("history limit must be an integer")
        entries, unresolved = plugin_interface.history_runs(
            self._queue, self._state_dir, self._parent_session, limit
        )
        lines = ["Recent runs:"] if entries else ["No completed runs yet."]
        for entry in entries:
            lines.append(
                f"  run {entry['run_id']} — {entry['succeeded']} succeeded, "
                f"{entry['failed']} failed, {entry['skipped']} skipped"
            )
        return {"runs": entries, "unresolved": unresolved, "text": "\n".join(lines) + "\n"}

    def _op_stop(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        from orchestra import plugin_interface

        # Frozen wire: the stop request argument is ``runId`` (camelCase), matching
        # the public tool field. The structured result keys stay core-owned.
        run_id = arguments.get("runId")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("stop requires a runId")
        result = plugin_interface.control_stop(self._queue, self._state_dir, self._parent_session, run_id)
        # Cancellation changes durable state; wake the shared evaluator.
        self.request_evaluation()
        status = "stopped" if result["stopped"] else "stop requested"
        return {**result, "text": f"Run {run_id}: {status}.\n"}

    def _op_roles(self) -> dict[str, Any]:
        from orchestra import plugin_interface

        config = self._require_config()
        catalog = plugin_interface.roles_catalog(config)
        lines = [f"Default role: {config.catalog.default_role}", "Roles:"]
        for name, role in config.catalog.roles.items():
            lines.append(f"  {name} ({role.enabled}) model {role.model}")
        return {**catalog, "text": "\n".join(lines) + "\n"}

    def _op_doctor(self) -> dict[str, Any]:
        from orchestra import plugin_interface

        lines, problems = plugin_interface.doctor_report(self._require_config())
        text = "\n".join(lines + [f"problem: {p}" for p in problems]) + "\n"
        return {"text": text, "problems": problems, "ok": not problems}

    def _op_mode(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        mode = arguments.get("mode")
        if mode not in ("on", "off"):
            raise ValueError("mode must be 'on' or 'off'")
        if mode == "on":
            self._shutting_down = False
        self._mode = mode
        # A mode change must reach the live widget through the SAME evaluator so
        # the status frame's mode_text updates immediately (no separate render
        # path and no cached mode string).
        self.request_evaluation()
        return {"mode": mode, "text": f"Orchestra: {mode}\n"}

    def _op_shutdown(self) -> dict[str, Any]:
        """Explicitly shut this attachment down: cancel, terminate, then verify.

        The session is the bound identity only — no argument can name another
        session or another run. In-flight admissions are fenced and joined first
        so the work they launch is captured, then the shared shutdown operation
        cancels this session's owned jobs and verifies the exit of its owned
        dispatchers and execution groups. Owned viewers close through the
        coordinator, manual ones included (an explicit shutdown is not autoclose).

        Any cleanup error is returned to the host.
        """
        from orchestra.shutdown import shutdown_session

        with self._eval_lock:
            self._mode = "off"
            self._shutting_down = True
            # The reader cannot receive native results while joining admissions.
            self._release_native_waiters(SHUTDOWN_CAUSE)
        stuck = self._join_admission_threads()
        try:
            shutdown_session(
                self._queue, self._state_dir, self._parent_session,
                workers=tuple(self._workers),
            )
        finally:
            self._close_viewers()
        if stuck:
            raise RuntimeError("An in-flight dispatch did not stop")
        return {"mode": "off", "text": "Orchestra: off — session shut down.\n"}

    def _release_native_waiters(self, cause: str = "") -> None:
        """Release every admission thread parked on a native context capture.

        A released waiter finds no captured text and fails its submission loudly
        (never a fake capture). ``cause`` names why the capture will not arrive,
        so a shutdown cancellation is reported as the cancellation that caused
        it instead of a native rejection.
        """
        for holder in list(self._pending_context.values()):
            if cause:
                holder["cause"] = cause
            holder["event"].set()
        self._pending_context.clear()

    def _close_viewers(self) -> None:
        with self._liveview_lock:
            if self._liveview is not None:
                self._liveview.close_all()

    def _op_orchestrator_instructions(self) -> dict[str, Any]:
        """Resolve orchestrator skills into an instructions string.

        Returns empty instructions when mode is off or no orchestrator skills
        are configured. Raises loudly on a missing skill file.
        """
        from orchestra.skills import SKILLS_DIRNAME, resolve_instructions

        if self._mode == "off":
            return {"instructions": ""}
        config = self._require_config()
        names = config.catalog.orchestrator_skills
        if not names:
            return {"instructions": ""}
        skills_dir = Path(config.config_dir) / SKILLS_DIRNAME
        text = resolve_instructions(skills_dir, names)
        return {"instructions": text}

    # -- live view (read-only subagent session viewing) --------------------

    def _ensure_liveview(self) -> Any:
        """Build the LiveView coordinator once per attachment (under its lock).

        Returns ``None`` for a no-config runtime or a non-cmux caller, so live
        view is simply unavailable and never guesses a target. The factory only
        constructs adapters (no blocking control call); availability probing is
        the coordinator's own once-cached step.
        """
        if self._liveview_built:
            return self._liveview
        view: Any = None
        if self._config is not None:
            try:
                view = self._liveview_factory(self._config)
            except Exception:  # noqa: BLE001 - a failed build is unavailable, never fatal
                view = None
        self._liveview = view
        self._liveview_built = True
        return view

    def _liveview_available(self) -> bool:
        """Return whether live view is available for this attachment, without ever
        failing initialization.

        Builds the coordinator once and consults its single cached availability
        (the same result the automatic and manual open paths use later, so this
        never triggers a duplicate probe). A missing coordinator (no cmux caller
        context) or a failed/unavailable probe means False. Availability is a
        presentation concern and must never abort session initialization, so any
        unexpected error is treated as unavailable rather than raised.
        """
        with self._liveview_lock:
            if self._closed:
                return False
            view = self._ensure_liveview()
            if view is None:
                return False
            try:
                available, _detail = view.availability()
            except Exception:  # noqa: BLE001 - capability is advisory, never fatal to init
                return False
            return bool(available)

    def _liveview_warn_once(self, reason: str) -> None:
        """Surface the first live-view-unavailable reason once (no per-job noise).

        A viewer failure must never change a job outcome, so this is a visible
        diagnostic on the session's stderr (the host connection forwards it),
        emitted a single time per attachment rather than once per dispatch.
        """
        if self._liveview_warned:
            return
        self._liveview_warned = True
        print(f"orchestra live view unavailable: {reason}", file=sys.stderr, flush=True)

    def _liveview_open_failed(self, job_id: str, native_id: str, reason: str) -> None:
        """Surface a failed automatic viewer open with its actual reason.

        A viewer failure must never change a job outcome, so this is a visible
        diagnostic on the session's stderr rather than a fallback. Unlike the
        once-per-attachment availability note, every real failed open is reported
        so an operational cmux failure is never hidden behind an earlier
        unavailable diagnostic. The reason is the coordinator's own
        :class:`~orchestra.liveview.OpenResult` reason, reported verbatim (no
        message parsing), so the host operator sees the true failure. The failed
        frame is simply not enrolled, so no fabricated viewer handle is tracked.
        """
        print(
            f"orchestra live view failed to open for job {job_id} "
            f"(native session {native_id}): {reason}",
            file=sys.stderr,
            flush=True,
        )

    def _handle_session_identity(
        self,
        job_id: Any,
        run_id: Any,
        native_id: Any,
        native_file: Any,
    ) -> None:
        """Auto-open a viewer for a strictly-owned, active job from a trusted frame.

        Runs on the worker-observer thread OUTSIDE the evaluation lock, so the
        cmux open never delays dispatch/report handling. The frame's native id and
        path are native runtime facts (from the harness's own ``get_state``),
        never prompt text. A frame for an unknown, foreign, or already-terminal
        job opens nothing: ownership and liveness come from the authoritative
        queue, and an unavailable/auto-disabled view opens nothing. Every frame
        that does prove an owned launch also records its job as this attachment's
        latest confirmed launch -- the default target of an id-less on-demand
        request -- whether or not a viewer opens here. After a
        successful open the mapping lets a later authoritative terminal
        transition autoclose exactly this viewer; a job that went terminal in the
        race window is closed/retained immediately.
        """
        if self._closed or not isinstance(job_id, str) or not isinstance(native_id, str):
            return
        with self._liveview_lock:
            if self._closed:
                return
            try:
                job = self._queue.get_job(job_id)
            except Exception:  # noqa: BLE001 - unknown/foreign job cannot open a tab
                return
            if job.parent_session != self._parent_session or job.run_id != run_id:
                return  # foreign: not this session's owned job
            # Ownership comes from the authoritative queue and the native id comes
            # from the job's own runtime, so this attachment saw a subagent launch.
            # Recorded BEFORE the automatic-opening gates: auto-off, no caller
            # context, an unavailable view, or a failed open never loses it, and it
            # is never cleared here, so it outlives the job's own completion.
            self._liveview_launch = job_id
            view = self._ensure_liveview()
            if view is None or not view.automatic_open_enabled:
                return  # no cmux caller context, or auto opening disabled (on-demand still works)
            if job.is_terminal:
                return  # identity-after-terminal race: nothing live to follow
            available, detail = view.availability()
            if not available:
                self._liveview_warn_once(detail)
                return
            if not isinstance(native_file, str) or not native_file:
                return  # no confirmed path from the native runtime: no empty tab
            runtime = self._job_runtime(job)
            if runtime is None:
                # A job whose role resolves to no runtime has no renderer to open
                # through; ownership and liveness are already proven above.
                return
            result = view.open_for(
                native_id,
                runtime=runtime,
                confirmed_source=Path(native_file),
                role=job.role,
                task_name=self._run_titles.get(run_id, ""),
                autoclose_eligible=True,
            )
            if not result.opened:
                # A failed open is an operational live-view concern, never a job
                # failure: report the actual result reason (verbatim, no message
                # parsing) naming this job/session so it is never silently dropped,
                # and leave the job unenrolled (no fabricated viewer handle).
                self._liveview_open_failed(job_id, native_id, result.reason)
                return
            self._liveview_native[job_id] = native_id
            try:
                current = self._queue.get_job(job_id)
            except Exception:  # noqa: BLE001 - best-effort race recheck
                current = None
            if current is not None and current.is_terminal:
                # The job finished between the liveness check and the open. Publish
                # its footer now, but leave the viewer enrolled: closure is decided
                # by the same run-completion rule on the guaranteed following
                # evaluation, never by a per-job close here.
                with suppress(Exception):  # a footer never fails the open path
                    view.publish_terminal(native_id, self._liveview_outcome(job_id, str(current.status)))

    def _liveview_outcome(self, job_id: str, status: str) -> str:
        """Translate the authoritative status into a viewer display label.

        Persisted cancellation evidence is shown as ``cancelled``, and a job
        that succeeded in the queue yet reported a failure verdict is shown as
        ``reported_failure`` so its footer distinguishes a reported failure
        from a clean success. The authoritative queue status is never changed
        here -- only the viewer's terminal label -- and the verdict check is
        advisory (the shared results parser over the job's own final answer),
        so it never fails the display path.
        """
        if status == "succeeded":
            job = self._queue.get_job(job_id)
            with suppress(Exception):  # a verdict read never breaks display
                if results.reports_failure(self._state_dir, job.run_id, job):
                    return "reported_failure"
            return status
        if status == "failed":
            job = self._queue.get_job(job_id)
            try:
                records = recall(self._state_dir, job.run_id, job_id)
            except ArtifactsError:
                return status  # no cancellation evidence: preserve the authoritative failure
            for record in reversed(records):
                if isinstance(record, Response):
                    return "cancelled" if record.failure_category == CANCELLED_BY_REQUEST else status
        return status

    def _run_failed(self, snap: Any, run_id: str) -> bool:
        """True when a run holds a retention-worthy hard non-success OR a reported-verdict failure.

        A run's reported-failure verdict failure is read through the shared
        advisory parser (the job's own final answer only). Budget-exhausted
        failures are not retention reasons -- they are a scheduling failure to
        decompose, not an error to inspect -- and neither are the skips their
        failure cascades: a tracked run's prerequisites are always jobs of
        that same run, so a skipped job's governing non-budget failed
        prerequisite is weighed by the failed branch above. Every other hard
        non-success retains, as does failure evidence that cannot be read, so
        a succeeded builder whose verifier failed is retained too.
        """
        for job in snap.jobs:
            if job.run_id != run_id:
                continue
            if job.status == "succeeded":
                with suppress(Exception):  # a verdict read never fails settlement
                    if results.reports_failure(self._state_dir, run_id, job):
                        return True
            elif job.status == "failed":
                if not self._job_budget_exhausted(job):
                    return True
        return False

    def _job_budget_exhausted(self, job: Any) -> bool:
        """True when the job's recorded failure category is budget_exhausted.

        Reads the job's own recorded Response records -- the same artifacts
        the report path reads, never report headers or returned prose. Any
        evidence that cannot be read keeps the conservative False, so the
        job is treated as a retained failure.
        """
        with suppress(Exception):  # unreadable evidence: treat as a retained failure
            for record in reversed(recall(self._state_dir, job.run_id, job.job_id)):
                if isinstance(record, Response):
                    return record.failure_category == BUDGET_EXHAUSTED
        return False

    def _collect_terminal_actions(self, snap: Any) -> list[tuple[str, str, str, bool, bool]]:
        """Note owned, now-terminal viewers under the eval lock (no blocking work).

        Pure authoritative-state read over the snapshot. For every terminal job
        this coordinator opened a viewer for, it returns a
        ``(job_id, native_id, status, run_complete, run_failed)`` action so the
        caller publishes the footer immediately (outside the lock) and closes
        the tab only when the whole run is settled, under the run's outcome.

        ``run_complete`` is True when EVERY job sharing the viewer's ``run_id``
        has reached a terminal status (pending/skipped/non-viewed siblings count
        because they are the same run's jobs). This defers tab closure past the
        builder's own terminal event until the run's last job (e.g. its automatic
        verifier) finishes, so a retained sibling viewer is not closed out from
        under an operator mid-sequence. ``run_failed`` (see :meth:`_run_failed`)
        is computed only once a run is complete and only for a run that actually
        has a tracked viewer. The mapping entry is removed only once its run is
        complete (the close action is emitted); otherwise it stays enrolled so a
        later sibling's terminal wake re-examines and releases it.
        """
        if self._liveview is None or not self._liveview_native:
            return []
        # A run is complete only when none of its jobs remain non-terminal.
        # Computed from the same snapshot, no extra query or new state.
        run_complete: dict[str, bool] = {}
        for job in snap.jobs:
            if not job.is_terminal:
                run_complete[job.run_id] = False
            else:
                run_complete.setdefault(job.run_id, True)
        run_failed: dict[str, bool] = {}  # computed once per settled run
        actions: list[tuple[str, str, str, bool, bool]] = []
        for job in snap.jobs:
            native_id = self._liveview_native.get(job.job_id)
            if native_id is None or not job.is_terminal:
                continue
            complete = run_complete.get(job.run_id, False)
            failed = False
            if complete:
                if job.run_id not in run_failed:
                    run_failed[job.run_id] = self._run_failed(snap, job.run_id)
                failed = run_failed[job.run_id]
            actions.append((job.job_id, native_id, str(job.status), complete, failed))
            if complete:
                # Only stop tracking once we emit the close; a deferred viewer
                # must survive to be released by a later sibling-terminal wake.
                self._liveview_native.pop(job.job_id, None)
        return actions

    def _settle_terminal_viewers(
        self, actions: list[tuple[str, str, str, bool, bool]]
    ) -> None:
        """Publish footers now; close only run-settled viewers, under run outcome.

        Runs the blocking cmux close OUTSIDE the evaluation lock so a slow tab
        action never stalls dispatch or report handling. Each terminal viewer's
        own completion footer is published immediately (the per-job action taken
        the moment its job settled, keeping each job's own outcome); a tab is
        closed only when its whole run is terminal, and then governed by the
        run's failure boolean so a succeeded sibling in a failed run is retained
        too. A cmux failure is visible but never changes the job's persisted
        outcome, and no view action runs once the originating session has closed.
        """
        for job_id, native_id, status, run_complete, run_failed in actions:
            if self._closed:
                return
            with self._liveview_lock:
                if self._closed or self._liveview is None:
                    return
                outcome = self._liveview_outcome(job_id, status)
                try:
                    self._liveview.publish_terminal(native_id, outcome)
                except Exception as exc:  # noqa: BLE001 - a footer never changes job outcome
                    print(
                        f"orchestra live view footer warning (job {status}): {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                if run_complete:
                    try:
                        self._liveview.close_for(native_id, outcome, run_failed=run_failed)
                    except Exception as exc:  # noqa: BLE001 - a tab close never changes job outcome
                        print(
                            f"orchestra live view close warning (job {status}): {exc}",
                            file=sys.stderr,
                            flush=True,
                        )

    def _resolve_liveview_target(self, target: str) -> tuple[str, str, str]:
        """Resolve an on-demand target to the native session id to open.

        Both supported inputs resolve to one Orchestra job before anything
        opens:

        - A known Orchestra job id — the identifier printed in the dispatch
          acknowledgement (``#<seq> <run_id>:<sequence> (<role>)``) and in each
          report job line — resolves through the configured harness mapping to
          the subagent's actual native session id (the worker session launched
          for that job), NEVER the originating/parent session shown in the
          report header. The id itself comes from that runtime's bundle (see
          :meth:`_native_session_id`), never from a shape applied blindly to
          arbitrary input.
        - That job's native session id — matched against the SAME harness
          mapping over the known jobs (:meth:`_job_for_native_session`), so it
          resolves to its owning job and opens through the same path as the job
          id. The runtime is never guessed from the raw id's shape.

        A target that matches neither — a session Orchestra never dispatched or
        an unknown id — is rejected with an actionable error: no external
        session search and no pass-through of unrelated ids. A known job whose
        runtime is implemented by no discovered plugin (e.g. a shell job) raises
        an actionable error rather than inventing a session.

        Returns the native session id to open, the resolved job id, and the
        runtime that job's role selects (the renderer the coordinator picks).
        """
        try:
            job = self._queue.get_job(target)
        except QueueError:
            job = self._job_for_native_session(target)
        if job is None:
            raise ValueError(
                f"liveview target {target!r} matches no Orchestra job or job "
                "session; pass the job id from the acknowledgement/report or "
                "that job's native session id"
            )
        runtime = self._job_runtime(job)
        native_id = self._native_session_id(job)
        if native_id is None or runtime is None:
            raise ValueError(f"job {job.job_id} uses a harness with no live view")
        return native_id, job.job_id, runtime

    def _job_for_native_session(self, native_id: str) -> Any:
        """The known Orchestra job whose mapped native session id matches.

        Reuses the SAME harness mapping :meth:`_native_session_ids` computes
        for every job, so a job's native session id resolves to its owning job
        with no second id scheme and no runtime guessed from the id's shape.
        An id matching no known job yields ``None`` (rejected upstream): no
        external session search.
        """
        for job in self._queue.list_jobs():
            if self._native_session_id(job) == native_id:
                return job
        return None

    def _task_name_for_job(self, job: Any) -> str:
        """Resolve a known job's tab-title task name for an on-demand view.

        Prefers this attachment's transient run title (the caller-supplied
        taskLabel preserved whole, or the shortened assignment goal captured at
        dispatch). For a job whose run was not dispatched in this attachment,
        falls back to the assignment goal read from the job's own structured
        ``Task`` artifact record -- never a guess over free text. Submit writes
        that prompt as blank-line-separated sections in a stable order (role
        header, then the assignment goal), so the goal is read as the second
        section of the machine ``prompt`` field and shortened for display. A
        record with fewer than two sections (never produced by Submit) falls back
        to the field's own first line. A missing or unreadable artifact yields ""
        so the title degrades to the role alone rather than inventing a task or
        appending an id.
        """
        from orchestra.artifacts import Task, recall
        from orchestra.liveview import shorten_display

        captured = self._run_titles.get(job.run_id)
        if captured:
            return captured
        try:
            records = recall(self._state_dir, job.run_id, job.job_id)
        except ArtifactsError:
            return ""
        for record in reversed(records):
            if isinstance(record, Task):
                sections = record.prompt.split("\n\n")
                goal = sections[1] if len(sections) > 1 else (sections[0] if sections else "")
                return shorten_display(goal)
        return ""

    def _op_liveview(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """On-demand read-only view of one session (user-request-only).

        Available regardless of ``liveview_enabled`` (that setting gates only
        automatic opening) and subject to the normal Orchestra mode/tool controls
        already enforced before this operation is reached. The ``sessionId``
        accepts either an Orchestra job id from the dispatch acknowledgement or
        report (resolved to the subagent's native session, never the parent) or
        that job's native session id (resolved to its owning job through the
        same mapping); a target matching neither is rejected. The source path is
        resolved from the native runtime, never taken from the request; an
        on-demand source that is not readable fails fast rather than opening an
        empty viewer.

        An omitted id is a native user control's default request: only that
        control sets ``defaultTarget``, and core then targets this attachment's
        latest confirmed subagent launch -- tracked from the trusted identity
        frames, so it needs no automatic opening and stays eligible after that
        subagent completed. When this attachment has none, the request reports
        exactly what is missing -- no native subagent session confirmed for this
        attachment, never an assertion that nothing launched -- instead of
        guessing a target or opening an empty viewer. An id-less request without
        the marker -- the shape the agent-facing tool sends -- keeps requiring an
        explicit ``sessionId``, and an explicit id always resolves as above.

        A viewer opened for a known Orchestra job is enrolled in the core's
        authoritative completion observation so it shows the same terminal-status
        footer as an automatic viewer, but it is never autoclosed: a manual viewer
        is not autoclose-eligible regardless of the autoclose settings.
        """
        session_id = arguments.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            # The core-owned default applies only to a native control's omission
            # (a strict boolean marker; the model tool never sends one, so an
            # id-less tool call keeps its required-sessionId error). The recorded
            # job id then resolves through the same single job -> native mapping as
            # an explicit id, so ownership, dedupe, and the footer are unchanged.
            if arguments.get("defaultTarget") is not True:
                raise ValueError("liveview requires a sessionId")
            with self._liveview_lock:
                default_job = self._liveview_launch
            if default_job is None:
                # Only this attachment's own identity frames can confirm a
                # launch, so the reason names the missing confirmation rather
                # than claiming nothing ran (a launch whose native report failed
                # is indistinguishable from none here).
                raise ValueError(
                    "no Orchestra subagent session has been confirmed for this "
                    "attachment yet, so there is nothing to view; pass the job id "
                    "from the dispatch acknowledgement/report or that job's native "
                    "session id"
                )
            session_id = default_job
        # A job id resolves to its subagent's native session and a native id
        # resolves to its owning job, both through the harness mapping. Runs
        # before the view lock: it only reads authoritative queue/config state,
        # never native control.
        target, job_id, runtime = self._resolve_liveview_target(session_id.strip())
        role = ""
        task_name = ""
        if job_id is not None:
            try:
                job = self._queue.get_job(job_id)
            except QueueError:  # pragma: no cover - just resolved above
                job = None
            if job is not None:
                role = job.role
                task_name = self._task_name_for_job(job)
        with self._liveview_lock:
            # Re-check the closed state under the view lock: this operation now
            # runs outside the evaluation lock, so ``close`` may have landed
            # between validation and the native open. A closed runtime opens
            # nothing (it raises the same ConnectionClosed the locked entry
            # point would have raised).
            if self._closed:
                raise ConnectionClosed("session runtime is closed")
            view = self._ensure_liveview()
            if view is None:
                raise ValueError(
                    "live view is not available for this session (no cmux caller context)"
                )
            available, detail = view.availability()
            if not available:
                raise ValueError(f"live view is not available: {detail}")
            # If this job already has an automatic viewer open, reuse the native
            # id that surface was tracked under so the request dedupes against the
            # existing surface (no duplicate tab, no autoclose-ownership change)
            # rather than opening a second one under a predicted id.
            key = self._liveview_native.get(job_id) if job_id is not None else None
            target = key or target
            # A user-requested viewer is never autoclose-eligible (default flag);
            # it still records its job's authoritative terminal status as a footer.
            result = view.open_for(
                target,
                runtime=runtime,
                role=role,
                task_name=task_name,
                autoclose_eligible=False,
            )
            if (
                result.opened
                and result.reason == "opened"
                and job_id is not None
                and key is None
            ):
                # Enroll a freshly opened known-job viewer in the SAME completion
                # observation the automatic path uses, so a later authoritative
                # terminal transition publishes this viewer's footer identically.
                # Ownership stays manual, so that transition never closes it.
                self._liveview_native[job_id] = target
                try:
                    settled = self._queue.get_job(job_id)
                except QueueError:  # pragma: no cover - just resolved above
                    settled = None
                if settled is not None and settled.is_terminal:
                    # The job already reached a terminal outcome: publish the
                    # footer now, since an idle session may never wake again to
                    # observe it. A manual viewer never closes, so this only
                    # records the authoritative status for display.
                    with suppress(Exception):  # a footer never fails the request
                        view.publish_terminal(
                            target, self._liveview_outcome(job_id, str(settled.status))
                        )
                    self._liveview_native.pop(job_id, None)
        if not result.opened:
            raise ValueError(f"live view could not open: {result.reason}")
        state = "opened" if result.reason == "opened" else result.reason
        return {
            "session_id": target,
            "text": f"Live view {state} for session {target}.\n",
        }

    def _job_runtime(self, job: Any) -> str | None:
        """The agent runtime ``job``'s own role selects, or ``None`` if unresolved.

        The single role -> runtime resolution every live-view decision reads, so
        the renderer and the native session id come from one lookup and no runtime
        is inferred from the caller, a default role, or an id's shape. ``None``
        covers an unknown role, a role whose harness config no longer resolves, and
        a no-config runtime.
        """
        if self._config is None:
            return None
        role = self._config.catalog.roles.get(job.role)
        if role is None:
            return None
        harness = self._config.harnesses.get(role.harness_config)
        if harness is None:
            return None
        return harness.harness

    def _native_session_id(self, job: Any) -> str | None:
        """The native session id the runtime for ``job`` names, or ``None``.

        The single job -> native-id mapping, reused by both the native
        session-id projection and the on-demand live-view target resolution. The
        name itself is the runtime's: it comes from that runtime's discovered
        bundle's optional ``native_session_id`` export, so core holds no runtime's
        naming. A job whose role resolves to no discovered runtime (or a no-config
        runtime), or whose bundle exports no ``native_session_id``, yields
        ``None`` rather than a guessed id.
        """
        from orchestra.plugins import discover

        runtime = self._job_runtime(job)
        if runtime is None or runtime not in discover():
            return None
        entry = discover()[runtime]
        native_session_id: Callable[[str], str] | None = getattr(
            entry, "native_session_id", None
        )
        if native_session_id is None:
            return None
        return native_session_id(job.job_id)

    def _native_session_ids(self, snap: Any) -> list[str]:
        """Native session handles for the session's owned agent jobs.

        Uses :meth:`_native_session_id` (the shared job -> native-id mapping) for
        every job in the snapshot, deduplicating the result. These are transient
        transport handles for the native renderer: nothing is cached here and no
        queue row or cost data is copied. A runtime with no configuration has no
        harness mapping and emits an empty list (injected no-config tests).

        Completed jobs are included so the native footer keeps showing the
        session's finished usage, INCLUDING attachment-baseline runs. The
        baseline only suppresses REPORT replay; it must never erase accounting,
        so a completed job from a prior attach still yields its id. Foreign
        sessions and jobs whose runtime resolves to no discovered plugin are still
        excluded (they are not this session's subagent usage).
        """
        ids: list[str] = []
        seen: set[str] = set()
        for job in snap.jobs:
            session_id = self._native_session_id(job)
            if session_id is not None and session_id not in seen:
                seen.add(session_id)
                ids.append(session_id)
        return ids

    # -- dispatch (Submit + independent worker) ----------------------------

    def _handle_dispatch(
        self, req_id: Any, arguments: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Validate, admit before launching, then accept on a worker thread.

        Admission is opened on the event-loop thread before anything crosses
        into the queue, so readiness stays false while the submission is
        being accepted. Submit runs off the loop so a configured role's native
        parent-context capture can block for the host result without stalling
        the loop; execution is then launched as an independent worker.
        """
        goal = arguments.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return self._error(req_id, "dispatch requires a non-empty goal")
        role = arguments.get("role")
        if role is not None and not isinstance(role, str):
            return self._error(req_id, "dispatch role must be a string")
        # Public dispatch fields are exactly goal, role?, taskLabel?, additionalContext?.
        # ``taskLabel`` is the single canonical label field (no ``task_label`` alias);
        # a supplied value is kept literally (including empty/whitespace) and only an
        # absent value omits it. A wrong supplied type is the real core error, never a
        # truthiness-coerced label. Argument types are validated before any capability
        # check so an invalid field is reported by its actual cause.
        task_label = arguments.get("taskLabel")
        if task_label is not None and not isinstance(task_label, str):
            return self._error(req_id, "dispatch taskLabel must be a string")
        additional_context = arguments.get("additionalContext")
        if additional_context is not None and not isinstance(additional_context, str):
            return self._error(req_id, "dispatch additionalContext must be a string")
        if self._config is None:
            return self._error(req_id, "dispatch is not configured for this session runtime")
        # An explicit shutdown refuses admission from its first step, so no new
        # work is accepted while this session's owned work is being cancelled.
        if self._shutting_down:
            return self._error(
                req_id, "dispatch is refused: this session is shutting down"
            )
        if isinstance(additional_context, str) and additional_context.strip():
            goal = f"{goal}\n\nAdditional context:\n{additional_context}"
        request_id = str(req_id)
        try:
            self._queue.begin_submission(self._parent_session, request_id)
        except Exception as exc:  # noqa: BLE001 - admission failure is relayed as the real cause
            return self._error(req_id, f"dispatch admission failed: {exc}")
        self.request_evaluation()
        thread = threading.Thread(
            target=self._run_dispatch,
            args=(req_id, request_id, goal, role, task_label),
            daemon=True,
        )
        self._admission_threads.append(thread)
        thread.start()
        return None  # reply is delivered out-of-band on acceptance or failure

    def _run_dispatch(
        self,
        req_id: Any,
        request_id: str,
        goal: str,
        role: str | None,
        task_label: Any,
    ) -> None:
        from orchestra.submit import Assignment, submit

        config = self._require_config()
        try:
            submission = submit(
                self._state_dir,
                self._queue,
                config,
                self._parent_session,
                [Assignment(goal=goal, role=role)],
                context_provider=self._request_native_context,
            )
        except Exception as exc:  # noqa: BLE001 - definite submission failure relays the real cause
            # No job rows exist: release the admission and relay the cause.
            self._emit(self._error(req_id, str(exc)))
            self._queue.finish_submission(self._parent_session, request_id)
            self.request_evaluation()
            return
        # Launch execution while the admission is still open. A worker that
        # completes during launch cannot flip readiness true — and so cannot
        # have its report delivered — before the acceptance reply below is
        # emitted, because the open admission keeps the session non-ready.
        # Record this run's transient tab title first, so the worker's trusted
        # identity frame can auto-open a viewer titled with the human task rather
        # than any id; one entry covers the run's builder and automatic verifier.
        self._run_titles[submission.run_id] = _task_display_name(task_label, goal)
        if self._shutting_down:
            # Shutdown began while this admission was in flight (it was admitted
            # before the fence, or its join outlived the bound). Its queued work
            # is already terminal and no dispatcher of this connection will ever
            # claim it, so launching now would start work AFTER the sweep with no
            # one left to cancel it. Refuse the launch and fail the durable rows
            # with the cause, exactly as a launch failure does.
            refusal = RuntimeError(f"dispatch refused: {SHUTDOWN_CAUSE}")
            self._record_launch_failure(
                submission,
                f"failed: {refusal}",
                failure_category=CANCELLED_BY_REQUEST,
            )
            self._emit(self._error(req_id, str(refusal)))
            self._queue.finish_submission(self._parent_session, request_id)
            self.request_evaluation()
            return
        launch_error: Exception | None = None
        try:
            self._launch_worker(submission)
        except Exception as exc:  # noqa: BLE001 - launch failure is the real cause, surfaced
            launch_error = exc
            # Jobs are durable but no dispatcher will ever claim them: fail them
            # authoritatively and record a real Response with the launch cause.
            self._record_launch_failure(
                submission, f"failed: execution launch failed: {exc}"
            )
        # Emit the reply (ack or launch-failure error) while the admission is
        # still open, then close it and run exactly one evaluation on this same
        # path. Doing so after the reply guarantees the caller receives the ack
        # before any assembled report can be delivered.
        if launch_error is None:
            self._emit(self._reply(req_id, self._dispatch_ack(submission, task_label)))
        else:
            self._emit(self._error(req_id, f"execution launch failed: {launch_error}"))
        self._queue.finish_submission(self._parent_session, request_id)
        self.request_evaluation()

    def _record_launch_failure(
        self,
        submission: Any,
        reason: str,
        *,
        failure_category: str | None = None,
    ) -> None:
        """Fail unstarted jobs and record one real Response per failed row.

        A definite launch failure leaves durable job rows no dispatcher will
        ever claim. ``fail_unstarted`` marks them failed and skips dependents;
        writing a Response through the shared dispatcher record keeps the run
        assembleable and reportable with the real cause, so Results never
        errors on a failed job with no response and the failed accepted jobs and
        their skipped dependencies stay inspectable. ``reason`` is the evidence a
        reader sees and ``failure_category`` how the report classifies it; the
        default leaves classification to the report's own reading of the reason.
        """
        from orchestra.dispatcher import record_response

        try:
            failed = self._queue.fail_unstarted(submission.run_id, self._parent_session)
        except Exception:  # noqa: BLE001 - best-effort; the error reply relays the cause
            return
        for job in failed:
            if job.status == "failed":
                record_response(
                    self._state_dir,
                    submission.run_id,
                    job.job_id,
                    reason,
                    "",
                    failure_category=failure_category,
                )

    def _launch_worker(self, submission: Any) -> None:
        """Launch the independent dispatcher worker for an accepted run.

        The worker runs in its own process group with stdout/stderr detached, so
        it survives this connection's death and a broken connection reader can
        never stop or corrupt it. The prepared execution plan ({run_id,
        payloads}) is passed on stdin as JSON data — never shell text — and the
        worker drives the existing dispatcher path to a durable outcome.

        A dedicated one-way notification pipe (worker -> connection) carries a
        minimal wake trigger for each real execution lifecycle event so progress
        reaches the SAME evaluator without waiting for the periodic backstop or a
        host event. The pipe is one-way and the worker never reads it, so the
        connection closing cannot back-pressure or stop execution.
        """
        plan = {
            "run_id": submission.run_id,
            "payloads": {
                job_id: list(argv) for job_id, argv in submission.payloads.items()
            },
        }
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "orchestra",
                    "__run",
                    "--run-id",
                    submission.run_id,
                    "--notify-fd",
                    str(write_fd),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(write_fd,),
            )
        except Exception:
            # Launch failed: close both local ends so the fd does not leak, then
            # let the real cause surface to the caller's launch-failure path.
            with suppress(OSError):
                os.close(read_fd)
            with suppress(OSError):
                os.close(write_fd)
            raise
        # The connection holds ONLY the read end; close the local write copy so
        # the observer observes EOF the moment the worker itself exits/closes.
        with suppress(OSError):
            os.close(write_fd)
        assert proc.stdin is not None
        proc.stdin.write((encode_line(plan) + "\n").encode("utf-8"))
        proc.stdin.close()
        from orchestra.terminate import launch_start_time

        # Record the dispatcher's process identity HERE, at launch. Shutdown
        # verifies this recorded value before it signals anything; reading the
        # creation time at shutdown instead would compare a process against
        # itself and prove nothing about PID reuse.
        self._workers.append(OwnedWorker(proc, launch_start_time(proc.pid), submission.run_id))
        # Core-owned observer: wake the shared evaluator on each real progress
        # event, then reap the worker's exit and wake once more for the terminal
        # outcome — the same single evaluator every other event uses.
        observer = threading.Thread(
            target=self._observe_worker,
            args=(proc, read_fd),
            daemon=True,
        )
        self._observer_threads.append(observer)
        observer.start()

    def _observe_worker(
        self, proc: subprocess.Popen[bytes], read_fd: int
    ) -> None:
        """Wake the evaluator on each worker progress event, then reap its exit.

        Each line read from the notification channel is a wake trigger: the
        observer wakes the SAME evaluator, which re-reads the authoritative queue.
        One frame kind carries extra content the core consumes directly: a native
        ``session_identity`` frame reports a job's trusted native session id and
        path, which the live-view coordinator uses to auto-open a viewer. The
        frame is still ALSO a wake trigger, so terminal/queue handling is
        unchanged; any other line (a lifecycle trigger or a malformed line) stays
        content-agnostic. Frame handling is isolated per line: a frame whose
        content handling raises (a viewer open, a sidecar write, an identity
        fault) is dropped with an actionable warning and that frame is still a
        wake trigger, so every later frame keeps reaching the evaluator. A read
        error raised by the channel iterator itself simply means the channel
        closed (the worker exited or its write end broke) — never fatal and never
        retried here. After the channel closes, reap the worker's exit and wake
        once more so the final outcome is evaluated even if it exited before
        sending a line.
        """
        channel: Any = None
        try:
            channel = os.fdopen(read_fd, "r")
        except Exception:  # noqa: BLE001 - an unopenable channel is expected on exit
            channel = None
        if channel is not None:
            # A read error raised by the channel iterator itself means the channel
            # closed (the worker exited or its write end broke): suppress ends the
            # loop once, never retrying, so a broken channel can never spin this
            # thread. Only per-frame content handling is isolated below.
            with suppress(Exception):  # a closed/broken channel is expected on exit
                for trigger in channel:
                    if not self._closed:
                        # Per-frame isolation: one bad frame (a viewer open that
                        # raised, a sidecar write failure, an identity-handler
                        # fault) must never terminate the channel. Drop just that
                        # frame with an actionable warning so every later
                        # identity/lifecycle wake still reaches the evaluator.
                        try:
                            self._consume_notify_line(trigger)
                        except Exception as exc:  # noqa: BLE001 - one bad frame never ends the channel
                            print(
                                "orchestra live view warning: dropped one "
                                f"notification frame for {self._parent_session}: {exc}",
                                file=sys.stderr,
                                flush=True,
                            )
                        # The frame is still a wake trigger regardless of whether
                        # its content handling succeeded, so evaluation always runs.
                        self.request_evaluation()
            with suppress(Exception):
                channel.close()
        else:
            with suppress(OSError):
                os.close(read_fd)
        with suppress(Exception):  # reaping never aborts the observer
            proc.wait()
        if not self._closed:
            self.request_evaluation()

    def _consume_notify_line(self, raw: str) -> None:
        """Consume one notification-channel line; identity frames auto-open viewers.

        Only a self-describing ``session_identity`` frame carries content the core
        acts on directly; every other line (a plain lifecycle trigger or a
        malformed line) is left content-agnostic — the caller still wakes the
        evaluator. Parsing never raises out of the observer: a malformed identity
        frame must not crash the wake path or open a tab.
        """
        try:
            frame = json.loads(raw)
        except (ValueError, TypeError):
            return
        if not isinstance(frame, dict) or frame.get("type") != "session_identity":
            return
        self._handle_session_identity(
            frame.get("job_id"),
            frame.get("run_id"),
            frame.get("native_session_id"),
            frame.get("native_session_file"),
        )

    def _dispatch_ack(self, submission: Any, task_label: Any) -> dict[str, Any]:
        """Assemble the complete core-owned dispatch acknowledgement."""
        from orchestra.status import render_session_counts

        session_status = render_session_counts(status_query(self._queue, self._parent_session))
        ack_text = self._prompts["dispatch_ack"]
        role = submission.jobs[0].role if submission.jobs else ""
        identifiers = [f"Run: {submission.run_id}"]
        if role:
            identifiers.append(f"Role: {role}")
        if submission.jobs:
            jobs = ", ".join(
                f"#{job.sequence} {job.job_id} ({job.role})" for job in submission.jobs
            )
            identifiers.append(f"Jobs: {jobs}")
        lines = [ack_text, " · ".join(identifiers), session_status]
        if isinstance(task_label, str) and task_label:
            lines.append(f"Task label: {task_label}")
        if self._mode == "off":
            lines.append("Orchestra is in mode 'off'.")
        result: dict[str, Any] = {
            "run_id": submission.run_id,
            "role": role,
            "ack": ack_text,
            "jobs": [
                {"job_id": job.job_id, "sequence": job.sequence, "role": job.role}
                for job in submission.jobs
            ],
            "session_status": session_status,
            "text": "\n\n".join(lines),
        }
        # The structured field preserves the supplied label literally (even an
        # empty/whitespace string); only an absent label (None) omits it.
        if task_label is not None:
            result["task_label"] = task_label
        return result

    def _request_native_context(self) -> str:
        """Ask the host for parent context and block (off-loop) for the result.

        Invoked by Submit on an admission thread only when a resolved role
        opts in via configuration. The capture is requested by CORE (the host
        knows how to read context, not which role needs it); a rejection or
        timeout fails loudly — never a fake capture.
        """
        with self._eval_lock:
            if self._closed:
                raise ConnectionClosed("session runtime is closed")
            if self._shutting_down:
                # Fenced at registration: a capture requested after shutdown
                # began would park this admission for the whole native timeout,
                # and a result answered late would start work the sweep already
                # cancelled. Fail it here, where the real cause can be named.
                raise SubmitError(
                    f"native {NATIVE_CONTEXT_OPERATION} was not captured: {SHUTDOWN_CAUSE}"
                )
            self._ctx_seq += 1
            req_id = f"context-{self._ctx_seq}"
            event = threading.Event()
            holder: dict[str, Any] = {"event": event, "text": None}
            self._pending_context[req_id] = holder
        self._emit(
            {
                "kind": KIND_NATIVE_REQUEST,
                "id": req_id,
                "operation": NATIVE_CONTEXT_OPERATION,
                "arguments": {},
            }
        )
        if not event.wait(NATIVE_CONTEXT_TIMEOUT):
            self._pending_context.pop(req_id, None)
            raise SubmitError(f"native {NATIVE_CONTEXT_OPERATION} timed out")
        text = holder["text"]
        if not isinstance(text, str):
            # A rejection or a malformed result payload (data.text not a string)
            # leaves the captured text unset; fail loudly, never a fake capture.
            # A released waiter says what released it, so the submission's real
            # cause survives instead of being flattened into a rejection.
            cause = holder.get("cause")
            if cause:
                raise SubmitError(
                    f"native {NATIVE_CONTEXT_OPERATION} was not captured: {cause}"
                )
            raise SubmitError(f"native {NATIVE_CONTEXT_OPERATION} was rejected")
        return text

    def _handle_host_event(self, message: Mapping[str, Any]) -> None:
        event = message.get("event")
        if not isinstance(event, str) or not event:
            raise ProtocolError("host_event must carry a non-empty event name")
        if not isinstance(message.get("details", {}), dict):
            raise ProtocolError("host_event details must be an object")
        if event in ("available", "agent_start", "session_start"):
            self._native_available = True
        elif event in ("unavailable", "session_end", "session_switch"):
            self._native_available = False
        elif event == "compaction_start":
            self._compacting = True
        elif event in ("compaction_end", "compaction"):
            self._compacting = False
        # Any host event can reveal new durable state; wake the shared evaluator.
        self.request_evaluation()

    def _handle_native_result(self, message: Mapping[str, Any]) -> None:
        req_id = message.get("id")
        accepted = message.get("accepted")
        if not isinstance(req_id, (str, int)):
            raise ProtocolError("native_result must carry an id")
        if not isinstance(accepted, bool):
            raise ProtocolError("native_result accepted must be a boolean")
        if req_id in self._pending_context:
            # A blocking native parent-context capture (get_parent_context) that
            # an admission thread is waiting on. Resolve it by hand OUTSIDE the
            # evaluation lock: setting the event never waits, and the waiting
            # admission is off the event loop, so no lock is ever held across
            # the external native wait. An accepted result with data.text
            # populates the capture; a rejection or malformed payload leaves it
            # unset so the waiter fails loudly.
            holder = self._pending_context.pop(req_id)
            if accepted:
                data = message.get("data")
                if isinstance(data, dict) and isinstance(data.get("text"), str):
                    holder["text"] = data["text"]
            holder["event"].set()
            return
        # The delivery receipt mutates the same prepared/report state the
        # evaluator does (from any admission/observer thread), so guard it with
        # the single existing evaluation lock rather than a second tracker. No
        # external wait happens inside this section, so the lock is never held
        # across a native result. request_evaluation runs after release so the
        # non-reentrant lock is never re-acquired.
        acknowledged = False
        with self._eval_lock:
            if req_id == self._delivery_request_id:
                acknowledged = True
                if accepted:
                    # Native acceptance is a real host queueing: advance the
                    # queue-owned reported membership now, then clear the
                    # prepared report so a later pass does not re-deliver.
                    run_ids = tuple((self._prepared or {}).get("run_ids", ()))
                    self._queue.acknowledge_report(self._parent_session, run_ids)
                    self._prepared = None
                    self._delivery_request_id = None
                    self._delivery_failure = None
                else:
                    # A rejection is visible and never advances membership. The
                    # host's real reason and the runs the prepared report covers
                    # are retained instead of discarded, so status names the
                    # block. No retry loop is introduced; the report stays
                    # prepared-but-unsent so it remains inspectable and explicit
                    # host action can recover.
                    self._delivery_request_id = None
                    self._delivery_failure = ReportDeliveryFailure(
                        reason=_rejection_reason(message),
                        run_ids=tuple((self._prepared or {}).get("run_ids", ())),
                    )
        if acknowledged:
            self.request_evaluation()

    # -- evaluation --------------------------------------------------------

    def request_evaluation(self) -> None:
        """The entry point for evaluation: wake the evaluator, coalescing one follow-up.

        Every event path uses this method; ``_evaluate`` is internal and is only
        ever driven from here, so no caller can reach an evaluation pass outside
        this gate. At most one evaluation runs at a time; a request that arrives
        while one is in progress schedules exactly one follow-up pass after it
        finishes. Protected by ``_eval_lock`` so admission and observer threads
        cannot race on evaluation state or run ``_evaluate`` concurrently. A
        closed runtime never evaluates: an observer waking after ``close``
        returns without querying a queue the owner may already have closed.
        """
        with self._eval_lock:
            if self._closed:
                return
            if self._evaluating:
                self._followup = True
                return
            self._evaluating = True
        try:
            while True:
                self._evaluate()
                with self._eval_lock:
                    if not self._followup:
                        break
                    self._followup = False
        finally:
            with self._eval_lock:
                self._evaluating = False

    def _evaluate(self) -> None:
        """Run one evaluation pass over the authoritative queue state.

        Internal: driven only by ``request_evaluation``, which owns admission,
        serialization, and coalescing.

        Reconcile confirmed-dead dispatchers in the existing safe scope, take
        the queue snapshot, emit status, prepare at most one report when ready,
        and request native delivery when available. Pure snapshot reads never
        reconcile or acknowledge; reconciliation and acknowledgement here run
        only on a real dead-dispatcher loss or a real native receipt. A closed
        runtime evaluates nothing: the first action is a queue read, so the
        closed check must precede it, never after.
        """
        if self._closed:
            return
        reconcile.reconcile_abandoned(
            self._queue, self._state_dir, parent_session=self._parent_session
        )

        # Take the authoritative snapshot AND make the prepared/delivery decision
        # as ONE section under the existing evaluation lock. The native delivery
        # receipt mutates the same prepared/report state under this same lock, so
        # it can never interleave between the snapshot and the prepared-state
        # decision: a stale "ready" snapshot cannot re-prepare a run the receipt
        # already acknowledged and cleared. No external wait happens inside this
        # section (assembly and emit are in-process), so the lock is never held
        # across a native wait, and job execution stays independent/parallel.
        with self._eval_lock:
            snap = self._queue.snapshot(self._parent_session)

            # Status, readiness selection, and Results all derive from this ONE
            # snapshot: pass it to status so the meter is the same consistent read
            # that chose the ready runs, and on to assembly for the idle check.
            data = status_query(self._queue, self._parent_session, snapshot=snap)
            frame: dict[str, Any] = {
                "kind": KIND_STATUS,
                "text": render_running_meter(data),
                "native_session_ids": self._native_session_ids(snap),
                "mode_text": f"(Orchestra: {self._mode})",
                "mode": self._mode,
                "running_roles": running_role_counts(data),
            }
            if self._config is not None:
                frame["concurrency_limit"] = self._config.runtime.concurrency.per_session_limit
            self._emit(frame)

            if self._prepared is None and snap.ready and self._delivery_failure is None:
                try:
                    self._prepared = self._assemble(snap.ready_run_ids, snap)
                except Exception as exc:  # noqa: BLE001 - assembly failure is visible, never a crash
                    self._delivery_failure = ReportDeliveryFailure(
                        reason=f"report assembly raised {type(exc).__name__}: {exc}",
                        run_ids=tuple(snap.ready_run_ids),
                    )

            if (
                self._prepared is not None
                and self._delivery_request_id is None
                and self._delivery_failure is None
                and self.native_available
            ):
                self._request_delivery()

            self._arm_timer(snap)
            # Note owned, now-terminal viewers: each completion footer is
            # published immediately, but a tab is closed only once its whole run
            # is settled. The blocking cmux close runs after the lock is released
            # so a slow tab action never stalls dispatch or report handling.
            terminal_actions = self._collect_terminal_actions(snap)

        self._settle_terminal_viewers(terminal_actions)

    def _delivery_failure_lines(self) -> list[str]:
        """Status lines for the current delivery block, empty when none exists.

        The delivery state is session-runtime state, not a queue fact, so it is
        composed here and appended to the queue-derived status text.
        """
        failure = self._delivery_failure
        if failure is None:
            return []
        runs = ", ".join(failure.run_ids) if failure.run_ids else "(none)"
        return [
            "Report delivery blocked:",
            f"  runs: {runs}",
            f"  reason: {failure.reason}",
        ]

    def _assemble(
        self, run_ids: tuple[str, ...], snap: Any
    ) -> dict[str, Any]:
        ret = results.assemble_session(
            self._queue,
            self._state_dir,
            self._prompts,
            self._parent_session,
            run_ids,
            snapshot=snap,
        )
        return {
            "run_ids": list(ret.run_ids),
            "category": ret.category,
            "hint": ret.hint,
            "note": ret.note,
            "text": results.render_report_text(ret),
            "jobs": [asdict(job) for job in ret.jobs],
        }

    def _request_delivery(self) -> None:
        assert self._prepared is not None  # set by caller
        self._native_seq += 1
        req_id = f"deliver-{self._native_seq}"
        self._delivery_request_id = req_id
        self._emit(
            {
                "kind": KIND_NATIVE_REQUEST,
                "id": req_id,
                "operation": "deliver_report",
                "arguments": {"text": self._prepared["text"], "report": self._prepared},
            }
        )

    # -- periodic backstop -------------------------------------------------

    def _arm_timer(self, snap: Any) -> None:
        """Schedule the next backstop only while active work is outstanding."""
        # A prepared-but-failed delivery is not outstanding: it stays for
        # inspection but never becomes a silent retry loop.
        outstanding = snap.active or (
            self._prepared is not None and self._delivery_failure is None
        )
        if outstanding:
            self._next_due = self._monotonic() + self._interval
        else:
            self._next_due = None

    def time_until_due(self) -> float | None:
        """Seconds until the next backstop, or None when none is scheduled."""
        if self._next_due is None:
            return None
        return max(0.0, self._next_due - self._monotonic())

    def on_tick(self) -> None:
        """Handle a timer tick: run the same evaluator and re-arm if needed."""
        # The tick is only delivered when a due was armed; run the shared pass.
        self._next_due = None
        if not self._closed:
            self.request_evaluation()

    # -- serve loop --------------------------------------------------------

    def serve(self, source: Any) -> None:
        """Read framed messages until the stream ends, running the evaluator.

        ``source`` is a frame source exposing ``poll(timeout)`` returning a line,
        ``TIMEOUT`` (no input yet), or ``None`` (EOF). The loop keeps accepting
        frames (requests, host events, native results) while idle and wakes for
        the periodic backstop while work is outstanding. Closing stops only this
        loop and its timer; it never touches independently-launched execution.
        """
        poll = source.poll
        try:
            while not self._closed:
                timeout = self._poll_timeout()
                outcome = poll(timeout)
                if outcome is None:
                    break  # EOF: the connection stream closed
                if isinstance(outcome, _Timeout):
                    self.on_tick()
                    continue
                self._dispatch_line(outcome)
        finally:
            # Proper teardown: stop the timer, release any parked context
            # waiter, and join the connection's own admission threads so a
            # caller may close the queue immediately after serve returns.
            self.close()

    def _poll_timeout(self) -> float | None:
        due = self.time_until_due()
        if due is None:
            return None  # idle: block for the next frame
        return due

    def _dispatch_line(self, line: str) -> None:
        if not line.strip():
            return
        try:
            message = decode_line(line)
            reply = self.handle(message)
        except ProtocolError as exc:
            self._emit({"kind": KIND_REPLY, "id": None, "error": f"protocol error: {exc}"})
            return
        except ConnectionClosed:
            raise
        if reply is not None:
            self._emit(reply)

    def close(self) -> None:
        """Close the runtime loop and timer (never touches running execution).

        Lifecycle guarantee: after ``close`` returns, no thread this runtime
        owns touches the queue again, so the owner may then ``queue.close()``
        safely. It (1) stops the timer and marks the runtime closed so no
        later evaluation runs, (2) releases any admission thread blocked on a
        native context capture so it fails its submission promptly and its join
        below cannot hang, and (3) joins the connection's OWN admission threads
        so their final ``finish_submission``/evaluation complete before the
        queue is closed. It never joins or signals an independently-launched
        execution worker or its observer — those keep their own process groups
        and outlive this connection; their post-exit wake is a no-op once
        ``_closed`` is set.
        """
        self._closed = True
        self._next_due = None
        # Release native-context waiters first: an admission thread parked on
        # ``event.wait`` would otherwise hold its join until the 120s capture
        # timeout. A released waiter finds no text and fails its submission
        # loudly (never a fake capture), then its ``request_evaluation`` is a
        # no-op because ``_closed`` is already set.
        self._release_native_waiters()
        # Join this connection's own admission threads (bounded) so none is
        # mid-queue-touch when the owner closes the queue. Observers and worker
        # processes are intentionally NOT joined: waiting on them would wait on
        # independent execution, which this contract must never do.
        self._join_admission_threads()

    def _join_admission_threads(self) -> list[threading.Thread]:
        """Join this connection's OWN admission threads; return any still alive.

        Returns the threads that outlived the join bound, so a caller can tell
        "nothing was in flight" apart from "an admission is still running".
        """
        for thread in list(self._admission_threads):
            if thread is not threading.current_thread():
                thread.join(timeout=ADMISSION_JOIN_TIMEOUT)
        # Prune finished threads so a long-lived session does not grow the list.
        alive = [thread for thread in self._admission_threads if thread.is_alive()]
        self._admission_threads = alive
        return alive
