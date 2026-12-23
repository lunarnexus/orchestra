"""Tests for the Hermes host plugin's session-attachment registration.

The tests drive the real ``register(ctx)`` from ``plugins/hermes/host/__init__.py``
against a documented minimal ``PluginContext`` surface (``register_hook``,
``register_command``, and ``inject_message``) and a stub Orchestra core that
speaks the REAL ``__session`` wire frames (``native_request``/``native_result``
and the core's ``dispatch``, ``history``, and ``stop`` operations), with the real
``SessionBridge`` and its real default argv (``python -m orchestra
__session --parent-session <id>``) kept in place. That exercises attachment,
session isolation, native context capture, the ``pre_llm_call`` observer that
confirms a scheduled report was admitted, manual dispatch through ``/orch do``,
the other ``/orch`` subcommands, and delivery acceptance through the host's own
code paths rather than a bespoke host API.

``register`` reads the command surface from core's own ``tool-info`` entry; the
autouse ``_core_command_metadata`` seam supplies that read so no test launches
a core process for it, and
``test_command_metadata_reads_the_core_tool_info_entry`` drives the real read.

Two host-process seams the gateway owns are stubbed to their native answers: the
delivery route bound around a hook delivery (``install_bound_route``) and the
profile scope the open is delivered under (``install_profile_scope``, bound for
every test by the autouse ``_native_profile_scope``). Which Hermes profile a
session's core runs as is read back from the launched core's own environment,
never from what the host decided internally.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import logging
import os
import sys
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

# The bundle's host package is loaded from its bundle path exactly as Hermes
# loads a directory plugin: __init__.py as a package with its own search
# location, so the plugin's relative ``from .bridge import ...`` resolves.
_HOST_DIR = Path(__file__).resolve().parents[1] / "plugins" / "hermes" / "host"
_spec = importlib.util.spec_from_file_location(
    "hermes_host_under_test",
    _HOST_DIR / "__init__.py",
    submodule_search_locations=[str(_HOST_DIR)],
)
assert _spec is not None and _spec.loader is not None
_host = importlib.util.module_from_spec(_spec)
sys.modules["hermes_host_under_test"] = _host
_spec.loader.exec_module(_host)
BridgeError = importlib.import_module("hermes_host_under_test.bridge").BridgeError
# The host module is loaded by path, so ``_host`` is a plain module to mypy
# and ``SessionBridge`` is not a type. Name the class once, from the
# bridge module that defines it, so annotations use the real type.
SessionBridge = cast(type, importlib.import_module(
    "hermes_host_under_test.bridge").SessionBridge)

# The unpatched metadata read, kept for the one test that drives core's real
# ``tool-info`` entry (the autouse seam below replaces the module attribute).
_real_core_tool_info = _host.core_tool_info

# The command metadata core's read returns, supplied to every test by the seam
# so ``register`` launches no core process per test. The names are core's
# ``/orch`` surface, and the real-read test asserts core still answers with
# exactly these, so the seam cannot silently drift from core.
CORE_SUBCOMMANDS = [
    "help", "on", "off", "doctor", "status", "history", "stop", "roles",
    "liveview", "do",
]
# A sentinel standing in for core-owned command wording: what gets registered
# must be what core supplied, never wording the host wrote.
CORE_COMMAND_DESCRIPTION = "core-supplied command description"

# The public ``/orch`` surface this produces: core's names in core's order,
# without the subcommands this host cannot serve, carrying the argument shapes
# this host parses.
ORCH_USAGE = (
    "/orch [help|on|off|doctor|status|history [N]|stop <run-id>|roles"
    "|do [--role ROLE] [--task-label LABEL] <goal>]"
)


@pytest.fixture(autouse=True)
def _core_command_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hand ``register`` the core command metadata without a core process per
    test; the real read is covered by
    ``test_command_metadata_reads_the_core_tool_info_entry``."""
    monkeypatch.setattr(
        _host,
        "core_tool_info",
        lambda: {
            "description": CORE_COMMAND_DESCRIPTION,
            "subcommands": list(CORE_SUBCOMMANDS),
            "dispatch": {"description": "Dispatch work", "params": {"goal": "Goal"}},
            "status": {"description": "Manage work", "params": {"action": "Action"}},
            "actions": ["status"],
        },
    )

# A stub Orchestra core: records its launch argv and every inbound frame to a
# receipt, asks for parent context and pushes a finished report the way the
# real core does, replies to requests (mirroring the core's dispatch and
# history contracts), and notes stdin EOF when the host closes the connection
# (SessionBridge.close).
HOST_STUB_CORE = r"""
import json, os, sys

receipt_path = os.environ["HOST_STUB_RECEIPT"]


def note(entry):
    with open(receipt_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


note({"kind": "argv", "argv": sys.argv[1:],
      "hermes_home": os.environ.get("HERMES_HOME", "")})
mode = "off"

if os.environ.get("HOST_STUB_RUNNING_STATUS"):
    for roles in ({}, {"builder": 1, "verifier": 1}, {"builder": 2}, {"builder": 1}, {}):
        send({"kind": "status", "running_roles": roles, "concurrency_limit": 3})

send({"kind": "native_request", "id": "ctx-1",
      "operation": "get_parent_context", "arguments": {}})
send({"kind": "native_request", "id": "deliver-1", "operation": "deliver_report",
      "arguments": {"text": "ORCHESTRA REPORT BODY",
                    "report": {"run_ids": ["run-1"], "text": "ORCHESTRA REPORT BODY"}}})

for line in sys.stdin:
    try:
        frame = json.loads(line)
    except ValueError:
        continue
    kind = frame.get("kind")
    if kind == "request":
        note({"kind": "frame", "frame": frame})
        operation = frame.get("operation")
        if os.environ.get("HOST_STUB_TEXTLESS"):
            # A core that answers without the readable text field: the host
            # must report the malformed reply, never dump the envelope.
            send({"kind": "reply", "id": frame.get("id"),
                  "result": {"structured": "no text field here"}})
            continue
        if operation == "mode":
            mode = frame["arguments"]["mode"]
            send({"kind": "reply", "id": frame.get("id"), "result": {
                "mode": mode, "text": f"Orchestra: {mode}\n"}})
        elif operation == "initial-mode":
            send({"kind": "reply", "id": frame.get("id"), "result": {"mode": mode}})
        elif operation == "orchestrator-instructions":
            send({"kind": "reply", "id": frame.get("id"), "result": {
                "instructions": "Follow the configured orchestration skill." if mode == "on" else ""}})
        elif operation == "dispatch":
            # The real core's dispatch contract, mirrored: a non-empty goal
            # is required, and acceptance replies with the core-shaped ack.
            goal = (frame.get("arguments") or {}).get("goal")
            if not isinstance(goal, str) or not goal.strip():
                send({"kind": "reply", "id": frame.get("id"),
                      "error": "dispatch requires a non-empty goal"})
            else:
                send({"kind": "reply", "id": frame.get("id"), "result": {
                    "run_id": "run-ack-1", "role": "",
                    "ack": "Dispatched.",
                    "jobs": [{"job_id": "job-ack-1", "sequence": 1, "role": ""}],
                    "session_status": "1 running, 0 pending",
                    "text": "Dispatched.\n\nRun: run-ack-1 \u00b7 Jobs: #1 job-ack-1"
                            "\n\n1 running, 0 pending"}})
        elif operation == "history":
            # The real core's history contract, mirrored: the limit is
            # optional, must be an integer, and must be positive; acceptance
            # answers with the core-rendered readable text beside the
            # structured runs.
            limit = (frame.get("arguments") or {}).get("limit")
            if limit is not None and not isinstance(limit, int):
                send({"kind": "reply", "id": frame.get("id"),
                      "error": "history limit must be an integer"})
            elif isinstance(limit, int) and limit < 1:
                send({"kind": "reply", "id": frame.get("id"),
                      "error": "history limit must be a positive integer"})
            else:
                send({"kind": "reply", "id": frame.get("id"), "result": {
                    "runs": [{"run_id": "run-h-1", "succeeded": 2,
                              "failed": 1, "skipped": 0}],
                    "unresolved": [],
                    "text": "Recent runs:\n  run run-h-1 \u2014 2 succeeded, "
                            "1 failed, 0 skipped\n"}})
        elif operation == "stop":
            # The real core's stop contract, mirrored: the run id argument is
            # ``runId`` and must be a non-empty string, and ownership comes
            # from the core's own queue read, so an unknown or foreign run is
            # the core's real error rather than a success-shaped stop.
            run_id = (frame.get("arguments") or {}).get("runId")
            if not isinstance(run_id, str) or not run_id:
                send({"kind": "reply", "id": frame.get("id"),
                      "error": "stop requires a runId"})
            elif run_id == "run-foreign":
                send({"kind": "reply", "id": frame.get("id"),
                      "error": "run 'run-foreign' is not owned by session "
                               "'stub-parent'"})
            else:
                send({"kind": "reply", "id": frame.get("id"), "result": {
                    "run_id": run_id, "stopped": True, "already_finished": False,
                    "unresolved": [], "text": f"Run {run_id}: stopped.\n"}})
        else:
            send({"kind": "reply", "id": frame.get("id"),
                  "result": {"text": "stub reply to " + str(operation)}})
    else:
        note({"kind": "frame", "frame": frame})
"""


class FakeCtx:
    """The documented PluginContext surface this plugin uses."""

    def __init__(self, *, accept: bool = True) -> None:
        self.hooks: dict[str, list[Callable[..., None]]] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.middleware: dict[str, Callable[..., Any]] = {}
        self.tools: dict[str, Callable[..., Any]] = {}
        self.injected: list[tuple[str, str, str | None]] = []
        self._accept = accept

    def register_hook(self, name: str, callback: Callable[..., None], **kwargs: Any) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def register_tool(self, *, name: str, handler: Callable[..., Any], **kwargs: Any) -> None:
        self.tools[name] = handler

    def register_middleware(self, kind: str, callback: Callable[..., Any]) -> None:
        self.middleware[kind] = callback

    def register_command(
        self, name: str, handler: Callable[..., str], description: str = "",
        args_hint: str = "", **kwargs: Any,
    ) -> None:
        # The real register_command normalizes the name and rejects
        # built-in conflicts; this minimal surface only records the
        # plugin's own registration for the tests to invoke.
        self.commands[name] = {
            "handler": handler, "description": description, "args_hint": args_hint,
        }

    def inject_message(
        self, content: str, role: str = "user", *,
        session_key: str | None = None, origin: Any = None,
    ) -> bool:
        self.injected.append((content, role, session_key))
        return self._accept

    def fire(self, name: str, **payload: Any) -> None:
        for callback in self.hooks.get(name, ()):
            callback(**payload)


def install_stub_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    made: list[tuple[str, Any]],
    *, extra_env: dict[str, str] | None = None,
) -> Callable[[str], Path]:
    """Point the host's bridge construction at a stub core: a fake orchestra
    package stands in for the real ``-m orchestra`` entry so the real default
    argv runs, and each session's core records to its own receipt."""
    pkg = tmp_path / "orchestra"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(HOST_STUB_CORE, encoding="utf-8")
    real_bridge = SessionBridge

    def factory(
        session_id: str, *, injector: Any, context_reader: Any, on_status: Any,
        env: dict[str, str] | None = None,
    ) -> Any:
        # The environment the host pinned for this session is honored as given
        # (it carries the session's Hermes profile home), so a test can read
        # what the launched core really runs with. Only the stub core's own
        # import path and receipt belong to the test, and the stub package must
        # precede the checkout path so ``-m orchestra`` resolves to it.
        session = dict(env or {})
        search = [str(tmp_path), session.get("PYTHONPATH", "")]
        session["PYTHONPATH"] = os.pathsep.join(token for token in search if token)
        session["HOST_STUB_RECEIPT"] = str(tmp_path / f"receipt_{session_id}.jsonl")
        session.update(extra_env or {})
        bridge = real_bridge(
            session_id,
            injector=injector,
            context_reader=context_reader,
            env=session,
            on_status=on_status,
        )
        made.append((session_id, bridge))
        return bridge

    monkeypatch.setattr(_host, "SessionBridge", factory)

    def receipt_for(session_id: str) -> Path:
        return tmp_path / f"receipt_{session_id}.jsonl"

    return receipt_for


def _close_all(made: list[tuple[str, Any]]) -> None:
    for _, bridge in made:
        bridge.close()


def _frames(receipt: Path) -> list[dict[str, Any]]:
    if not receipt.exists():
        return []
    return [
        json.loads(line)
        for line in receipt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _request_frames(receipt: Path) -> list[dict[str, Any]]:
    """The host-to-core request frames the stub core recorded."""
    return [
        entry["frame"] for entry in _frames(receipt)
        if entry.get("kind") == "frame"
        and entry["frame"].get("kind") == "request"
    ]


# The stub core's history acceptance text (mirrors the real core's render).
HISTORY_STUB_TEXT = (
    "Recent runs:\n  run run-h-1 \u2014 2 succeeded, 1 failed, 0 skipped\n"
)

# The stub core's dispatch acknowledgement text (mirrors the real core's ack).
DISPATCH_STUB_TEXT = (
    "Dispatched.\n\nRun: run-ack-1 \u00b7 Jobs: #1 job-ack-1"
    "\n\n1 running, 0 pending"
)


def _wait_native_result(receipt: Path, req_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in _frames(receipt):
            frame = entry.get("frame") or {}
            if (
                entry.get("kind") == "frame"
                and frame.get("kind") == "native_result"
                and frame.get("id") == req_id
            ):
                return frame
        time.sleep(0.05)
    pytest.fail(f"stub core never received native_result {req_id!r}")


def _native_results(receipt: Path, req_id: str) -> list[dict[str, Any]]:
    """Every ``native_result`` already recorded for one request id.

    A delivery has exactly one reply, so an empty list here is the evidence
    that the delivery is still pending (nothing else can answer it until the
    bounded confirmation window closes)."""
    return [
        entry["frame"] for entry in _frames(receipt)
        if entry.get("kind") == "frame"
        and entry["frame"].get("kind") == "native_result"
        and entry["frame"].get("id") == req_id
    ]


def _wait_injected(ctx: FakeCtx, count: int = 1, timeout: float = 5.0) -> None:
    """Wait until the host handed *count* reports to the native injector.

    The injector's answer only SCHEDULES delivery, so an observation fired
    before the injection is recorded can race the bridge arming its receipt.
    The recorded injection is the native fact that the report is armed and
    awaiting admission."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(ctx.injected) >= count:
            return
        time.sleep(0.02)
    pytest.fail(f"the host never scheduled {count} report injection(s)")


def _wait_receipt_entry(receipt: Path, kind: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for entry in _frames(receipt):
            if entry.get("kind") == kind:
                return entry
        time.sleep(0.05)
    pytest.fail(f"stub core never recorded a {kind!r} entry")


def install_bound_route(
    monkeypatch: pytest.MonkeyPatch, route: Callable[[], str], *,
    session_env: Callable[[str], str] | None = None,
) -> None:
    """Stand in for ``gateway.session_context``: ``bound_session_key()``
    returns *route()*, the delivery route the real gateway binds around each
    hook delivery (``scoped_session_key(route)`` around the ``on_session_open``
    hook invocation in ``gateway/session_open.py``).

    *session_env* optionally stands in for ``bound_session_env``. The open
    delivery binds only the route key, so the host must not need any session
    var; a test supplies one to prove a var naming another profile is not
    read."""
    pkg = types.ModuleType("gateway")
    mod = types.ModuleType("gateway.session_context")
    setattr(mod, "bound_session_key", route)  # noqa: B010  # ModuleType has no declared attributes
    if session_env is not None:
        setattr(mod, "bound_session_env", session_env)  # noqa: B010  # ModuleType has no declared attributes
    setattr(pkg, "session_context", mod)  # noqa: B010  # ModuleType has no declared attributes
    monkeypatch.setitem(sys.modules, "gateway", pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", mod)


def install_profile_scope(
    monkeypatch: pytest.MonkeyPatch, home: Callable[[], str | None]
) -> None:
    """Stand in for ``hermes_constants``: the profile scope bound for the
    session being opened names *home()* as its Hermes home, or ``None`` when
    no scope is bound — what Hermes answers outside a scoped activity, because
    the reader never falls through to the process's ``HERMES_HOME``.

    The real gateway opens a session under the owning profile's runtime scope
    (``_profile_runtime_scope(<profile home>)`` in ``gateway/session_open.py``),
    so every delivery this plugin's hooks see is scoped that way."""
    mod = types.ModuleType("hermes_constants")
    setattr(mod, "get_hermes_home_override", home)  # noqa: B010  # ModuleType has no declared attributes
    monkeypatch.setitem(sys.modules, "hermes_constants", mod)


@pytest.fixture(autouse=True)
def _native_profile_scope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Bind one profile home for every test, as the gateway's open delivery
    does. A test needing another answer rebinds it with
    :func:`install_profile_scope` (another profile, or none bound)."""
    home = tmp_path / "hermes-home" / "profiles" / "default"
    home.mkdir(parents=True)
    install_profile_scope(monkeypatch, lambda: str(home))
    return home


def test_register_installs_the_attachment_hooks_and_the_orch_command() -> None:
    # on_session_open attaches; on_session_finalize is the supported session
    # teardown event. on_session_end fires at every turn finalization and must
    # not close the attachment, so it is not a registration here. pre_llm_call
    # is the native message observer that confirms a scheduled report was
    # admitted to its own session. The orchestration surface is ONE native
    # command: dispatch is one of its subcommands, not a second command of its
    # own.
    ctx = FakeCtx()
    _host.register(ctx)
    assert set(ctx.hooks) == {
        "on_session_open", "on_session_finalize", "pre_llm_call",
    }
    assert "on_session_end" not in ctx.hooks
    assert list(ctx.commands) == ["orch"]
    assert callable(ctx.commands["orch"]["handler"])


def test_same_session_mode_applies_guidance_only_to_the_native_system_layer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    made: list[tuple[str, Any]] = []
    install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "native-route")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="native-session", platform="cli")
    messages = [{"role": "system", "content": "Native instructions"},
                {"role": "user", "content": "Hello"}]
    request = {"messages": messages}
    try:
        middleware = ctx.middleware["llm_request"]
        assert middleware(request=request, session_id="native-session") is None
        command = ctx.commands["orch"]["handler"]
        assert command("on", session_id="native-session") == "Orchestra: on\n"
        for _ in range(2):
            result = middleware(request=request, session_id="native-session")
            assert result == {"request": {"messages": [
                {"role": "system", "content": "Native instructions\n\n"
                 "Follow the configured orchestration skill."}, messages[1],
            ]}}
        assert request["messages"][0]["content"] == "Native instructions"
        assert middleware(request=request, session_id="unknown-session") is None
        assert command("off", session_id="native-session") == "Orchestra: off\n"
        assert middleware(request=request, session_id="native-session") is None
    finally:
        _close_all(made)


def test_mode_controls_native_tool_schema_and_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "native-route")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="native-session", platform="cli")
    tools = [{"type": "function", "function": {"name": name}}
             for name in ("orch_dispatch", "orch_status", "unrelated")]
    request = {"tools": tools, "messages": [{"role": "system", "content": "Base"}]}
    try:
        middleware = ctx.middleware["llm_request"]
        command = ctx.commands["orch"]["handler"]
        dispatch = ctx.tools["orch_dispatch"]
        assert middleware(request=request, session_id="native-session")["request"]["tools"] == tools[-1:]
        assert "error" in json.loads(dispatch({"goal": "work"}, session_id="native-session"))
        command("on", session_id="native-session")
        assert middleware(request=request, session_id="native-session")["request"]["tools"] == tools
        assert "error" in json.loads(dispatch({"goal": "work", "session_id": "native-session"},
                                              session_id="different-session"))
        assert json.loads(dispatch({"goal": "work"}, session_id="native-session"))["run_id"] == "run-ack-1"
        command("off", session_id="native-session")
        assert middleware(request=request, session_id="native-session")["request"]["tools"] == tools[-1:]
        assert "error" in json.loads(dispatch({"goal": "work"}, session_id="native-session"))
        assert [frame["arguments"] for frame in _request_frames(receipt_for("native-session"))
                if frame["operation"] == "dispatch"] == [{"goal": "work"}]
    finally:
        _close_all(made)


def test_open_attaches_one_bridge_bound_to_the_native_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-42")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="native-session-42",
             platform="cli", reason="create")
    # A second client opening the same session fires the hook again; the
    # session still has exactly one attachment.
    ctx.fire("on_session_open", session_id="native-session-42",
             platform="cli", reason="resume")
    try:
        assert [sid for sid, _ in made] == ["native-session-42"]
        argv = _wait_receipt_entry(receipt_for("native-session-42"), "argv")["argv"]
        # The trusted native identity is bound from the host-supplied hook
        # payload, never prompt text: it lands verbatim in the core launch.
        assert argv == ["__session", "--parent-session", "native-session-42"]
    finally:
        _close_all(made)


def test_status_updates_one_notice_in_the_originating_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from contextvars import ContextVar

    route: ContextVar[str] = ContextVar("route", default="")
    notices = []

    class Notice:
        ok = True

        def edit(self, text: str) -> dict[str, bool]:
            notices.append(("edit", text))
            return {"ok": True}

    class StatusCtx(FakeCtx):
        def post_message(self, text: str) -> Notice:
            notices.append((route.get(), text))
            return Notice()

    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(
        monkeypatch, tmp_path, made, extra_env={"HOST_STUB_RUNNING_STATUS": "1"},
    )
    install_bound_route(monkeypatch, route.get)
    ctx = StatusCtx()
    _host.register(ctx)
    token = route.set("agent:main:local:dm:chat-status")
    try:
        ctx.fire("on_session_open", session_id="status-session")
    finally:
        route.reset(token)
    try:
        # The same reader handles this request after all status frames.
        _wait_native_result(receipt_for("status-session"), "ctx-1")
        assert notices == [
            ("agent:main:local:dm:chat-status", "2/3 dispatches running"),
            ("edit", "1/3 dispatches running"),
            ("edit", "0/3 dispatches running"),
        ]
    finally:
        _close_all(made)


def test_sessions_attach_isolated_and_finalize_closes_only_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    routes = iter(["agent:main:local:dm:chat-a", "agent:main:local:dm:chat-b"])
    install_bound_route(monkeypatch, lambda: next(routes))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="session-a", platform="cli", reason="create")
    ctx.fire("on_session_open", session_id="session-b", platform="tui", reason="create")
    try:
        assert [sid for sid, _ in made] == ["session-a", "session-b"]
        # Both sessions captured context and had their report scheduled in
        # their own session: each delivery is keyed on that session's own
        # bound route, so two sessions cannot share delivery.
        for sid in ("session-a", "session-b"):
            _wait_native_result(receipt_for(sid), "ctx-1")
        _wait_injected(ctx, 2)
        assert sorted(ctx.injected) == [
            ("ORCHESTRA REPORT BODY", "user", "agent:main:local:dm:chat-a"),
            ("ORCHESTRA REPORT BODY", "user", "agent:main:local:dm:chat-b"),
        ]
        # Scheduling is not admission. Session A showing the report text is an
        # observation of session A alone, so it confirms A's delivery and
        # leaves B's pending: the observer forwards only to the bridge of the
        # session the hook names.
        ctx.fire("pre_llm_call", session_id="session-a",
                 user_message="ORCHESTRA REPORT BODY", platform="cli")
        _wait_native_result(receipt_for("session-a"), "deliver-1")
        assert _native_results(receipt_for("session-b"), "deliver-1") == []
        # B's own admission confirms B's own delivery.
        ctx.fire("pre_llm_call", session_id="session-b",
                 user_message="ORCHESTRA REPORT BODY", platform="tui")
        _wait_native_result(receipt_for("session-b"), "deliver-1")
        # A turn finalization is not a session shutdown: the attachment
        # stays open across it.
        ctx.fire("on_session_end", session_id="session-a", completed=True,
                 interrupted=False)
        assert made[0][1].request("status") == {"text": "stub reply to status"}
        # Finalize closes only the finalized session's attachment.
        ctx.fire("on_session_finalize", session_id="session-a", platform="cli")
        with pytest.raises(BridgeError, match="closed"):
            made[0][1].request("status")
        assert made[1][1].request("status") == {"text": "stub reply to status"}
        # A finalized session is no longer observable: its bridge is gone, so a
        # late observation for it reaches nothing and cannot disturb the
        # session still attached.
        ctx.fire("pre_llm_call", session_id="session-a",
                 user_message="ORCHESTRA REPORT BODY", platform="cli")
        assert made[1][1].request("status") == {"text": "stub reply to status"}
        # Finalizing an unknown session changes nothing.
        ctx.fire("on_session_finalize", session_id="session-unknown", platform="cli")
        assert made[1][1].request("status") == {"text": "stub reply to status"}
        # An id-less shutdown closes every remaining attachment, so a shutdown
        # without ids cannot orphan a core process.
        ctx.fire("on_session_finalize", platform="cli")
        for _, bridge in made:
            with pytest.raises(BridgeError, match="closed"):
                bridge.request("status")
    finally:
        _close_all(made)


def test_marked_orchestra_child_does_not_attach(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The core-owned no-nesting rule (orchestra.dispatch_guard): a marked
    # Orchestra subagent starts no parent core connection.
    monkeypatch.setenv("ORCHESTRA_DISPATCH_BUDGET", "1")
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    # A valid route is bound: the refusal must come from the marked-child
    # rule, not from a missing route.
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-worker")
    # A marked child reads no core metadata either: a launched subagent starts
    # no core process, not even for a command surface it will not show.
    metadata_reads: list[dict[str, Any]] = []
    def counting_metadata_read() -> dict[str, Any]:
        metadata_reads.append({})
        return {
            "description": CORE_COMMAND_DESCRIPTION,
            "subcommands": list(CORE_SUBCOMMANDS),
        }

    monkeypatch.setattr(_host, "core_tool_info", counting_metadata_read)
    ctx = FakeCtx()
    _host.register(ctx)
    # The gate is a registration decision: nothing at all was installed to
    # attach a session, so a marked child cannot end up half-registered.
    assert ctx.hooks == {}
    assert ctx.tools == {}
    assert ctx.middleware == {}
    ctx.fire("on_session_open", session_id="worker-session", platform="cli",
             reason="create")
    assert made == []
    assert not receipt_for("worker-session").exists()
    # A marked child also exposes no orchestration command: the same
    # core-owned rule gates both surfaces.
    assert ctx.commands == {}
    assert metadata_reads == []


def test_an_unusable_core_guard_registers_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The no-nesting rule is read from the core this bundle resolves, so an
    # unusable resolution fails closed. It is read at registration, before any
    # hook, model tool, middleware, or command exists: the host that cannot
    # know its own rule attaches nothing and serves nothing, and the real cause
    # goes to the log.
    def unusable_guard() -> Any:
        raise BridgeError("no Orchestra core package at /unusable/src")

    monkeypatch.setattr(_host, "_core_dispatch_guard", unusable_guard)
    metadata_reads: list[dict[str, Any]] = []
    def counting_metadata_read() -> dict[str, Any]:
        metadata_reads.append({})
        return {
            "description": CORE_COMMAND_DESCRIPTION,
            "subcommands": list(CORE_SUBCOMMANDS),
        }

    monkeypatch.setattr(_host, "core_tool_info", counting_metadata_read)
    ctx = FakeCtx()
    with caplog.at_level(logging.WARNING, logger=_host.__name__):
        _host.register(ctx)
    assert ctx.hooks == {}
    assert ctx.tools == {}
    assert ctx.middleware == {}
    assert ctx.commands == {}
    # No core process is started for a surface this host will not show.
    assert metadata_reads == []
    assert any("/unusable/src" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("accept", [True, False])
def test_report_acceptance_is_relayed_from_the_session_bound_injector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, accept: bool
) -> None:
    # The bridge relays what really happened to the report: a scheduled
    # delivery is accepted only when the native session is observed showing
    # exactly that text, and a refused schedule stays refused however the
    # session behaves afterwards.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-7")
    ctx = FakeCtx(accept=accept)
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="native-session-7", platform="cli",
             reason="create")
    try:
        receipt = receipt_for("native-session-7")
        if accept:
            # A message that is not the armed report text confirms nothing, so
            # the delivery is still pending right up to the matching
            # observation: acceptance is the exact-text match, not any message.
            _wait_injected(ctx)
            ctx.fire("pre_llm_call", session_id="native-session-7",
                     user_message="something else the session showed",
                     platform="cli")
            assert _native_results(receipt, "deliver-1") == []
            ctx.fire("pre_llm_call", session_id="native-session-7",
                     user_message="ORCHESTRA REPORT BODY", platform="cli")
        frame = _wait_native_result(receipt, "deliver-1")
        assert frame["accepted"] is accept
        assert ctx.injected == [
            ("ORCHESTRA REPORT BODY", "user", "agent:main:local:dm:chat-7")
        ]
        if not accept:
            # The injector refused, so the receipt is already settled with the
            # real answer: the session showing the text afterwards cannot turn
            # a refusal into an acceptance, and only the one reply travels.
            ctx.fire("pre_llm_call", session_id="native-session-7",
                     user_message="ORCHESTRA REPORT BODY", platform="cli")
            assert len(_native_results(receipt, "deliver-1")) == 1
    finally:
        _close_all(made)


def test_parent_context_capture_reads_the_bound_session_natively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _native_profile_scope: Path
) -> None:
    # The context reader uses Hermes' native storage interface for the bound
    # session and keeps only user/assistant text: no system instructions, no
    # tool payloads; multimodal content contributes its text parts. The read
    # happens on the bridge's reader thread, where Hermes' context-local
    # profile scope is not bound, so the store it opens must be the profile
    # home captured at the session open — never a scope looked up at read time.
    asked: list[str] = []
    opened: list[Any] = []
    # What a scope lookup made on the reader thread answers with: this process's
    # own launch home. On a multiplexed gateway that is the wrong session store.
    launch_home = tmp_path / "hermes-home" / "profiles" / "launch-profile"
    launch_home.mkdir(parents=True)

    class _Messages:
        def read_conversation(self, session_id: str, request: Any = None) -> list[Any]:
            asked.append(session_id)
            return [
                types.SimpleNamespace(role="system", content="You are a terse agent."),
                types.SimpleNamespace(role="user", content="build the widget"),
                types.SimpleNamespace(role="assistant", content="I will inspect the source"),
                types.SimpleNamespace(role="user", content=[
                    {"type": "text", "text": "also mind the tests"},
                    {"type": "image", "text": None},
                ]),
                types.SimpleNamespace(role="tool", content="tool payload",
                                      tool_call_id="call-1"),
            ]

    class _Store:
        messages = _Messages()

    @contextlib.contextmanager
    def _open_persistence_reader(target: Any, **kwargs: Any) -> Iterator[Any]:
        opened.append(target)
        yield _Store()

    fake = types.ModuleType("persistence_assembly")
    setattr(fake, "open_persistence_reader", _open_persistence_reader)  # noqa: B010  # ModuleType has no declared attributes
    setattr(fake, "profile_scope", lambda profile=None, **kwargs: types.SimpleNamespace(profile_dir=str(launch_home)))  # noqa: B010
    monkeypatch.setitem(sys.modules, "persistence_assembly", fake)

    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-9")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="native-session-9", platform="cli",
             reason="create")
    try:
        frame = _wait_native_result(receipt_for("native-session-9"), "ctx-1")
        assert frame["accepted"] is True
        assert frame["data"] == {"text": (
            "user: build the widget\n"
            "assistant: I will inspect the source\n"
            "user: also mind the tests\n"
        )}
        # The bound session was read, and only because core requested it.
        assert asked == ["native-session-9"]
        # The read ran against the profile home the open was delivered under,
        # not the launch home a scope lookup on the reader thread resolves to.
        assert opened == [_native_profile_scope]
        assert opened != [launch_home]
    finally:
        _close_all(made)


def test_open_without_a_bound_route_refuses_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # bound_session_key() is "" when the gateway bound no route around the
    # hook delivery: the attachment is refused (no core process, no invented
    # fallback key) instead of guessing a delivery target.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="routeless-session", platform="cli",
             reason="create")
    assert made == []
    assert ctx.injected == []
    assert not receipt_for("routeless-session").exists()


def _launched_hermes_home(receipt: Path) -> str:
    """The ``HERMES_HOME`` the launched core actually runs with, reported by the
    stub core from its own environment."""
    return cast(str, _wait_receipt_entry(receipt, "argv")["hermes_home"])


def test_attached_core_runs_as_the_session_profile_not_the_host_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A gateway launched as one profile serving another profile's session: the
    # host resolves the profile from the scope Hermes delivers this hook under,
    # so the core it launches runs as the session's profile. This is the leak
    # the gate closes -- the host process's own HERMES_HOME is its LAUNCH
    # profile, and a core that inherited it would run this session's jobs
    # against another provider, model default and session store.
    tori = tmp_path / "hermes-home" / "profiles" / "tori"
    tori.mkdir(parents=True)
    # The host process's own home really exists, so an ambient fallback would
    # be accepted: only the native binding can select ``tori``.
    launch_home = tmp_path / "hermes-home" / "profiles" / "launch-profile"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-tori")
    install_profile_scope(monkeypatch, lambda: str(tori))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="tori-session", platform="cli",
             reason="create")
    try:
        assert [sid for sid, _ in made] == ["tori-session"]
        assert _launched_hermes_home(receipt_for("tori-session")) == str(tori)
    finally:
        _close_all(made)


def test_open_without_a_bound_profile_scope_refuses_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No profile scope bound (the reader answers None rather than the
    # process's own home), and this process does carry a HERMES_HOME: the
    # attachment is refused with nothing launched, so no job can start under a
    # profile nobody selected for it.
    launch_home = tmp_path / "hermes-home" / "profiles" / "launch-profile"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-unbound")
    install_profile_scope(monkeypatch, lambda: None)
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="unbound-session", platform="cli",
             reason="create")
    assert made == []
    assert ctx.injected == []
    assert not receipt_for("unbound-session").exists()


def test_open_refuses_a_profile_scope_naming_a_home_that_is_not_a_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A scope naming a path that is not a directory is no usable profile: the
    # attachment is refused before any core is launched.
    missing = tmp_path / "hermes-home" / "profiles" / "never-created"
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-ghost")
    install_profile_scope(monkeypatch, lambda: str(missing))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="ghost-session", platform="cli",
             reason="create")
    assert made == []
    assert not receipt_for("ghost-session").exists()


def test_profile_comes_from_the_bound_scope_and_never_a_session_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The per-turn session var and Hermes' profile-name resolver both name a
    # DIFFERENT profile here. The open delivery binds neither (it binds the
    # route key alone), and either one would name another profile's home, so
    # the profile the core runs as must be the bound scope's -- proving the
    # host reads the scope Hermes scopes this hook with rather than a
    # per-turn var or a name it composes into a path itself.
    tori = tmp_path / "hermes-home" / "profiles" / "tori"
    tori.mkdir(parents=True)
    decoy = tmp_path / "decoy-profile-home"
    decoy.mkdir()
    hermes_cli = types.ModuleType("hermes_cli")
    profiles = types.ModuleType("hermes_cli.profiles")
    setattr(profiles, "get_profile_dir", lambda name: decoy)  # noqa: B010  # ModuleType has no declared attributes
    setattr(hermes_cli, "profiles", profiles)  # noqa: B010  # ModuleType has no declared attributes
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.profiles", profiles)
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(
        monkeypatch,
        lambda: "agent:main:local:dm:chat-tori",
        session_env=lambda name: "decoy",
    )
    install_profile_scope(monkeypatch, lambda: str(tori))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="scoped-session", platform="cli",
             reason="create")
    try:
        assert _launched_hermes_home(receipt_for("scoped-session")) == str(tori)
    finally:
        _close_all(made)


def test_report_delivery_targets_the_bound_route_not_the_session_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _native_profile_scope: Path
) -> None:
    # The gateway binds a delivery route around the hook (the session's
    # live.route), which can differ from the hook's session_id. Report
    # delivery injects on the exact bound route — the key the host's injector
    # admits — while the bridge's scope label (the core launch identity) and
    # the history read keep the host-assigned session id.
    asked: list[str] = []
    opened: list[Any] = []

    class _Messages:
        def read_conversation(self, session_id: str, request: Any = None) -> list[Any]:
            asked.append(session_id)
            return [types.SimpleNamespace(role="user", content="build the widget")]

    class _Store:
        messages = _Messages()

    @contextlib.contextmanager
    def _open_persistence_reader(target: Any, **kwargs: Any) -> Iterator[Any]:
        opened.append(target)
        yield _Store()

    fake = types.ModuleType("persistence_assembly")
    setattr(fake, "open_persistence_reader", _open_persistence_reader)  # noqa: B010  # ModuleType has no declared attributes
    setattr(fake, "profile_scope", lambda profile=None, **kwargs: types.SimpleNamespace(profile_dir="/fake/home"))  # noqa: B010
    monkeypatch.setitem(sys.modules, "persistence_assembly", fake)

    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-77")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="sid-77-differs-from-route",
             platform="cli", reason="create")
    try:
        # Delivery targets the exact bound route, not the session id.
        receipt = receipt_for("sid-77-differs-from-route")
        _wait_injected(ctx)
        # The route is a delivery key, not a native session id: an observation
        # naming it belongs to no attachment, so it confirms nothing. Admission
        # is observed under the host-assigned session id the open hook carried.
        ctx.fire("pre_llm_call", session_id="agent:main:local:dm:chat-77",
                 user_message="ORCHESTRA REPORT BODY", platform="cli")
        assert _native_results(receipt, "deliver-1") == []
        ctx.fire("pre_llm_call", session_id="sid-77-differs-from-route",
                 user_message="ORCHESTRA REPORT BODY", platform="cli")
        _wait_native_result(receipt, "deliver-1")
        assert ctx.injected == [
            ("ORCHESTRA REPORT BODY", "user", "agent:main:local:dm:chat-77")
        ]
        # The bridge's scope label stays the host-assigned session id.
        argv = _wait_receipt_entry(
            receipt_for("sid-77-differs-from-route"), "argv")["argv"]
        assert argv == ["__session", "--parent-session", "sid-77-differs-from-route"]
        # The history read keeps the session id, separate from the route, and
        # reads that id from the session's own bound profile home.
        assert asked == ["sid-77-differs-from-route"]
        assert opened == [_native_profile_scope]
    finally:
        _close_all(made)


def test_pre_llm_call_observer_answers_natively_and_forwards_only_its_two_strings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # ``pre_llm_call`` may inject context or veto the turn; this observer does
    # neither, because confirming admission only needs to see the message. The
    # hook's own two strings are all that reaches the bridge, unchanged, so an
    # exact copy of the armed report text is what settles the delivery, and a
    # session with no bridge to observe forwards nothing.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-obs")
    ctx = FakeCtx()
    _host.register(ctx)
    observer = ctx.hooks["pre_llm_call"][0]
    # An unattached session has no attachment to observe, and the answer is
    # Hermes' no-op rather than injected context or a veto.
    assert observer(
        session_id="never-attached", user_message="ORCHESTRA REPORT BODY",
        conversation_history=[], is_first_turn=True, model="gpt-4", platform="cli",
    ) is None
    assert made == []
    ctx.fire("on_session_open", session_id="observer-session", platform="cli",
             reason="create")
    try:
        _wait_injected(ctx)
        bridge = made[0][1]
        observed: list[dict[str, Any]] = []
        real_observe = bridge.observe_native_message
        def recording_observe(**kwargs: Any) -> Any:
            observed.append(kwargs)
            return real_observe(**kwargs)

        monkeypatch.setattr(bridge, "observe_native_message", recording_observe)
        turn = {
            "session_id": "observer-session",
            "user_message": "ORCHESTRA REPORT BODY",
            "conversation_history": [{"role": "user", "content": "keep me"}],
            "is_first_turn": False, "model": "gpt-4", "platform": "cli",
        }
        assert observer(**turn) is None
        # Exactly the native session id and the original message cross, under
        # the bridge's own names and with no third argument: the host keeps no
        # delivery state and rewrites nothing on the way through.
        assert observed == [
            {"session_id": "observer-session", "text": "ORCHESTRA REPORT BODY"}
        ]
        # The observed turn is still what Hermes passed in: the prompt and
        # history the observer watched are untouched.
        assert turn == {
            "session_id": "observer-session",
            "user_message": "ORCHESTRA REPORT BODY",
            "conversation_history": [{"role": "user", "content": "keep me"}],
            "is_first_turn": False, "model": "gpt-4", "platform": "cli",
        }
        # The hook can carry multimodal message content, which is no message
        # text: a payload that is not two strings forwards nothing.
        assert observer(session_id="observer-session",
                        user_message=[{"type": "text", "text": "ORCHESTRA REPORT BODY"}],
                        platform="cli") is None
        assert len(observed) == 1
        # The verbatim observation is what admitted the report.
        assert _wait_native_result(
            receipt_for("observer-session"), "deliver-1"
        )["accepted"] is True
    finally:
        _close_all(made)


def test_orch_do_returns_the_core_ack_for_its_originating_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The native dispatch subcommand sends the assignment to the ORIGINATING
    # session's attached core as one dispatch request and returns the core's
    # acknowledgement; a sibling session's attachment is untouched. The
    # originating identity is the native command context's session_id, and the
    # goal is the subcommand's argument text — no plugin-side parsing.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    routes = iter(["agent:main:local:dm:chat-d1", "agent:main:local:dm:chat-d2"])
    install_bound_route(monkeypatch, lambda: next(routes))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="dispatch-a", platform="cli",
             reason="create")
    ctx.fire("on_session_open", session_id="dispatch-b", platform="tui",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler("do build the widget", session_id="dispatch-a")
        assert result == (
            "Dispatched.\n\nRun: run-ack-1 \u00b7 Jobs: #1 job-ack-1"
            "\n\n1 running, 0 pending"
        )
        # The assignment crossed to the originating session's core as the
        # core's dispatch operation, with the subcommand's argument text as the
        # goal.
        requests = [
            entry["frame"] for entry in _frames(receipt_for("dispatch-a"))
            if entry.get("kind") == "frame"
            and entry["frame"].get("kind") == "request"
            and entry["frame"].get("operation") == "dispatch"
        ]
        assert [frame["arguments"] for frame in requests] == [
            {"goal": "build the widget"}
        ]
        # The sibling session received no dispatch request.
        sibling_requests = [
            entry for entry in _frames(receipt_for("dispatch-b"))
            if entry.get("kind") == "frame"
            and entry["frame"].get("kind") == "request"
        ]
        assert sibling_requests == []
    finally:
        _close_all(made)


def test_orch_do_rejects_without_an_attached_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A session with no attached core gets the real refusal, not an
    # acknowledgement-shaped reply; no core process starts for the command.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-x")
    ctx = FakeCtx()
    _host.register(ctx)
    handler = ctx.commands["orch"]["handler"]
    result = handler("do build the widget", session_id="never-attached")
    assert "No Orchestra core is attached" in result
    assert made == []
    assert not receipt_for("never-attached").exists()


def test_orch_do_relays_the_core_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A core rejection reaches the user as the real failure, not an
    # acknowledgement suggesting work was accepted.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-e")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="relay-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        # Blank assignment text: the goal still crosses because core owns its
        # validity, and core's own rejection is what the user reads.
        result = handler("do", session_id="relay-session")
        assert "dispatch requires a non-empty goal" in result
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("relay-session"))] == [
            ("dispatch", {"goal": ""})
        ]
    finally:
        _close_all(made)


def test_orch_do_passes_role_and_task_label_options_to_the_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Two of the core's optional dispatch fields are exposed as command
    # options under the repository's existing names and cross as the core's
    # own payload keys; the remaining text is the goal and the acknowledgement
    # is still the core's.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-opt")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="option-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler(
            "do --role planner --task-label widget build the widget",
            session_id="option-session",
        )
        assert result == DISPATCH_STUB_TEXT
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("option-session"))] == [
            ("dispatch", {"goal": "build the widget", "role": "planner",
                          "taskLabel": "widget"})
        ]
    finally:
        _close_all(made)


@pytest.mark.parametrize(
    "raw_args, expected",
    [
        # Option words inside the assignment are assignment text: parsing stops
        # where the goal opens, so nothing is re-read as an option and no word
        # vanishes from the goal.
        (
            "do fix the --role flag --task-label bug in auth",
            {"goal": "fix the --role flag --task-label bug in auth"},
        ),
        # A leading option is command syntax, and the goal after it crosses
        # exactly as typed — its spacing and a later option word included, not
        # rejoined or normalized.
        (
            "do --role planner build   the    widget --role decoy",
            {"goal": "build   the    widget --role decoy", "role": "planner"},
        ),
        # An option name with no value after it is goal text too.
        (
            "do build the widget --task-label",
            {"goal": "build the widget --task-label"},
        ),
    ],
)
def test_orch_do_keeps_the_assignment_verbatim_once_the_goal_opens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_args: str,
    expected: dict[str, Any],
) -> None:
    # The command's options are syntax only at the start of the text; from the
    # first goal token on, everything is data the core validates.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-verbatim")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="verbatim-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        assert handler(raw_args, session_id="verbatim-session") == DISPATCH_STUB_TEXT
        assert [frame["arguments"] for frame in
                _request_frames(receipt_for("verbatim-session"))
                if frame["operation"] == "dispatch"] == [expected]
    finally:
        _close_all(made)


@pytest.mark.parametrize(
    "raw_args, operation, expected_text",
    [
        # Bare /orch is the spec's help form.
        ("", "help", "stub reply to help"),
        ("help", "help", "stub reply to help"),
        ("doctor", "doctor", "stub reply to doctor"),
        ("status", "status", "stub reply to status"),
        ("history", "history", HISTORY_STUB_TEXT),
        ("roles", "roles", "stub reply to roles"),
    ],
)
def test_control_command_routes_read_only_controls_to_the_originating_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_args: str, operation: str,
    expected_text: str,
) -> None:
    # Each read-only control is one request to the ORIGINATING session's
    # attached core under the core's own operation name, and the handler
    # returns the core's readable text as-is — never a JSON envelope. The
    # originating identity is the native command context's session_id; the
    # sibling session's attachment receives no control request.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    routes = iter(["agent:main:local:dm:chat-c1", "agent:main:local:dm:chat-c2"])
    install_bound_route(monkeypatch, lambda: next(routes))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="control-a", platform="cli",
             reason="create")
    ctx.fire("on_session_open", session_id="control-b", platform="tui",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler(raw_args, session_id="control-a")
        assert result == expected_text
        # No limit key for a limit-less history: core's own default applies.
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("control-a"))] == [(operation, {})]
        assert _request_frames(receipt_for("control-b")) == []
    finally:
        _close_all(made)


def test_control_command_history_passes_its_optional_limit_as_an_integer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # /orch history N parses the limit token at the syntax boundary into the
    # core's integer argument; the core renders the readable history text.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-h1")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="history-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler("history 5", session_id="history-session")
        assert result == HISTORY_STUB_TEXT
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("history-session"))] == [
            ("history", {"limit": 5})
        ]
    finally:
        _close_all(made)


@pytest.mark.parametrize(
    "raw_args, core_error",
    [
        ("history abc", "history limit must be an integer"),
        ("history 0", "history limit must be a positive integer"),
    ],
)
def test_control_command_history_relays_the_core_limit_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_args: str, core_error: str
) -> None:
    # The limit VALUE verdict is core-owned: a non-integer token reaches the
    # core as typed and a non-positive integer as an integer, and the core's
    # real rejection is relayed readably — never a success-shaped list.
    made: list[tuple[str, Any]] = []
    install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-l1")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="limit-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler(raw_args, session_id="limit-session")
        assert core_error in result
        assert "Orchestra history failed" in result
    finally:
        _close_all(made)


def test_control_command_stop_routes_its_typed_run_id_to_the_originating_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # /orch stop <run-id> is one stop request to the ORIGINATING session's
    # attached core with the run id relayed as typed under the core's own
    # argument name, and the core's readable outcome is returned as-is. The
    # sibling session's attachment receives no request.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    routes = iter(["agent:main:local:dm:chat-s1", "agent:main:local:dm:chat-s2"])
    install_bound_route(monkeypatch, lambda: next(routes))
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="stop-a", platform="cli", reason="create")
    ctx.fire("on_session_open", session_id="stop-b", platform="tui", reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        assert handler("stop run-9", session_id="stop-a") == "Run run-9: stopped.\n"
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("stop-a"))] == [
            ("stop", {"runId": "run-9"})
        ]
        assert _request_frames(receipt_for("stop-b")) == []
    finally:
        _close_all(made)


@pytest.mark.parametrize(
    "raw_args, core_error",
    [
        # No run id: the core's own requirement answers.
        ("stop", "stop requires a runId"),
        # A run the session does not own: the core's ownership guard answers.
        ("stop run-foreign", "run 'run-foreign' is not owned by session"),
    ],
)
def test_control_command_stop_relays_the_core_stop_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_args: str, core_error: str
) -> None:
    # The host adds no ownership or terminality policy of its own: the core's
    # real stop failure reaches the user readably, never a success-shaped
    # "stopped" line.
    made: list[tuple[str, Any]] = []
    install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-s3")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="stop-fail", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler(raw_args, session_id="stop-fail")
        assert core_error in result
        assert "Orchestra stop failed" in result
    finally:
        _close_all(made)


def test_control_command_refuses_an_unknown_subcommand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A name core does not list is refused readably with the command's usage
    # line rather than forwarded to core as a guessed operation, and no request
    # crosses for the refusal.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-u1")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="unknown-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler("bogus", session_id="unknown-session")
        assert "Unknown /orch control 'bogus'" in result
        assert f"Usage: {ORCH_USAGE}" in result
        assert _request_frames(receipt_for("unknown-session")) == []
    finally:
        _close_all(made)


def test_control_command_rejects_without_an_attached_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A session with no attached core gets the real refusal for a known
    # control; no core process starts for the command.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-n1")
    ctx = FakeCtx()
    _host.register(ctx)
    handler = ctx.commands["orch"]["handler"]
    result = handler("status", session_id="never-attached")
    assert "No Orchestra core is attached" in result
    assert made == []
    assert not receipt_for("never-attached").exists()


def test_control_command_refuses_what_this_host_does_not_serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Without a renderer, liveview sends no request and stays out of usage.
    subcommand = "liveview"
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-uns")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="unserved-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler(subcommand, session_id="unserved-session")
        assert f"/orch {subcommand} is not available on this host" in result
        assert f"Usage: {ORCH_USAGE}" in result
        assert _request_frames(receipt_for("unserved-session")) == []
    finally:
        _close_all(made)
    listed = [part.split()[0] for part in
              ctx.commands["orch"]["args_hint"].strip("[]").split("|")]
    assert subcommand not in listed


def test_command_surface_is_registered_from_the_core_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The command's wording and subcommand surface are core's: the registered
    # description is exactly what the metadata read supplied, and the argument
    # hint is core's names in core's order minus what this host cannot serve.
    ctx = FakeCtx()
    _host.register(ctx)
    command = ctx.commands["orch"]
    assert command["description"] == CORE_COMMAND_DESCRIPTION
    served = [name for name in CORE_SUBCOMMANDS if name != "liveview"]
    listed = [part.split()[0] for part in
              command["args_hint"].strip("[]").split("|")]
    assert listed == served
    assert command["args_hint"] == ORCH_USAGE.removeprefix("/orch ")


def test_a_subcommand_is_forwarded_because_core_lists_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The forwarded names are the metadata's, not a list kept here: a name only
    # the metadata read carries is routed under that name and reaches the
    # originating session's core as its own operation.
    monkeypatch.setattr(
        _host,
        "core_tool_info",
        lambda: {
            "description": CORE_COMMAND_DESCRIPTION,
            "subcommands": [*CORE_SUBCOMMANDS, "sentinel-control"],
        },
    )
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(monkeypatch, tmp_path, made)
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-meta")
    ctx = FakeCtx()
    _host.register(ctx)
    assert "sentinel-control" in ctx.commands["orch"]["args_hint"]
    ctx.fire("on_session_open", session_id="metadata-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        assert handler(
            "sentinel-control", session_id="metadata-session"
        ) == "stub reply to sentinel-control"
        assert [(frame["operation"], frame["arguments"]) for frame in
                _request_frames(receipt_for("metadata-session"))] == [
            ("sentinel-control", {})
        ]
    finally:
        _close_all(made)


def test_control_command_reports_a_malformed_core_reply_readably(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A core reply without the readable text is named as malformed: the raw
    # JSON envelope is never shown to the user.
    made: list[tuple[str, Any]] = []
    receipt_for = install_stub_factory(
        monkeypatch, tmp_path, made, extra_env={"HOST_STUB_TEXTLESS": "1"}
    )
    install_bound_route(monkeypatch, lambda: "agent:main:local:dm:chat-mal")
    ctx = FakeCtx()
    _host.register(ctx)
    ctx.fire("on_session_open", session_id="malformed-session", platform="cli",
             reason="create")
    try:
        handler = ctx.commands["orch"]["handler"]
        result = handler("status", session_id="malformed-session")
        assert "malformed core reply" in result
        assert "structured" not in result and "{" not in result
        # The request itself still crossed as the core's own operation.
        assert [frame["operation"] for frame in
                _request_frames(receipt_for("malformed-session"))] == ["status"]
    finally:
        _close_all(made)


def test_command_metadata_reads_the_core_tool_info_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The seam cannot drift from core unnoticed: the command surface really is
    # core's own one-shot ``tool-info`` read, launched with the interpreter the
    # install record pins, and the registered command carries exactly what that
    # read said for the subcommands this host serves.
    info = _real_core_tool_info()
    assert sorted(info["subcommands"]) == sorted(CORE_SUBCOMMANDS)
    assert info["description"].strip()
    monkeypatch.setattr(_host, "core_tool_info", lambda: info)
    ctx = FakeCtx()
    _host.register(ctx)
    served = [name for name in info["subcommands"] if name != "liveview"]
    listed = [part.split()[0] for part in
              ctx.commands["orch"]["args_hint"].strip("[]").split("|")]
    assert listed == served
    assert ctx.commands["orch"]["description"] == info["description"]
