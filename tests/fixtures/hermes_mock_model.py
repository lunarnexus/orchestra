"""Test-only loopback OpenAI-compatible model server for the real-Hermes tests.

A controlled stand-in for the single external boundary a real Hermes turn cannot
run without: the model API. Test-only, loopback-only, and it never opens an
outbound connection.

Served surface — the shape proven by the scratch smokes that first ran a real
Hermes turn through an Orchestra dispatch:

* ``GET  */models`` — the OpenAI model list. Matching on the ``/models`` suffix
  covers both ``/v1/models`` (provider probe) and the ``/api/v1/models`` catalog
  request Hermes issues for a custom base URL, which is what the proven run's
  request log recorded.
* ``POST */chat/completions`` — one fixed benign reply, SSE or JSON.

``MOCK_ANSWER`` carries a valid ``Task status: succeeded`` line, so an agent job
served by this mock clears Orchestra's task-status gate instead of being
recorded as ``no valid Task status was returned``. The SSE reply terminates with
``finish_reason: "stop"`` followed by ``[DONE]``, so the turn completes instead
of ending in a truncated stream.

Request evidence: every request appends one line to an in-memory list. A test
reads the evidence to prove the worker made a fresh completion call after its
own start rather than reusing cached state.

Shutdown is bounded: handler threads are daemons with a socket timeout, closing
the server never joins them, and :meth:`MockModelServer.stop` waits at most its
timeout for the serve loop to leave.

In-process form for pytest — the constructor binds the port, so there is no
port-discovery race before the config that names ``base_url`` is written:

    with MockModelServer() as mock:
        ...  # mock.base_url -> the config's model.base_url; mock.evidence() -> requests
        # leaving the block stops serving and closes the port within the stop timeout

Provider selection is explicit, not ambient: :func:`write_hermes_model_config`
writes the disposable test home's ``model:`` section — ``provider: custom``,
the loopback ``base_url``, ``default`` the served model id, and ``api_mode:
chat_completions``, the native transport that calls the ``/chat/completions``
surface served above (SSE stream or JSON body). The served surface matches
that transport, so no stub endpoint beyond the two listed is needed.

No model-registry mirror is served, deliberately: the config written for these
tests points no registry at the mock — ``models_dev.url`` is unset, and model
metadata comes from the prepared Hermes home's warmed ``models_dev_cache.json``.
A registry endpoint would be a path no tested config requests.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self, cast

import yaml

HOST = "127.0.0.1"
MOCK_MODEL = "mock-model"
MOCK_ANSWER = "ORCH HERMES SMOKE MOCK 42\n\nTask status: succeeded"
STOP_TIMEOUT_S = 5.0


class _ModelHandler(BaseHTTPRequestHandler):
    """Answers the two endpoints the runtime calls; every other path is a real 404."""

    # One response per connection: a kept-alive handler thread would outlive its request.
    protocol_version = "HTTP/1.0"
    # A client that connects and never sends cannot pin a handler thread indefinitely.
    timeout = 10.0

    def log_message(self, format: str, *args: object) -> None:
        """Keep the child's stderr free of per-request access logging."""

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
            self.mock.record(f"GET {self.path}")
            self._json(
                {
                    "object": "list",
                    "data": [{"id": MOCK_MODEL, "object": "model", "owned_by": "mock"}],
                }
            )
            return
        self.mock.record(f"GET {self.path} -> 404")
        self._not_found()

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length", 0) or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.mock.record(f"POST {self.path} body=invalid-json")
            self._json(
                {"error": {"message": "mock: body is not JSON", "type": "invalid_request_error"}},
                400,
            )
            return
        request: dict[str, Any] = payload if isinstance(payload, dict) else {}
        stream = bool(request.get("stream"))
        model = str(request.get("model", MOCK_MODEL))
        self.mock.record(
            f"POST {self.path} model={model} stream={stream} "
            f"msgs={len(request.get('messages', []))} tools={len(request.get('tools', []))}"
        )
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self.mock.record(f"POST {self.path} -> 404")
            self._not_found()
            return
        self.mock.record_request(request)
        if stream:
            self._stream(model)
            return
        self._json(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": model,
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
        self.mock.record("json-sent complete")

    def _stream(self, model: str) -> None:
        """One chunk carrying the whole reply, then the terminal reason and [DONE]."""
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        chunk = {
            "id": "chatcmpl-mock",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": MOCK_ANSWER},
                    "finish_reason": "stop",
                }
            ],
        }
        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n")
        self.wfile.flush()
        self.mock.record("stream-sent complete")


class MockModelServer(ThreadingHTTPServer):
    """Loopback mock model API on an ephemeral port with a bounded lifecycle."""

    daemon_threads = True
    # Never join handler threads while closing, so stop() cannot block on a client.
    block_on_close = False

    def __init__(self, port: int = 0) -> None:
        """Bind loopback — an OS-assigned port unless one is named — and call
        :meth:`start` to serve."""
        super().__init__((HOST, port), _ModelHandler)
        self._evidence: list[str] = []
        self._requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        """The bound ephemeral port, known as soon as the constructor returns."""
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        """OpenAI-compatible base URL to hand a tested config as ``model.base_url``."""
        return f"http://{HOST}:{self.port}/v1"

    def start(self) -> Self:
        """Serve in a daemon thread; the constructor already bound and listened."""
        if self._thread is not None:
            raise RuntimeError("mock model server is already serving")
        self._thread = threading.Thread(target=self.serve_forever, name="mock-model", daemon=True)
        self._thread.start()
        return self

    def record(self, line: str) -> None:
        """Append one evidence line in memory."""
        entry = f"{time.time():.3f} {line}"
        with self._lock:
            self._evidence.append(entry)

    def record_request(self, request: dict[str, Any]) -> None:
        with self._lock:
            self._requests.append(request)

    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._requests)

    def evidence(self) -> list[str]:
        """Every request line recorded so far."""
        with self._lock:
            return list(self._evidence)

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


def write_hermes_model_config(
    hermes_home: Path, *, base_url: str, model: str = MOCK_MODEL
) -> None:
    """Select this mock as the Hermes provider in a disposable test home.

    Writes the ``model:`` section of ``<hermes_home>/config.yaml`` — creating
    the file when absent and preserving every other setting — with the native
    keys that pin the route: ``provider: custom`` (any OpenAI-compatible
    endpoint), the loopback ``base_url``, ``default`` the served model id, and
    ``api_mode: chat_completions`` (the transport whose request shape this
    mock serves). Replaces any existing ``model:`` section: the test home is
    disposable and the selection is this mock's.
    """
    config_path = hermes_home / "config.yaml"
    config: dict[str, Any] = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            config = loaded
    config["model"] = {
        "default": model,
        "provider": "custom",
        "base_url": base_url,
        "api_mode": "chat_completions",
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
