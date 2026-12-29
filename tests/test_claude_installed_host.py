"""Installed-host check: the real Claude Code engine loads the installed plugin.

Opt-in with ``ORCHESTRA_CLAUDE_INTEGRATION=1``; ``ORCHESTRA_CLAUDE_BIN`` selects
the executable. ``orchestra init claude``, the engine, plugin loading, hooks, idle
wake-up, queue and worker are real. The model is a loopback stub and the Pi executable is a stub,
so no account, credential, or billing is involved. Most tests drive the stream-json
host interface the desktop app uses; one types into the real terminal UI.
"""

from __future__ import annotations

import fcntl
import http.server
import json
import os
import pty
import re
import select
import shutil
import sqlite3
import struct
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from .fixtures.claude_environment import lead_skill, prepared_checkout
from .test_session_execution import _config_dir, _env, _wait_for

pytestmark = pytest.mark.skipif(
    os.environ.get("ORCHESTRA_CLAUDE_INTEGRATION") != "1",
    reason="set ORCHESTRA_CLAUDE_INTEGRATION=1 to run the real Claude Code engine",
)

DISPATCH = "mcp__orchestra__orch_dispatch"
STATUS = "mcp__orchestra__orch_status"


class _Model(http.server.ThreadingHTTPServer):
    """Loopback Messages API: dispatches when asked to, else answers plainly."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[dict[str, Any]] = []
        self.hanging = threading.Event()
        self.released = threading.Event()


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Model

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if not self.path.split("?")[0].endswith("/messages"):
            self.send_error(404)
            return
        self.server.requests.append(body)
        hang = "PLEASE-HANG" in json.dumps(body["messages"][-1]) and body.get("tools")
        if hang and not self.server.hanging.is_set():
            self.server.hanging.set()
            self.server.released.wait(60)
            return
        block: dict[str, Any] = {"type": "text", "text": ""}
        delta: dict[str, Any] = {"type": "text_delta", "text": "ok"}
        stop = "end_turn"
        users = [m for m in body["messages"] if m["role"] == "user"]
        if "PLEASE-DISPATCH" in json.dumps(users[-1]) and body.get("tools"):
            block = {"type": "tool_use", "id": "toolu_1", "name": DISPATCH, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps({"goal": "model goal"})}
            stop = "tool_use"
        elif "PLEASE-SPAWN" in json.dumps(users[-1]) and body.get("tools"):
            block = {"type": "tool_use", "id": "toolu_2", "name": "Agent", "input": {}}
            spawn = {
                "description": "d", "prompt": "CHILD-PROMPT", "subagent_type": "general-purpose",
            }
            delta = {"type": "input_json_delta", "partial_json": json.dumps(spawn)}
            stop = "tool_use"
        message = {
            "id": "m", "type": "message", "role": "assistant", "model": body["model"],
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


def _claude_bin() -> str:
    return os.environ.get("ORCHESTRA_CLAUDE_BIN") or shutil.which("claude") or "claude"


def _installed_environment(tmp_path: Path, model: _Model) -> tuple[dict[str, str], Path]:
    """Run ``orchestra init claude`` for an isolated user; its environment and skill."""
    checkout = prepared_checkout(tmp_path / "checkout")
    config = _config_dir(tmp_path)
    skill = lead_skill(config)
    path = tmp_path / "bin"
    path.mkdir()
    claude = path / "claude"
    claude.write_text(f'#!/bin/sh\nexec "{_claude_bin()}" "$@"\n', encoding="utf-8")
    claude.chmod(0o755)
    env = {
        key: value
        for key, value in _env(config, tmp_path).items()
        if not key.startswith(("CLAUDE", "ANTHROPIC", "ORCHESTRA_DISPATCH", "CMUX"))
    }
    env |= {
        "PATH": f"{path}{os.pathsep}{env['PATH']}",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "home"),
        "CLAUDE_CODE_OAUTH_TOKEN": "loopback-stub",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_port}",
    }
    install = [sys.executable, "-m", "orchestra.install", "claude"]
    result = subprocess.run(
        install, env={**env, "PYTHONPATH": str(checkout / "src")},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return env, skill


class _Claude:
    def __init__(
        self, tmp_path: Path, model: _Model, *flags: str, **extra: str
    ) -> None:
        env, self.skill = _installed_environment(tmp_path, model)
        env |= extra
        self.queue = tmp_path / "state" / "queue.db"
        work = tmp_path / "work"
        work.mkdir()
        self.output = tmp_path / "out.jsonl"
        with self.output.open("w") as out, (tmp_path / "err.txt").open("w") as err:
            self.process = subprocess.Popen(
                [
                    _claude_bin(), "-p", "--verbose", "--input-format", "stream-json",
                    "--output-format", "stream-json", "--allowedTools", DISPATCH, STATUS, *flags,
                ],
                cwd=work, env=env, stdin=subprocess.PIPE, stdout=out, stderr=err, text=True,
            )

    def say(self, text: str) -> None:
        assert self.process.stdin is not None
        message = {"type": "user", "message": {"role": "user", "content": text},
                   "parent_tool_use_id": None}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def interrupt(self) -> None:
        """Press Stop, as a host does."""
        assert self.process.stdin is not None
        request = {"type": "control_request", "request_id": "stop",
                   "request": {"subtype": "interrupt"}}
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()

    def turn(self, text: str) -> None:
        """Say *text* and wait until the engine has finished with it."""
        before = self.shown().count('"type":"result"')
        self.say(text)
        assert _wait_for(
            lambda: self.shown().count('"type":"result"') > before, timeout=20
        ), self.shown()

    def shown(self) -> str:
        return self.output.read_text(encoding="utf-8")


    def close(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            self.process.wait(timeout=15)
        finally:
            self.process.kill()
            self.process.wait()


@pytest.fixture
def model() -> Iterator[_Model]:
    server = _Model()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.released.set()
        server.shutdown()
        server.server_close()


@pytest.fixture
def claude(
    tmp_path: Path, model: _Model, request: pytest.FixtureRequest
) -> Iterator[tuple[_Claude, _Model]]:
    running = _Claude(tmp_path, model, *getattr(request, "param", ()))
    try:
        yield running, model
    finally:
        running.close()


def test_installed_plugin_dispatches_and_wakes_the_idle_session(
    claude: tuple[_Claude, _Model],
) -> None:
    session, model = claude

    def reports() -> list[str]:
        return [text for r in model.requests if "Orchestra report (" in (text := json.dumps(r))]

    session.say("hello")
    assert _wait_for(lambda: '"type":"result"' in session.shown(), timeout=20), session.shown()
    assert len(model.requests) == 1

    # A user command answers without a model turn, then its report starts one.
    session.say("/orch do user goal")
    assert _wait_for(lambda: "Run: " in session.shown(), timeout=20), session.shown()
    assert _wait_for(lambda: len(reports()) == 1, timeout=20), session.shown()
    assert len(model.requests) == 2

    # What the user typed at Orchestra is not a request the model could act on.
    assert "<command-name>/orch" not in json.dumps(model.requests)

    # The model dispatches with its own tool; that report arrives separately.
    session.say("PLEASE-DISPATCH")
    assert _wait_for(
        lambda: any(text.count("Orchestra report (") == 2 for text in reports()), timeout=30
    ), session.shown()
    assert DISPATCH in {tool["name"] for r in model.requests for tool in r["tools"]}

    # /clear replaces the native session inside the same process.
    session.say("/clear")
    session.say("hello again")
    session.say("/orch do after clear")
    assert _wait_for(
        lambda: reports()[-1].count("Orchestra report (") == 1, timeout=30
    ), session.shown()


@pytest.mark.parametrize(
    "claude", [(), ("--exclude-dynamic-system-prompt-sections",)], indirect=True,
    ids=["default-prompt", "shared-prompt"],
)
def test_orchestrator_skill_is_a_system_instruction(claude: tuple[_Claude, _Model]) -> None:
    session, model = claude

    def is_child(body: dict[str, Any]) -> bool:
        return "CHILD-PROMPT" in json.dumps(body["messages"][0])

    def turn(text: str) -> tuple[int, int]:
        """Copies of the skill in the system prompt and messages of *text*'s turn.

        The model is offered Orchestra's tools exactly when it has the skill.
        """
        def sent() -> list[dict[str, Any]]:
            return [
                r for r in model.requests if not is_child(r) and text in json.dumps(r["messages"])
            ]

        session.say(text)
        assert _wait_for(lambda: bool(sent()), timeout=20), session.shown()
        system, messages = (
            json.dumps(sent()[0][key]).count("LEAD-SKILL") for key in ("system", "messages")
        )
        tools = {tool["name"] for tool in sent()[0].get("tools", [])}
        assert tools & {DISPATCH, STATUS} == ({DISPATCH, STATUS} if system else set())
        return system, messages

    assert turn("turn-one") == (1, 0)
    assert turn("turn-two") == (1, 0)

    session.skill.write_text(
        session.skill.read_text(encoding="utf-8") + "EDITED\n", encoding="utf-8"
    )
    assert turn("turn-three") == (1, 0)
    assert "EDITED" in json.dumps(model.requests[-1]["system"])

    assert turn("PLEASE-SPAWN") == (1, 0)
    assert _wait_for(lambda: any(map(is_child, model.requests)), timeout=20), session.shown()
    assert "LEAD-SKILL" not in json.dumps([r for r in model.requests if is_child(r)])

    session.turn("/orch off")
    assert turn("turn-four") == (0, 0)
    assert turn("turn-five") == (0, 0)
    session.turn("/orch on")
    assert turn("turn-six") == (1, 0)

    session.turn("/compact")
    assert _wait_for(lambda: "compact_boundary" in session.shown(), timeout=20), session.shown()
    assert turn("turn-seven") == (1, 0)

    # A cleared session starts in the configured mode, not its predecessor's.
    session.turn("/orch off")
    session.turn("/clear")
    assert turn("turn-eight") == (1, 0)
    assert "were not applied" not in session.shown()


@pytest.mark.parametrize("claude", [("--system-prompt", "custom")], indirect=True)
def test_replaced_system_prompt_reports_missing_instructions(
    claude: tuple[_Claude, _Model],
) -> None:
    session, _ = claude
    session.turn("one")
    assert _wait_for(lambda: "were not applied" in session.shown(), timeout=10), session.shown()


def test_missing_skill_is_reported_in_the_session(claude: tuple[_Claude, _Model]) -> None:
    session, model = claude
    session.skill.unlink()
    session.turn("one")
    session.turn("two")
    assert "were not applied" in session.shown()
    assert "LEAD-SKILL" not in json.dumps(model.requests[-1])


def test_off_cancels_the_sessions_work_and_leaving_does_not(
    tmp_path: Path, model: _Model
) -> None:
    session = _Claude(tmp_path, model, FAKE_PI_DELAY="4")

    def statuses() -> list[str]:
        with sqlite3.connect(session.queue) as db:
            return [row[0] for row in db.execute("SELECT status FROM jobs ORDER BY sequence")]

    try:
        session.turn("one")
        session.turn("/orch do cancelled by off")
        session.turn("/orch off")
        # Core records work it cancelled as failed, naming the request.
        assert statuses() == ["failed"], session.shown()
        assert "cancelled_by_request" in _artifacts(tmp_path, "*.jsonl")
        session.turn("/orch on")
        session.turn("/orch do outlives a cleared session")
        session.turn("/clear")
        session.turn("two")
        session.turn("/orch do outlives a plugin reload")
        assert _wait_for(lambda: statuses()[2] == "running", timeout=10), statuses()
        session.turn("/reload-plugins")
        session.turn("three")
        session.turn("/orch do outlives the process too")
        assert _wait_for(lambda: statuses()[3] == "running", timeout=10), statuses()
    finally:
        session.close()
    assert _wait_for(lambda: statuses()[1:] == ["succeeded"] * 3, timeout=20), statuses()


def test_report_waits_for_the_user_after_an_interrupted_turn(
    tmp_path: Path, claude: tuple[_Claude, _Model],
) -> None:
    session, model = claude

    def reported() -> bool:
        return "Orchestra report (" in json.dumps([r["messages"] for r in model.requests])

    session.turn("one")
    session.say("PLEASE-HANG")
    assert _wait_for(lambda: model.hanging.is_set(), timeout=20), session.shown()
    # Work finishing during a turn is not delivered into it, nor after a Stop.
    session.say("/orch do during the turn")
    session.interrupt()
    assert _wait_for(lambda: "exec done" in _artifacts(tmp_path, "*.output"), timeout=20)
    time.sleep(1)
    assert not reported()
    session.turn("I am back")
    assert _wait_for(reported, timeout=20), session.shown()
    session.turn("/orch status")
    assert "delivery blocked" not in session.shown()


def test_parent_context_is_the_conversation_and_survives_compaction(
    tmp_path: Path, claude: tuple[_Claude, _Model]
) -> None:
    session, _ = claude
    session.turn("PARENT-WORDS")
    session.turn("/orch roles")
    session.turn("/orch do first")
    session.turn("/compact")
    session.turn("AFTER-COMPACTION")
    session.turn("/orch do second")
    context = _artifacts(tmp_path, "*.parent-context")
    assert "user: PARENT-WORDS\nassistant: ok" in context
    assert "user: AFTER-COMPACTION" in context
    assert "<" not in context


def _artifacts(tmp_path: Path, pattern: str) -> str:
    return "\n".join(p.read_text() for p in (tmp_path / "state" / "artifacts").rglob(pattern))


def test_orchestra_subagent_gets_no_controls(tmp_path: Path, model: _Model) -> None:
    session = _Claude(tmp_path, model, ORCHESTRA_DISPATCH_BUDGET="1")
    try:
        session.turn("one")
        session.turn("/orch status")
    finally:
        session.close()
    assert "/orch" not in {f"/{name}" for name in _listed_commands(session)}
    assert not {DISPATCH, STATUS} & {t["name"] for r in model.requests for t in r["tools"]}
    assert "LEAD-SKILL" not in json.dumps(model.requests)
    assert not session.queue.exists()


def _listed_commands(session: _Claude) -> list[str]:
    first = next(
        event for line in session.shown().splitlines()
        if (event := json.loads(line)).get("subtype") == "init"
    )
    return list(first["slash_commands"])


def test_terminal_ui_completes_controls_and_shows_status(tmp_path: Path, model: _Model) -> None:
    env, _ = _installed_environment(tmp_path, model)
    work = (tmp_path / "work").resolve()
    work.mkdir()
    # What a person's first launch would record: onboarding done, folder trusted.
    state = tmp_path / "home" / ".claude.json"
    known = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    known |= {"hasCompletedOnboarding": True, "theme": "dark",
              "projects": {str(work): {"hasTrustDialogAccepted": True}}}
    state.write_text(json.dumps(known), encoding="utf-8")

    terminal, inner = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 140, 0, 0))
    process = subprocess.Popen(
        [_claude_bin(), "--model", "claude-opus-5-6"], cwd=work, env={**env, "TERM": "xterm-256color"},
        stdin=inner, stdout=inner, stderr=inner, start_new_session=True,
    )
    os.close(inner)
    drawn = b""

    def shows(text: str) -> bool:
        nonlocal drawn
        while select.select([terminal], [], [], 0.05)[0]:
            drawn += os.read(terminal, 65536)
        plain = re.sub(rb"\x1b(\[[0-9;?<>=]*[a-zA-Z]|\][^\x07\x1b]*(\x07|\x1b\\))", b"", drawn)
        return text.replace(" ", "").encode() in plain.replace(b" ", b"")

    def type_and_see(keys: str, text: str) -> None:
        nonlocal drawn
        drawn = b""
        for key in keys:
            os.write(terminal, key.encode())
            time.sleep(0.05)
        assert _wait_for(lambda: shows(text), timeout=20), drawn[-3000:]

    try:
        assert _wait_for(lambda: shows("(Orchestra:on)"), timeout=30), drawn[-3000:]
        time.sleep(1)
        type_and_see("/orc", "/orch")
        type_and_see("h st", "stop")
        type_and_see("\t", "status")
        type_and_see("\r", "This session:")
        assert model.requests == []

        # The status line prices the subagent's own tokens at this session's model.
        type_and_see("hello\r", "ok")
        type_and_see("/orch do g\r", "Orchestra report (")
        with sqlite3.connect(tmp_path / "state" / "queue.db") as queue:
            (job,) = queue.execute("SELECT job_id FROM jobs").fetchone()
        session_id = "orchestra-worker-" + job.replace(":", "-")
        used = {"input": 1_500_000, "output": 100_000, "cacheRead": 3_000_000, "cacheWrite": 1_000_000}
        saved = tmp_path / "pi-sessions" / "project" / f"2026_{session_id}.jsonl"
        saved.parent.mkdir()
        saved.write_text(json.dumps({"message": {"usage": used}}) + "\n", encoding="utf-8")
        type_and_see("/orch off\r", "Orchestra: off")
        type_and_see("/orch on\r", "CH75% -$13.600 (Orchestra:on)")
        # The output still shows what was typed, which the conversation does not keep.
        type_and_see("/orch history 3\r", "orchestra: /orch history 3")
    finally:
        process.kill()
        process.wait()
        os.close(terminal)
