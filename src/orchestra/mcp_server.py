"""MCP server exposing one attached session's Orchestra tools over stdio.

``python -m orchestra mcp --parent-session-env NAME`` is launched by any harness
that speaks the Model Context Protocol. It translates ``tools/list`` and
``tools/call`` into the operations of the :class:`SessionRuntime` it hosts, so
tool wording, validation, and results stay core-owned and no harness needs its
own tool registration. It speaks the stdio transport directly: newline-framed
JSON-RPC 2.0, one message per line.

* Identity comes from the environment variable the harness names at launch,
  never from a tool argument.
* Tools are listed only while the session's mode is on; a mode change emits
  ``notifications/tools/list_changed``.
* A marked Orchestra subagent gets a server with no tools and no runtime.
* MCP cannot carry user controls, reports, or native context. A harness that
  supplies ``--control-dir`` reaches the session for those from its hooks through
  :mod:`orchestra.host_control`, and ``--context-command`` names the program that
  renders the harness's own transcript as parent context. Without them the
  session counts as unavailable, so core retains prepared reports.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO

from orchestra import plugin_interface
from orchestra.config import OrchestraConfig
from orchestra.dispatch_guard import orchestra_can_dispatch
from orchestra.host_control import ControlSocket, ReportDelivery, socket_path
from orchestra.queue import JobQueue
from orchestra.session import (
    KIND_HOST_EVENT,
    KIND_NATIVE_REQUEST,
    KIND_NATIVE_RESULT,
    KIND_REPLY,
    KIND_REQUEST,
    KIND_STATUS,
    NATIVE_CONTEXT_OPERATION,
    NATIVE_CONTEXT_TIMEOUT,
    TIMEOUT,
    SessionRuntime,
    encode_line,
)

# Protocol revisions whose initialize/tools subset this server implements,
# newest first. An unknown requested revision is answered with the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

DISPATCH_TOOL = "orch_dispatch"
STATUS_TOOL = "orch_status"

# A dispatch reply can wait on a native parent-context capture, so the bound sits
# above that one; it only fails a hung runtime.
REQUEST_TIMEOUT = NATIVE_CONTEXT_TIMEOUT + 30.0

_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600


class _FrameQueue:
    """In-memory frame source for :meth:`SessionRuntime.serve`; None is EOF."""

    def __init__(self) -> None:
        self._frames: queue.Queue[str | None] = queue.Queue()

    def put(self, frame: Mapping[str, Any] | None) -> None:
        self._frames.put(None if frame is None else encode_line(frame))

    def poll(self, timeout: float | None) -> Any:
        try:
            return self._frames.get(timeout=timeout)
        except queue.Empty:
            return TIMEOUT


class _Session:
    """The hosted runtime plus blocking request/reply over its frame protocol."""

    def __init__(
        self,
        config: OrchestraConfig,
        jobs: JobQueue,
        parent_session: str,
        on_mode_change: Callable[[], None],
        on_native_request: Callable[[_Session, dict[str, Any]], None],
    ) -> None:
        self.parent_session = parent_session
        self._frames = _FrameQueue()
        self._lock = threading.Lock()
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._seq = 0
        self._on_mode_change = on_mode_change
        self._on_native_request = on_native_request
        self.mode = config.runtime.default_mode
        self._runtime = SessionRuntime(
            queue=jobs,
            parent_session=parent_session,
            state_dir=config.runtime.state_dir,
            prompts=config.prompts,
            send=self._on_frame,
            mode=self.mode,
            config=config,
        )
        self.host_event("unavailable")
        self._thread = threading.Thread(
            target=self._runtime.serve, args=(self._frames,), daemon=True
        )
        self._thread.start()

    def request(self, operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Run one operation; a core error is raised with core's own message."""
        reply: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._lock:
            self._seq += 1
            req_id = f"mcp-{self._seq}"
            self._pending[req_id] = reply
        self._frames.put(
            {
                "kind": KIND_REQUEST,
                "id": req_id,
                "operation": operation,
                "arguments": dict(arguments),
            }
        )
        try:
            frame = reply.get(timeout=REQUEST_TIMEOUT)
        except queue.Empty:
            raise RuntimeError(f"no reply to {operation!r} within {REQUEST_TIMEOUT}s") from None
        finally:
            with self._lock:
                self._pending.pop(req_id, None)
        if "error" in frame:
            raise RuntimeError(str(frame["error"]))
        result: dict[str, Any] = frame["result"]
        return result

    def host_event(self, event: str) -> None:
        self._frames.put({"kind": KIND_HOST_EVENT, "event": event})

    def native_result(
        self, req_id: Any, accepted: bool, *, error: str = "", text: str | None = None
    ) -> None:
        frame: dict[str, Any] = {
            "kind": KIND_NATIVE_RESULT, "id": req_id, "accepted": accepted,
        }
        if error:
            frame["error"] = error
        if text is not None:
            frame["data"] = {"text": text}
        self._frames.put(frame)

    def close(self) -> None:
        """End the runtime; independently launched execution keeps running."""
        self._frames.put(None)
        self._thread.join()
        with self._lock:
            pending = list(self._pending.values())
        for reply in pending:
            if reply.empty():
                reply.put({"error": "the Orchestra session closed before replying"})

    def _on_frame(self, frame: dict[str, Any]) -> None:
        kind = frame["kind"]
        if kind == KIND_REPLY:
            with self._lock:
                reply = self._pending.get(frame["id"])
            if reply is not None:
                reply.put(frame)
        elif kind == KIND_STATUS and frame["mode"] != self.mode:
            self.mode = frame["mode"]
            self._on_mode_change()
        elif kind == KIND_NATIVE_REQUEST:
            self._on_native_request(self, frame)


class McpServer:
    """One stdio MCP connection. ``session`` is None for a marked subagent."""

    def __init__(self, output: TextIO, context_command: Sequence[str] = ()) -> None:
        self._output = output
        self._write_lock = threading.Lock()
        self._session: _Session | None = None
        self._tools: list[dict[str, Any]] = []
        self._actions: list[str] = []
        self._subcommands: list[str] = []
        self._context_command = list(context_command)
        # The harness's own reference to its transcript, as its hooks report it.
        self._context_ref = ""
        self._bind_lock = threading.Lock()
        self._delivery = ReportDelivery(self._announce)

    def attach(self, config: OrchestraConfig, jobs: JobQueue, parent_session: str) -> None:
        self._config, self._jobs = config, jobs
        self._session = _Session(
            config, jobs, parent_session, self._tools_changed, self._native_request
        )
        # The runtime's own init reply carries the live-view availability check.
        actions = self._session.request("initial-mode", {})["tools"]["actions"]
        metadata: dict[str, Any] = plugin_interface.project_tool_metadata(
            config, liveview_available="liveview" in actions
        )
        self._subcommands = metadata["command"]["subcommands"]
        self._actions = metadata["actions"]
        self._tools = [
            _tool(DISPATCH_TOOL, metadata["dispatch"], required="goal"),
            _tool(STATUS_TOOL, metadata["status"], required="action"),
        ]
        self._tools[1]["inputSchema"]["properties"]["action"]["enum"] = self._actions

    def serve(self, source: TextIO) -> None:
        """Answer messages until the client closes stdin."""
        try:
            for line in source:
                if line.strip():
                    self._handle_line(line)
        finally:
            if self._session is not None:
                self._session.close()

    def _handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError as exc:
            self._error(None, _PARSE_ERROR, f"parse error: {exc}")
            return
        if not isinstance(message, dict):
            self._error(None, _INVALID_REQUEST, "message must be a JSON-RPC object")
            return
        if "id" not in message or "method" not in message:
            return  # notifications and client responses need no answer
        req_id, method = message["id"], message["method"]
        params = message.get("params") or {}
        if not isinstance(params, dict):
            self._error(req_id, _INVALID_PARAMS, "params must be an object")
        elif method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            self._result(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "orchestra", "version": _version()},
                },
            )
        elif method == "ping":
            self._result(req_id, {})
        elif method == "tools/list":
            self._result(req_id, {"tools": self._tools if self._enabled() else []})
        elif method == "tools/call":
            # A dispatch can block on native context, so each call has its own
            # thread and parallel calls and pings stay responsive.
            threading.Thread(target=self._call, args=(req_id, params), daemon=True).start()
        else:
            self._error(req_id, _METHOD_NOT_FOUND, f"method not found: {method}")

    def _call(self, req_id: Any, params: Mapping[str, Any]) -> None:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name not in (DISPATCH_TOOL, STATUS_TOOL) or not isinstance(arguments, dict):
            self._error(req_id, _INVALID_PARAMS, f"invalid tool call: {name!r}")
            return
        try:
            text, failed = self._run_tool(name, arguments), False
        except Exception as exc:  # noqa: BLE001 - the real cause is the tool's error result
            text, failed = str(exc) or type(exc).__name__, True
        self._result(req_id, {"content": [{"type": "text", "text": text}], "isError": failed})

    def _run_tool(self, name: str, arguments: Mapping[str, Any]) -> str:
        if self._session is None or not self._enabled():
            raise RuntimeError("Orchestra tools are not enabled for this session")
        operation = "dispatch"
        if name == STATUS_TOOL:
            operation = arguments.get("action", "")
            if operation not in self._actions:
                raise ValueError(
                    f"unknown action {operation!r}; use one of: {', '.join(self._actions)}"
                )
            arguments = {key: value for key, value in arguments.items() if key != "action"}
        return str(self._session.request(operation, arguments)["text"])

    # -- harness hooks (control socket) --------------------------------------

    def control(self, message: Mapping[str, Any], connection: socket.socket) -> Any:
        """Answer one hook message; an unusable one raises its real cause."""
        operation = message.get("op")
        if operation == "wait_report":
            return self._delivery.wait(connection)
        if operation == "turn_end":
            self._delivery.turn_ended()
            return None
        if operation == "compaction_start":
            self._current().host_event("compaction_start")
            return None
        if operation == "compaction_end":
            self._current().host_event("compaction_end")
            return None
        if operation == "prompt":
            self._bind(message)
            self._prompt(str(message["text"]))
            return None
        if operation == "instructions":
            self._bind(message)
            return self._current().request("orchestrator-instructions", {})["instructions"]
        if operation == "request":
            self._bind(message)
            return self._current().request(message["operation"], message["arguments"])
        if operation == "subcommands":
            return self._subcommands
        raise ValueError(f"unknown control operation {operation!r}")

    def _current(self) -> _Session:
        if self._session is None:
            raise RuntimeError("no Orchestra session is attached")
        return self._session

    def _bind(self, message: Mapping[str, Any]) -> None:
        """Follow the native session: a harness can replace it in-process."""
        native_id = message.get("session_id")
        if not isinstance(native_id, str) or not native_id:
            raise ValueError("a hook must supply its native session_id")
        with self._bind_lock:
            current = self._current()
            replaced = current.parent_session != native_id
            if replaced or "context_ref" in message:
                self._context_ref = str(message.get("context_ref") or "")
            if not replaced:
                return
            self._delivery.reset()
            current.close()
            self._session = _Session(
                self._config, self._jobs, native_id, self._tools_changed, self._native_request
            )
            self._announce(self._delivery.available)
            if self._session.mode != current.mode:
                self._tools_changed()

    def _prompt(self, text: str) -> None:
        """A turn is starting on *text*."""
        session = self._current()
        self._delivery.turn_started()
        self._delivery.observe(text)
        # A turn cannot start during compaction, so an aborted one ends here.
        session.host_event("compaction_end")

    def _announce(self, available: bool) -> None:
        if self._session is not None:
            self._session.host_event("available" if available else "unavailable")

    def _native_request(self, session: _Session, frame: dict[str, Any]) -> None:
        req_id, operation = frame["id"], frame["operation"]
        if operation == "deliver_report":
            self._delivery.deliver(
                frame["arguments"]["text"],
                lambda accepted, error: session.native_result(req_id, accepted, error=error),
            )
        elif operation == NATIVE_CONTEXT_OPERATION and self._context_command:
            threading.Thread(
                target=self._capture_context, args=(session, req_id), daemon=True
            ).start()
        else:
            session.native_result(
                req_id, False, error=f"unsupported native operation: {operation}"
            )

    def _capture_context(self, session: _Session, req_id: Any) -> None:
        try:
            if not self._context_ref:
                raise RuntimeError("the harness has not reported its transcript yet")
            done = subprocess.run(
                [*self._context_command, self._context_ref],
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                timeout=NATIVE_CONTEXT_TIMEOUT / 2, check=False,
            )
            if done.returncode != 0:
                raise RuntimeError(done.stderr.strip() or f"exit status {done.returncode}")
        except Exception as exc:  # noqa: BLE001 - a failed capture is rejected, never invented
            print(f"orchestra: parent context capture failed: {exc}", file=sys.stderr, flush=True)
            session.native_result(req_id, False, error=str(exc))
            return
        session.native_result(req_id, True, text=done.stdout)

    # -- shared --------------------------------------------------------------

    def _enabled(self) -> bool:
        return self._session is not None and self._session.mode == "on"

    def _tools_changed(self) -> None:
        self._write({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def _result(self, req_id: Any, result: Mapping[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(self, req_id: Any, code: int, message: str) -> None:
        self._write(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        )

    def _write(self, message: Mapping[str, Any]) -> None:
        with self._write_lock:
            self._output.write(encode_line(message) + "\n")
            self._output.flush()


def _tool(name: str, info: Mapping[str, Any], *, required: str) -> dict[str, Any]:
    """One MCP tool definition from core's tool metadata."""
    return {
        "name": name,
        "description": info["description"],
        "inputSchema": {
            "type": "object",
            "properties": {
                key: {"type": "integer" if key == "limit" else "string", "description": text}
                for key, text in info["params"].items()
            },
            "required": [required],
            "additionalProperties": False,
        },
    }


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("orchestra")
    except PackageNotFoundError:  # run from a checkout through PYTHONPATH
        return "0"


def run(
    config: OrchestraConfig,
    parent_session_env: str,
    control_dir: str | None = None,
    context_command: Sequence[str] = (),
) -> None:
    """Serve this process's stdio for the session named by *parent_session_env*."""
    server = McpServer(sys.stdout, context_command)
    if not orchestra_can_dispatch():
        server.serve(sys.stdin)
        return
    parent_session = os.environ.get(parent_session_env, "").strip()
    if not parent_session:
        raise ValueError(f"no native session identity: {parent_session_env} is not set")
    jobs = JobQueue(Path(config.runtime.state_dir) / plugin_interface.QUEUE_FILENAME)
    control: ControlSocket | None = None
    try:
        server.attach(config, jobs, parent_session)
        if control_dir:
            control = ControlSocket(
                socket_path(Path(control_dir), os.getppid()), server.control
            )
        server.serve(sys.stdin)
    finally:
        if control is not None:
            control.close()
        jobs.close()
