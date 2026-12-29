"""Local control channel between a harness's hook processes and its MCP server.

MCP carries model tools only. A harness reports everything else (user controls,
turn boundaries, compaction) from short-lived hook processes, which reach the
session's MCP server through the Unix socket served here. One connection carries
one newline-framed JSON message and one ``{"result": ...}`` or ``{"error": ...}``
answer.

:class:`ReportDelivery` is the delivery half: a hook process waits on its
connection, is handed core's prepared report, and passes it to its harness. That
hand-off is not acceptance. Only the harness showing the report text back to a
prompt hook confirms it.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

# How long the session may sit idle after a hand-off without showing the report
# before it is reported as not delivered. A running turn never counts.
CONFIRM_SECONDS = 30.0
# Bound on one socket read or write with a local hook process.
_IO_SECONDS = 10.0


def socket_path(control_dir: Path, host_pid: int) -> Path:
    """The socket for the harness process *host_pid*, parent of server and hooks."""
    return control_dir / f"{host_pid}.sock"


class ControlSocket:
    """Accept hook connections and answer each through *handle*."""

    def __init__(
        self, path: Path, handle: Callable[[Mapping[str, Any], socket.socket], Any]
    ) -> None:
        self._path = path
        self._handle = handle
        path.parent.mkdir(parents=True, exist_ok=True)
        # A reloaded server replaces its predecessor's socket for the same host.
        path.unlink(missing_ok=True)
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._listener.bind(str(path))
            path.chmod(0o600)
            self._inode = path.stat().st_ino
            self._listener.listen()
        except OSError as exc:
            self._listener.close()
            raise RuntimeError(f"cannot open the control socket {path}: {exc}") from exc
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._listener.close()
        with suppress(OSError):
            if self._path.stat().st_ino == self._inode:
                self._path.unlink()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return  # closed
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, suppress(OSError):
            connection.settimeout(_IO_SECONDS)
            with connection.makefile("r", encoding="utf-8") as reader:
                line = reader.readline()
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("control message must be a JSON object")  # noqa: TRY004
                answer = {"result": self._handle(message, connection)}
            except Exception as exc:  # noqa: BLE001 - the hook reports the real cause
                answer = {"error": str(exc) or type(exc).__name__}
            _send(connection, answer)


def _send(connection: socket.socket, answer: Mapping[str, Any]) -> None:
    connection.sendall((json.dumps(answer) + "\n").encode("utf-8"))


class _Report:
    def __init__(self, text: str, settle: Callable[[bool, str], None]) -> None:
        self.text = text.strip()
        self.settle = settle
        self.handed_at: float | None = None
        self.settled = threading.Event()


class ReportDelivery:
    """At most one waiting hook process and one report in delivery."""

    def __init__(self, on_available: Callable[[bool], None]) -> None:
        self._on_available = on_available
        self._lock = threading.RLock()
        self._waiter: socket.socket | None = None
        self._report: _Report | None = None
        # When the current idle period began; None while a turn runs.
        self._idle_since: float | None = time.monotonic()

    @property
    def available(self) -> bool:
        with self._lock:
            return self._waiter is not None

    def wait(self, connection: socket.socket) -> None:
        """Hold *connection* until a report is handed to it or it goes away."""
        with self._lock:
            if self._waiter is not None:
                return  # one waiter is enough; this hook simply ends
            self._waiter = connection
            self._hand_off()
        self._on_available(self.available)
        connection.settimeout(None)
        with suppress(OSError):
            connection.recv(1)  # the hook sends nothing more: this is its exit
        with self._lock:
            if self._waiter is not connection:
                return
            self._waiter = None
        self._on_available(False)

    def deliver(self, text: str, settle: Callable[[bool, str], None]) -> None:
        """Hand *text* to the waiting hook, or to the next one that waits."""
        with self._lock:
            self._report = _Report(text, settle)
            self._hand_off()

    def observe(self, prompt: str) -> None:
        """Confirm the report when the harness shows its text in *prompt*."""
        with self._lock:
            report = self._report
            if report is not None and report.handed_at is not None and report.text in prompt:
                self._settle(report, True, "")

    def turn_started(self) -> None:
        with self._lock:
            self._idle_since = None

    def turn_ended(self) -> None:
        with self._lock:
            self._idle_since = time.monotonic()

    def reset(self) -> None:
        """Forget the report of a session this connection no longer serves."""
        with self._lock:
            if self._report is not None:
                self._report.settled.set()
                self._report = None

    def _hand_off(self) -> None:
        report, waiter = self._report, self._waiter
        if report is None or report.handed_at is not None or waiter is None:
            return
        self._waiter = None
        try:
            waiter.settimeout(_IO_SECONDS)
            _send(waiter, {"result": report.text})
        except OSError:
            return  # that hook is gone; the next one to wait gets the report
        report.handed_at = time.monotonic()
        threading.Thread(target=self._expire, args=(report,), daemon=True).start()

    def _expire(self, report: _Report) -> None:
        while not report.settled.wait(CONFIRM_SECONDS / 10):
            with self._lock:
                if self._idle_since is None or report.handed_at is None:
                    continue
                since = max(self._idle_since, report.handed_at)
                if time.monotonic() - since >= CONFIRM_SECONDS:
                    self._settle(
                        report, False, "the harness never showed the report to the session"
                    )

    def _settle(self, report: _Report, accepted: bool, error: str) -> None:
        if report.settled.is_set():
            return
        report.settled.set()
        if self._report is report:
            self._report = None
        report.settle(accepted, error)

