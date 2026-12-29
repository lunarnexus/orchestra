"""Connected MCP tests: a real ``python -m orchestra mcp`` process over stdio.

Real server process, queue and independent worker; only the Pi executable is a
controlled stub. No MCP host is involved, so this is controlled-host coverage.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from orchestra import host_control
from orchestra.dispatch_guard import ORCHESTRA_DISPATCH_BUDGET_ENV
from orchestra.queue import JobQueue

from .fixtures.claude_environment import lead_skill
from .test_session_execution import _config_dir, _env, _queue_status, _wait_for

SESSION = "native-session-1"
SESSION_ENV = "TEST_NATIVE_SESSION"


class _Client:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self._seq = 0

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    def read(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        message: dict[str, Any] = json.loads(self.process.stdout.readline())
        return message

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._seq += 1
        self.send({"id": self._seq, "method": method, "params": params or {}})
        reply = self.read()
        assert reply["id"] == self._seq
        return reply

    def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    def tools(self) -> dict[str, Any]:
        listed = self.request("tools/list")["result"]["tools"]
        return {tool["name"]: tool for tool in listed}


@contextmanager
def _server(
    tmp_path: Path, *options: str, parent_context: bool = False, mode: str = "on",
    skill: bool = False, extra_env: dict[str, str] | None = None,
) -> Iterator[_Client]:
    config = _config_dir(tmp_path)
    for name, old, new in (
        ("agent-catalog.yaml", "parent_context: true", f"parent_context: {str(parent_context).lower()}"),
        ("config.yaml", "default_mode: 'on'", f"default_mode: '{mode}'"),
    ):
        path = config / name
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")
    if skill:
        lead_skill(config)
    env = _env(config, tmp_path)
    env.pop(ORCHESTRA_DISPATCH_BUDGET_ENV, None)
    env.pop("CMUX_WORKSPACE_ID", None)
    env.pop("CMUX_SURFACE_ID", None)
    process = subprocess.Popen(
        [sys.executable, "-m", "orchestra", "mcp", "--parent-session-env", SESSION_ENV, *options],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**env, SESSION_ENV: SESSION, **(extra_env or {})},
    )
    try:
        yield _Client(process)
        assert process.stdin is not None
        process.stdin.close()
        assert process.wait(timeout=20) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        assert process.stdout is not None
        process.stdout.close()


def test_dispatch_through_mcp_runs_to_a_recorded_outcome(tmp_path: Path) -> None:
    db = tmp_path / "state" / "queue.db"
    with _server(tmp_path) as client:
        info = client.request("initialize", {"protocolVersion": "2025-06-18"})["result"]
        assert info["protocolVersion"] == "2025-06-18"
        client.send({"method": "notifications/initialized"})
        assert set(client.tools()) == {"orch_dispatch", "orch_status"}

        text, failed = client.call("orch_dispatch", {"goal": "do it", "taskLabel": "label-x"})
        assert not failed
        assert "label-x" in text

        queue = JobQueue(db)
        try:
            (job,) = queue.snapshot(SESSION).jobs
        finally:
            queue.close()
        assert job.run_id in text
        assert _wait_for(lambda: _queue_status(db, job.run_id) == "succeeded")
        history, failed = client.call("orch_status", {"action": "history", "limit": 1})
        assert not failed
        assert job.run_id in history


def test_execution_survives_the_mcp_connection_closing(tmp_path: Path) -> None:
    db = tmp_path / "state" / "queue.db"
    with _server(tmp_path, extra_env={"FAKE_PI_DELAY": "2"}) as client:
        _, failed = client.call("orch_dispatch", {"goal": "do it"})
        assert not failed
    queue = JobQueue(db)
    try:
        (job,) = queue.snapshot(SESSION).jobs
    finally:
        queue.close()
    assert _wait_for(lambda: _queue_status(db, job.run_id) == "succeeded")


def test_failures_are_tool_errors_with_the_core_cause(tmp_path: Path) -> None:
    with _server(tmp_path, parent_context=True) as client:
        blank, failed = client.call("orch_dispatch", {"goal": " "})
        assert failed
        assert "goal" in blank
        unknown, failed = client.call("orch_status", {"action": "nope"})
        assert failed
        assert "nope" in unknown
        # The role needs native context, which this server alone cannot capture.
        context, failed = client.call("orch_dispatch", {"goal": "do it"})
        assert failed
        assert "get_parent_context" in context
        assert client.request("nope")["error"]["code"] == -32601
        assert client.request("tools/call", {"name": "nope"})["error"]["code"] == -32602


def test_tools_are_withheld_while_mode_is_off(tmp_path: Path) -> None:
    with _server(tmp_path, mode="off") as client:
        assert client.tools() == {}
        _, failed = client.call("orch_dispatch", {"goal": "do it"})
        assert failed


def test_marked_subagent_gets_no_tools_and_no_session(tmp_path: Path) -> None:
    with _server(tmp_path, extra_env={ORCHESTRA_DISPATCH_BUDGET_ENV: "1"}) as client:
        assert client.tools() == {}
        _, failed = client.call("orch_dispatch", {"goal": "do it"})
        assert failed
    assert not (tmp_path / "state" / "queue.db").exists()


def test_missing_session_identity_fails_loudly(tmp_path: Path) -> None:
    config = _config_dir(tmp_path)
    env = _env(config, tmp_path)
    env.pop(ORCHESTRA_DISPATCH_BUDGET_ENV, None)
    result = subprocess.run(
        [sys.executable, "-m", "orchestra", "mcp", "--parent-session-env", SESSION_ENV],
        input="", capture_output=True, text=True, env=env, timeout=20, check=False,
    )
    assert result.returncode == 1
    assert SESSION_ENV in result.stderr


class _Hooks:
    """A harness's hook processes: short connections to the control socket."""

    def __init__(self, control_dir: Path, context: Path) -> None:
        self.path = host_control.socket_path(control_dir, os.getpid())
        self.context = context

    def send(self, op: str, *, session: str = SESSION, **fields: Any) -> socket.socket:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(30)
        connection.connect(str(self.path))
        message = {"op": op, "session_id": session, "context_ref": str(self.context), **fields}
        connection.sendall((json.dumps(message) + "\n").encode())
        return connection

    def ask(self, op: str, **fields: Any) -> dict[str, Any]:
        return self.answer(self.send(op, **fields))

    def answer(self, connection: socket.socket) -> dict[str, Any]:
        with connection, connection.makefile() as reader:
            return dict(json.loads(reader.readline()))

    def request(self, operation: str, session: str = SESSION, **arguments: Any) -> dict[str, Any]:
        return self.ask("request", session=session, operation=operation, arguments=arguments)


@contextmanager
def _hooked_server(tmp_path: Path, *, skill: bool = False) -> Iterator[tuple[_Client, _Hooks]]:
    context = tmp_path / "context.txt"
    context.write_text("PARENT-WORDS\n", encoding="utf-8")
    # AF_UNIX paths are capped at 104 bytes on macOS; pytest's tmp_path is longer.
    with (
        tempfile.TemporaryDirectory(dir="/tmp", prefix="orch-") as control,
        _server(
            tmp_path, "--control-dir", control, "--context-command", "/bin/cat",
            parent_context=True, skill=skill,
        ) as client,
    ):
        client.request("initialize")
        yield client, _Hooks(Path(control), context)


def _jobs(tmp_path: Path, session: str = SESSION) -> Any:
    queue = JobQueue(tmp_path / "state" / "queue.db")
    try:
        return queue.snapshot(session)
    finally:
        queue.close()


def test_hooks_dispatch_with_context_and_confirm_one_report(tmp_path: Path) -> None:
    with _hooked_server(tmp_path) as (_, hooks):
        waiter = hooks.send("wait_report")
        ack = hooks.request("dispatch", goal="build it", taskLabel="tidy")["result"]["text"]
        (job,) = _jobs(tmp_path).jobs
        assert job.run_id in ack
        report = hooks.answer(waiter)["result"]
        assert "exec done" in report
        assert "PARENT-WORDS" in "".join(
            path.read_text() for path in (tmp_path / "state").rglob("*.parent-context")
        )

        # Handing over the report is not acceptance: until the session shows it,
        # core still owes it and delivers nothing further.
        waiter = hooks.send("wait_report")
        hooks.request("dispatch", goal="again")
        assert _wait_for(lambda: len(_jobs(tmp_path).ready_run_ids) == 2)
        waiter.settimeout(1)
        with pytest.raises(TimeoutError):
            waiter.recv(1, socket.MSG_PEEK)
        waiter.settimeout(30)
        hooks.ask("prompt", text=f"<shown>{report}</shown>")
        assert job.run_id not in hooks.answer(waiter)["result"]


def test_report_waits_through_compaction_and_a_dead_waiter(tmp_path: Path) -> None:
    with _hooked_server(tmp_path) as (client, hooks):
        hooks.send("wait_report").close()
        hooks.ask("prompt", text="hi")
        hooks.ask("compaction_start")
        text, failed = client.call("orch_dispatch", {"goal": "do it"})
        assert not failed, text
        waiter = hooks.send("wait_report")
        assert _wait_for(lambda: _jobs(tmp_path).ready, timeout=20)
        waiter.settimeout(1)
        with pytest.raises(TimeoutError):
            waiter.recv(1, socket.MSG_PEEK)
        waiter.settimeout(30)
        # Only one hook waits; another simply ends.
        assert hooks.ask("wait_report") == {"result": None}
        hooks.ask("compaction_end")
        assert "exec done" in hooks.answer(waiter)["result"]


def test_hooks_drive_mode_instructions_and_session_replacement(tmp_path: Path) -> None:
    with _hooked_server(tmp_path, skill=True) as (client, hooks):
        def instructions(session: str = SESSION) -> str:
            return str(hooks.ask("instructions", session=session)["result"])

        given = instructions()
        assert "LEAD-SKILL" in given
        hooks.request("mode", mode="off")
        assert client.read()["method"] == "notifications/tools/list_changed"
        assert client.tools() == {}
        assert instructions() == ""

        # A replaced native session starts in the configured mode and owns only
        # its own work.
        hooks.ask("prompt", session="second", text="hi")
        assert client.read()["method"] == "notifications/tools/list_changed"
        assert set(client.tools()) == {"orch_dispatch", "orch_status"}
        assert instructions("second") == given
        hooks.request("dispatch", session="second", goal="second")
        (job,) = _jobs(tmp_path, "second").jobs
        assert "error" in hooks.request("stop", session="third", runId=job.run_id)
        assert _jobs(tmp_path).jobs == ()


def test_unshown_report_is_a_reported_failure_only_while_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_control, "CONFIRM_SECONDS", 0.5)
    delivery = host_control.ReportDelivery(lambda available: None)
    ours, theirs = socket.socketpair()
    settled: list[tuple[bool, str]] = []
    with ours, theirs:
        thread = threading.Thread(target=delivery.wait, args=(ours,), daemon=True)
        thread.start()
        assert _wait_for(lambda: delivery.available, timeout=5)
        delivery.turn_started()
        delivery.deliver("the report", lambda ok, why: settled.append((ok, why)))
        assert json.loads(theirs.recv(4096))["result"] == "the report"
        time.sleep(1)
        assert settled == []
        delivery.turn_ended()
        assert _wait_for(lambda: bool(settled), timeout=5)
    ((accepted, reason),) = settled
    assert not accepted
    assert reason
