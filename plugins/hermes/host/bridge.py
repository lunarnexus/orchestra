"""Hermes-side client for Orchestra's ``__session`` JSONL bridge.

One :class:`SessionBridge` attaches ONE trusted native Hermes session to ONE
Orchestra core process (``python -m orchestra __session --parent-session
<id>``) and speaks the fixed wire contract of ``src/orchestra/session.py``
over that process's stdio, newline-framed JSON:

* host -> core: ``{"kind": "request", "id", "operation", "arguments"}``,
  ``{"kind": "native_result", "id", "accepted", "data"?, "error"?}``
* core -> host: ``{"kind": "reply", "id", "result"|"error"}``,
  ``{"kind": "status", ...}`` (footer text, mode, running roles),
  ``{"kind": "native_request", "id", "operation", "arguments"}``

The trusted identity rule holds here as in core: the parent session id is
bound once from the host-supplied argument (in the host slice, the native
``on_session_open`` hook's session id — never prompt or model text) and is
passed to the core process as a launch argument, where core binds it.

Delivery: when core emits a ``deliver_report`` native_request, the bridge
arms ONE pending report receipt (the request id and exact report text), then
hands the report text to the supplied session-bound native injector (in the
host slice, Hermes ``ctx.inject_message`` with the session's key). The
injector's ``True`` only SCHEDULES delivery, so it is not an acceptance:
``accepted: true`` is relayed only when the host later calls
:meth:`SessionBridge.observe_native_message` with the native session id and
message text the native session actually admitted, matching the bound parent
session and the armed report text exactly. A ``False`` injector answer or a
raise is relayed as ``accepted: false`` with the real cause in ``error``;
a scheduled report never observed within the bounded confirmation window is
relayed as ``accepted: false`` naming that unconfirmed state. A mismatch
confirms nothing and a failed delivery is never retried. Completion is
serialized so exactly one reply is sent per delivery request, and closing
the connection retires the armed receipt without a reply. The bridge never
reports an acceptance it did not observe.

Context capture: when core emits a ``get_parent_context`` native_request, the
bridge reads the bound session through the supplied session-bound reader (a
no-argument callable returning the host's native context text) and answers in
the same framing: ``accepted: true`` with ``data: {"text": ...}`` for the
reader's real capture — including a genuinely empty one — and
``accepted: false`` with the real cause when the read fails or yields no text.
The bridge never invents context text.

Scope of this client: attach, request/reply, report delivery with native
receipt confirmation, and parent context capture. Host hook registration —
wiring the host's native message hook to
``SessionBridge.observe_native_message(session_id=..., text=...)`` —
system-instruction (SPSI) injection,
lifecycle ``host_event`` forwarding, and native status presentation belong to
the later host slice; ``status`` frames are parsed and otherwise left alone here.

The module is standalone: standard library only, no imports of ``orchestra``
or ``hermes`` — the host supplies the injector, exactly as Pi's extension
supplies its own delivery path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# The native operation core asks the host to capture parent context (the same
# name ``src/orchestra/session.py`` uses; this client imports nothing from core).
NATIVE_CONTEXT_OPERATION = "get_parent_context"

# The sidecar record the bundle's installer writes beside an installed copy:
# ``{"root": <orchestra checkout root>, "python": <checkout interpreter>}``.
# Same name the installer writes it under (``plugins/hermes/install.py``).
INSTALL_MARKER = "install.json"

# Hermes' own profile selection: the home a Hermes process runs as, from which
# its provider, model default and session store all resolve.
HERMES_HOME_ENV = "HERMES_HOME"

# Bounded wait for a correlated reply to a request (the core answers every
# request inline or with a real error; the bound only fails a hung core).
_REQUEST_TIMEOUT = 30.0
# Bounded wait for the native session to admit an armed report (the host's
# observation hook must fire within it) before the delivery is reported
# unconfirmed. Bounded failure, never a retry.
_REPORT_CONFIRM_SECONDS = 30.0
# Bounded teardown wait after closing the connection's stdin.
_CLOSE_SECONDS = 5.0
# How much of the core's stderr tail survives for failure causes.
_STDERR_TAIL_CHARS = 2000


class BridgeError(Exception):
    """The bridge or its core connection failed; the message is the real cause."""


def install_record() -> dict[str, str] | None:
    """The sidecar install record beside this module, or None when absent.

    Absent means the bundle runs from its own checkout, where the checkout
    location derivation applies (the fallback the checkout-source tests and
    direct checkout use rely on). A record that EXISTS but is unreadable,
    not JSON, or lacks non-blank string ``root``/``python`` entries raises:
    an installed copy with unusable metadata must fail closed rather than
    silently resolve core from wherever the host happens to keep it.
    """
    path = Path(__file__).resolve().parent / INSTALL_MARKER
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise BridgeError(f"installed Orchestra record is unreadable: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise BridgeError(f"installed Orchestra record is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or not all(
        isinstance(parsed.get(key), str) and parsed[key].strip()
        for key in ("root", "python")
    ):
        raise BridgeError(
            "installed Orchestra record must carry non-blank string 'root' and 'python'"
        )
    return {"root": parsed["root"], "python": parsed["python"]}


def orchestra_root() -> Path:
    """The Orchestra checkout this bundle resolves core from.

    The install record's root for an installed copy (see :func:`install_record`
    for the fail-closed rule on unusable metadata), or the checkout this file
    ships in when no record was ever written. The host package's core-guard
    path and the core launch below both resolve through here, so one rule
    governs both.
    """
    record = install_record()
    if record is None:
        return Path(__file__).resolve().parents[3]
    return Path(record["root"])


def default_argv(parent_session: str) -> list[str]:
    """The real core entry launch for the bridge, bound to *parent_session*.

    An installed copy launches with the record's checkout interpreter — the
    host's own interpreter cannot run core — and only the checkout-source
    fallback uses the current interpreter.
    """
    record = install_record()
    python = sys.executable if record is None else record["python"]
    return [
        python, "-m", "orchestra", "__session",
        "--parent-session", parent_session,
    ]


def default_env() -> dict[str, str]:
    """Environment for the spawned core, resolved from the install record.

    Code provenance and configuration are kept separate, exactly as the Pi
    extension pins them. CODE: ``PYTHONPATH`` is exactly ``<root>/src`` —
    *root* is the recorded checkout of an installed copy, never a path derived
    from the Hermes installation location, or the checkout the bundle ships in
    otherwise (the same resolution the host package uses for the core-owned
    guard) — and it replaces any inherited value, so no ambient checkout can
    supply ``python -m orchestra``'s code.

    CONFIGURATION: ``ORCHESTRA_CONFIG`` selects only which configuration core
    reads, so an explicitly set one is kept for that purpose and the recorded
    root fills in when none is set.
    """
    env = dict(os.environ)
    root = orchestra_root()
    env["PYTHONPATH"] = str(root / "src")
    env.setdefault("ORCHESTRA_CONFIG", str(root))
    return env


def session_env(hermes_home: str) -> dict[str, str]:
    """The core launch environment for ONE session, with its Hermes profile pinned.

    ``default_env`` plus the profile home the host resolved for the session being
    attached, replacing whatever ``HERMES_HOME`` the host process carries. That
    replacement is the point: one Hermes gateway process serves several profiles,
    so the process's own home is its launch profile, not the profile of the
    session asking for the work. Pinning the session's own home here is what makes
    every core, dispatcher and worker process this connection launches run as the
    profile that asked for the job, so the provider, model default and session
    store behind a job are that profile's. The value is never derived here; the
    host resolves it from the native session context.
    """
    env = default_env()
    env[HERMES_HOME_ENV] = hermes_home
    return env


class SessionBridge:
    """One attached Hermes session's client connection to one core process."""

    def __init__(
        self,
        parent_session: str,
        *,
        injector: Callable[[str], bool],
        context_reader: Callable[[], str],
        argv: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        on_status: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Bind *parent_session* (host-supplied trusted identity), the
        session-bound native *injector* (a callable taking the report text and
        returning the host's real acceptance — Hermes ``inject_message``
        returns ``True`` only when the host accepted it), and the
        session-bound *context_reader* (a no-argument callable returning the
        bound session's native context text)."""
        if not isinstance(parent_session, str) or not parent_session.strip():
            raise ValueError(
                "parent_session must be the trusted native session id supplied by the host"
            )
        if not callable(injector):
            # Argument validation for the host-supplied injector contract, in
            # line with the sibling argument checks here: a non-callable is an
            # invalid value, not a strict-type mismatch worth TypeError.
            raise ValueError(  # noqa: TRY004 - invalid argument value, matching sibling checks
                "injector must be a callable taking the report text and returning acceptance"
            )
        if not callable(context_reader):
            # Same host-supplied callable contract as the injector.
            raise ValueError(  # noqa: TRY004 - invalid argument value, matching sibling checks
                "context_reader must be a callable returning the session's context text"
            )
        self._parent_session = parent_session
        self._injector = injector
        self._context_reader = context_reader
        self._on_status = on_status
        self._argv = list(argv) if argv is not None else default_argv(parent_session)
        if not self._argv or not all(isinstance(token, str) for token in self._argv):
            raise ValueError("argv must be a non-empty sequence of strings")
        self._env = dict(env) if env is not None else default_env()
        self._process: subprocess.Popen[str] | None = None
        self._closed = False
        self._seq = 0
        self._lock = threading.Lock()
        self._pending: dict[Any, dict[str, Any]] = {}
        # Report receipt state: ONE armed delivery awaiting native admission,
        # guarded by its own lock so observation, timeout, injector failure
        # and connection close serialize into exactly one completion.
        self._report_lock = threading.Lock()
        self._armed_report: dict[str, Any] | None = None
        # Frame writes are serialized: the reader thread and a completing
        # observation (host hook thread) can emit concurrently.
        self._write_lock = threading.Lock()
        self._stderr_chunks: list[str] = []
        self._reader_error: BaseException | None = None

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Launch the bound core process and begin reading its frames."""
        if self._process is not None:
            raise BridgeError("orchestra session bridge is already started")
        try:
            self._process = subprocess.Popen(
                self._argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                env=self._env,
            )
        except OSError as exc:
            raise BridgeError(f"failed to launch the orchestra session core: {exc}") from exc
        threading.Thread(
            target=_drain_stderr, args=(self._process.stderr, self._stderr_chunks),
            daemon=True,
        ).start()
        threading.Thread(target=self._reader, daemon=True).start()

    def close(self) -> None:
        """Close this connection: stop reading, end the core process, and
        fail any in-flight request loudly. Only this connection's core
        process is closed — never independently-launched execution."""
        self._closed = True
        process = self._process
        if process is None:
            self._finish_connection()
            return
        stdin = process.stdin
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
        try:
            process.terminate()
            process.wait(timeout=_CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=_CLOSE_SECONDS)
            except (subprocess.TimeoutExpired, OSError):
                pass
        except OSError:
            pass
        self._finish_connection()

    # -- requests -------------------------------------------------------------

    def request(
        self,
        operation: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> Any:
        """Send one request and return its correlated reply's result.

        A core error reply raises :class:`BridgeError` carrying the core's
        real message — never a success-shaped fallback. A send that never
        reached core raises :class:`BridgeError` carrying the real send cause
        and leaves this request un-pended.
        """
        if self._closed or self._process is None:
            raise BridgeError("orchestra session bridge is closed")
        if not isinstance(operation, str) or not operation:
            raise ValueError("operation must be a non-empty string")
        args: Mapping[str, Any] = {} if arguments is None else arguments
        if not isinstance(args, dict):
            # Invalid request-arguments value, matching the sibling argument
            # checks rather than raising a strict-type TypeError.
            raise ValueError(  # noqa: TRY004 - invalid argument value, matching sibling checks
                "request arguments must be an object"
            )
        self._seq += 1
        req_id = f"req-{self._seq}"
        holder: dict[str, Any] = {"event": threading.Event()}
        with self._lock:
            self._pending[req_id] = holder
        try:
            self._emit(
                {"kind": "request", "id": req_id, "operation": operation, "arguments": dict(args)}
            )
        except (BridgeError, OSError) as exc:
            # The frame never reached core, so no reply can arrive for it: drop
            # this request's holder and report the real send cause (a core that
            # already exited makes stdin a broken pipe). No retry, no fallback.
            with self._lock:
                self._pending.pop(req_id, None)
            raise BridgeError(
                f"failed to send {operation!r} to the orchestra core: {exc}"
            ) from exc
        if not holder["event"].wait(timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            raise BridgeError(f"no reply to {operation!r} within {timeout}s")
        if holder.get("error") is not None:
            raise BridgeError(holder["error"])
        return holder.get("result")

    # -- frame handling (reader thread) ---------------------------------------

    def _reader(self) -> None:
        try:
            stream = self._process.stdout if self._process is not None else None
            if stream is not None:
                for line in stream:
                    self._on_line(line)
        except Exception as exc:  # noqa: BLE001 - surfaced through failed requests
            self._reader_error = exc
        finally:
            self._finish_connection()

    def _on_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            frame = json.loads(line)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return
        kind = frame.get("kind")
        if kind == "reply":
            self._resolve_reply(frame)
        elif kind == "native_request":
            self._handle_native_request(frame)
        elif kind == "status" and not self._closed and self._on_status is not None:
            self._on_status(frame)

    def _resolve_reply(self, frame: dict) -> None:
        req_id = frame.get("id")
        with self._lock:
            holder = self._pending.pop(req_id, None)
        if holder is None:
            return  # reply for an unknown or already-timed-out request
        if "error" in frame:
            error = frame["error"]
            holder["error"] = error if isinstance(error, str) else str(error)
        else:
            holder["result"] = frame.get("result")
        holder["event"].set()

    def _handle_native_request(self, frame: dict) -> None:
        req_id = frame.get("id")
        operation = frame.get("operation")
        if (
            not isinstance(req_id, (str, int))
            or not isinstance(operation, str)
            or not operation
        ):
            return  # malformed frame: nothing honest to answer with
        arguments = frame.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        if operation == "deliver_report":
            text = arguments.get("text")
            if not isinstance(text, str):
                self._native_result(
                    req_id, False, error="deliver_report requires a text argument"
                )
                return
            self._deliver_report(req_id, text)
            return
        if operation == NATIVE_CONTEXT_OPERATION:
            try:
                text = self._context_reader()
            except Exception as exc:  # noqa: BLE001 - relay the real read failure, never invent context
                self._native_result(req_id, False, error=str(exc) or type(exc).__name__)
                return
            if not isinstance(text, str):
                self._native_result(
                    req_id,
                    False,
                    error=(
                        f"{NATIVE_CONTEXT_OPERATION} requires a text result "
                        "from the context reader"
                    ),
                )
                return
            # An empty capture is the session's real (empty) context, not a
            # reason to substitute invented text.
            self._native_result(req_id, True, data={"text": text})
            return
        self._native_result(
            req_id, False, error=f"unsupported native operation: {operation}"
        )

    # -- report receipt (delivery confirmation) --------------------------------

    def observe_native_message(self, *, session_id: str, text: str) -> bool:
        """Record one message the native session actually admitted.

        The host's native message hook (the installed ``pre_llm_call`` hook
        carries the native ``session_id`` and ``user_message``) calls this on
        a host thread for every message the session shows. Returns True only
        when the observation confirms the one armed report receipt — the
        session id equals this bridge's bound parent session AND the text
        equals the armed report text exactly. A mismatch, or no armed report,
        confirms nothing and is never a retry: the pending delivery simply
        stays pending until a matching observation or the bounded
        unconfirmed failure. Completion is serialized, so only the first
        matching reply for a delivery reaches core.
        """
        with self._report_lock:
            receipt = self._armed_report
            if (
                receipt is None
                or receipt["settled"]
                or session_id != self._parent_session
                or text != receipt["text"]
            ):
                return False
            return self._settle_report(receipt, True)

    def _deliver_report(self, req_id: Any, text: str) -> None:
        """Arm the receipt BEFORE scheduling, then hand the report to the injector.

        Arming first is what lets an observation that arrives while the
        injector is still running (the session can admit the message inside
        the scheduling call) match. A scheduled-but-never-observed report
        fails bounded and unconfirmed on a monitor thread, keeping the reader
        free to answer core while the confirmation window is open.
        """
        receipt = self._arm_report(req_id, text)
        if receipt["settled"]:
            return  # the connection closed before arming; no reply can travel
        try:
            accepted = bool(self._injector(text))
        except Exception as exc:  # noqa: BLE001 - relay the real failure, never fake acceptance
            with self._report_lock:
                self._settle_report(receipt, False, error=str(exc) or type(exc).__name__)
            return
        if not accepted:
            with self._report_lock:
                self._settle_report(receipt, False)
            return
        threading.Thread(
            target=self._await_report_confirmation, args=(receipt,), daemon=True
        ).start()

    def _arm_report(self, req_id: Any, text: str) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "req_id": req_id, "text": text,
            "event": threading.Event(), "settled": False,
        }
        with self._report_lock:
            if self._closed:
                receipt["settled"] = True  # retired before it could ever be answered
            else:
                self._armed_report = receipt
        return receipt

    def _await_report_confirmation(self, receipt: dict[str, Any]) -> None:
        """Monitor thread: fail the delivery, bounded and unconfirmed, if no
        matching observation settles the receipt within the window."""
        if receipt["event"].wait(_REPORT_CONFIRM_SECONDS):
            return
        with self._report_lock:
            self._settle_report(
                receipt, False,
                error=(
                    f"report was not admitted to native session "
                    f"{self._parent_session} within {_REPORT_CONFIRM_SECONDS}s"
                ),
            )

    def _settle_report(
        self, receipt: dict[str, Any], accepted: bool, *, error: str | None = None
    ) -> bool:
        """Complete one receipt; the FIRST caller wins and sends the one reply.

        Must be called with ``_report_lock`` held. A retired receipt (the
        connection already ended) completes silently — the honest reply has
        no connection to travel on.
        """
        if receipt["settled"]:
            return False
        receipt["settled"] = True
        receipt["event"].set()
        if self._armed_report is receipt:
            self._armed_report = None
        if self._closed:
            return True
        try:
            self._native_result(receipt["req_id"], accepted, error=error)
        except (BridgeError, OSError):
            pass  # the connection ended between the check and the write
        return True

    def _native_result(
        self,
        req_id: Any,
        accepted: bool,
        *,
        error: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        frame: dict[str, Any] = {
            "kind": "native_result", "id": req_id, "accepted": accepted,
        }
        if error is not None:
            frame["error"] = error
        if data is not None:
            frame["data"] = dict(data)
        self._emit(frame)

    # -- shared plumbing -------------------------------------------------------

    def _emit(self, frame: Mapping[str, Any]) -> None:
        stdin = self._process.stdin if self._process is not None else None
        if stdin is None or stdin.closed:
            raise BridgeError("orchestra session bridge is closed")
        with self._write_lock:  # reader and completing observations can emit at once
            stdin.write(json.dumps(dict(frame)) + "\n")
            stdin.flush()

    def _finish_connection(self) -> None:
        """Fail every in-flight request with the real connection cause."""
        message = "orchestra core connection closed before replying"
        details: list[str] = []
        if self._reader_error is not None:
            details.append(str(self._reader_error))
        tail = "".join(self._stderr_chunks).strip()
        if tail:
            details.append(f"core stderr: {tail[-_STDERR_TAIL_CHARS:]}")
        if details:
            message += ": " + "; ".join(details)
        with self._report_lock:
            # Close retirement: an unconfirmed armed receipt dies with the
            # connection — no reply, no retry, no late confirmation.
            armed = self._armed_report
            self._armed_report = None
            if armed is not None:
                armed["settled"] = True
                armed["event"].set()
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for holder in pending:
            holder["error"] = message
            holder["event"].set()


def _drain_stderr(stream: Any, chunks: list[str]) -> None:
    """Collect the core's stderr so a failed launch or read can name the cause."""
    try:
        for chunk in stream:
            chunks.append(chunk)
            if len(chunks) > 20:  # bounded: only the recent tail matters
                del chunks[:10]
    except (OSError, ValueError):
        pass
