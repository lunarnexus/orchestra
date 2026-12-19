"""Test-only loopback OpenAI-compatible model server for the installed-Pi tests.

A controlled stand-in for the single external boundary a real Pi turn cannot run
without: the model API. Test-only, loopback-only, and it never opens an outbound
connection.

Served surface — the shape the installed-Pi journey observes from the host's own
requests:

* ``GET  /v1/models`` — the OpenAI model list (provider probe).
* ``POST /v1/chat/completions`` — SSE when the request asks to stream, JSON
  otherwise. The reply carries a valid ``Task status: succeeded`` line, so a
  subagent served by this mock clears Orchestra's task-status gate instead of
  being recorded as ``no valid Task status was returned``.

Request evidence: every request appends one structured entry (path, model,
stream, tool names, and every message's role with its text) to an in-memory
list. The journey reads the evidence to observe what the host actually sent to
the model — the mode's tool surface and the configured skill in the system
prompt are proven at this boundary, not from the extension's own claims.

Model-native dispatch: :meth:`MockModelServer.arm_tool_call` arms one reply
that calls a tool instead of answering — a standard streamed ``tool_calls``
completion. The arm is single-use, so the follow-up request (which carries the
tool result) settles with text and the journey cannot loop.

Shutdown is bounded: handler threads are daemons with a socket timeout, closing
the server never joins them, and :meth:`MockModelServer.stop` waits at most its
timeout for the serve loop to leave.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self, cast

HOST = "127.0.0.1"
MOCK_MODEL = "pi-installed-mock"
MOCK_ANSWER = "ORCH PI INSTALLED MOCK 42\n\nTask status: succeeded"
STOP_TIMEOUT_S = 5.0


def message_text(content: Any) -> str:
    """One OpenAI message ``content`` cell as plain text, parts included."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return "" if content is None else str(content)


class _ModelHandler(BaseHTTPRequestHandler):
    """Answers the two endpoints Pi calls; every other path is a real 404."""

    # One response per connection: a kept-alive handler thread would outlive its request.
    protocol_version = "HTTP/1.0"
    # A client that connects and never sends cannot pin a handler thread indefinitely.
    timeout = 10.0

    def log_message(self, format: str, *args: object) -> None:
        """Keep the host's stderr free of per-request access logging."""

    @property
    def mock(self) -> MockModelServer:
        return cast("MockModelServer", self.server)

    def _json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _not_found(self) -> None:
        self.send_response(404)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            self.mock.record({"path": self.path, "method": "GET"})
            self._json(
                {
                    "object": "list",
                    "data": [{"id": MOCK_MODEL, "object": "model", "owned_by": "mock"}],
                }
            )
            return
        self.mock.record({"path": self.path, "method": "GET", "status": 404})
        self._not_found()

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", 0) or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.mock.record({"path": self.path, "method": "POST", "body": "invalid-json"})
            self._json(
                {"error": {"message": "mock: body is not JSON", "type": "invalid_request_error"}},
                400,
            )
            return
        request: dict[str, Any] = payload if isinstance(payload, dict) else {}
        messages = request.get("messages")
        message_list = messages if isinstance(messages, list) else []
        entry: dict[str, Any] = {
            "path": self.path,
            "method": "POST",
            "model": request.get("model"),
            "stream": bool(request.get("stream")),
            "tools": sorted(
                str(tool.get("function", {}).get("name", ""))
                for tool in (request.get("tools") or [])
                if isinstance(tool, dict)
            ),
            "roles": [str(message.get("role")) for message in message_list if isinstance(message, dict)],
            "messages": [
                {"role": str(message.get("role")), "text": message_text(message.get("content"))}
                for message in message_list
                if isinstance(message, dict)
            ],
        }
        self.mock.record(entry)
        if not self.path.rstrip("/").endswith("/chat/completions"):
            entry["status"] = 404
            self._not_found()
            return
        last_user = next(
            (m["text"] for m in reversed(entry["messages"]) if m["role"] == "user"), ""
        )
        call = self.mock.take_tool_call(last_user)
        if call is not None:
            if entry["stream"]:
                self._stream_tool_call(str(request.get("model", MOCK_MODEL)), *call)
            else:
                self._json(_tool_call_body(str(request.get("model", MOCK_MODEL)), *call))
            return
        if entry["stream"]:
            self._stream_text(str(request.get("model", MOCK_MODEL)))
            return
        self._json(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": request.get("model", MOCK_MODEL),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": MOCK_ANSWER},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 5, "total_tokens": 6},
            }
        )

    # -- streamed replies ------------------------------------------------------

    def _sse_start(self) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

    @staticmethod
    def _chunk(model: str, delta: dict[str, Any], finish: str | None) -> bytes:
        """One SSE frame; the frame that finishes a reply also carries ``[DONE]``."""
        frame = {
            "id": "chatcmpl-mock",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        raw = b"data: " + json.dumps(frame).encode() + b"\n\n"
        return raw + b"data: [DONE]\n\n" if finish else raw

    def _stream_text(self, model: str) -> None:
        """One chunk carrying the whole reply, then the terminal reason and [DONE]."""
        self._sse_start()
        self.wfile.write(self._chunk(model, {"role": "assistant", "content": MOCK_ANSWER}, "stop"))
        self.wfile.flush()

    def _stream_tool_call(self, model: str, tool: str, arguments: dict[str, Any]) -> None:
        """A standard streamed tool-call completion: header, argument deltas, finish."""
        payload = json.dumps(arguments)
        self._sse_start()
        self.wfile.write(
            self._chunk(
                model,
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-mock-1",
                            "type": "function",
                            "function": {"name": tool, "arguments": ""},
                        }
                    ],
                },
                None,
            )
        )
        self.wfile.write(
            self._chunk(
                model,
                {"tool_calls": [{"index": 0, "function": {"arguments": payload}}]},
                None,
            )
        )
        self.wfile.write(self._chunk(model, {}, "tool_calls"))
        self.wfile.flush()


def _tool_call_body(model: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The non-streamed form of the same tool-call reply."""
    return {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call-mock-1",
                            "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(arguments)},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 5, "total_tokens": 6},
    }


class MockModelServer(ThreadingHTTPServer):
    """Loopback mock model API on an ephemeral port with a bounded lifecycle."""

    daemon_threads = True
    # Never join handler threads while closing, so stop() cannot block on a client.
    block_on_close = False

    def __init__(self, port: int = 0) -> None:
        """Bind loopback — an OS-assigned port unless one is named — and call
        :meth:`start` to serve."""
        super().__init__((HOST, port), _ModelHandler)
        self._evidence: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tool_call: dict[str, Any] | None = None

    @property
    def port(self) -> int:
        """The bound ephemeral port, known as soon as the constructor returns."""
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        """OpenAI-compatible base URL to write into the disposable agent dir."""
        return f"http://{HOST}:{self.port}/v1"

    def start(self) -> Self:
        """Serve in a daemon thread; the constructor already bound and listened."""
        if self._thread is not None:
            raise RuntimeError("mock model server is already serving")
        self._thread = threading.Thread(target=self.serve_forever, name="pi-mock-model", daemon=True)
        self._thread.start()
        return self

    def record(self, entry: dict[str, Any]) -> None:
        """Append one request evidence line in memory."""
        stamped = {"t": time.time(), **entry}
        with self._lock:
            self._evidence.append(stamped)

    def requests(self) -> list[dict[str, Any]]:
        """Every recorded request entry, in arrival order."""
        with self._lock:
            return [dict(entry) for entry in self._evidence]

    def arm_tool_call(self, *, marker: str, tool: str, arguments: dict[str, Any]) -> None:
        """Arm one model-native tool-call reply.

        The next ``/chat/completions`` request whose last user message contains
        ``marker`` answers with a streamed ``tool_calls`` completion for ``tool``
        instead of text. The arm is single-use, so the follow-up request — the
        one carrying the tool result — settles with text.
        """
        with self._lock:
            self._tool_call = {"marker": marker, "tool": tool, "arguments": arguments}

    def take_tool_call(self, last_user_text: str) -> tuple[str, dict[str, Any]] | None:
        """Consume the armed tool call when this request's text carries the marker."""
        with self._lock:
            armed = self._tool_call
            if armed is None or armed["marker"] not in last_user_text:
                return None
            self._tool_call = None
            return str(armed["tool"]), dict(armed["arguments"])

    def stop(self, timeout: float = STOP_TIMEOUT_S) -> None:
        """Stop serving and close the port, waiting at most ``timeout`` seconds."""
        thread = self._thread
        self._thread = None
        if thread is not None:
            self.shutdown()
        self.server_close()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError(f"mock model server did not stop within {timeout}s")

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
