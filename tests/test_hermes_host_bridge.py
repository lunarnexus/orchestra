"""Tests for the Hermes host-side Orchestra session bridge client.

The stub core script speaks the REAL ``__session`` wire contract (the fixed
frame kinds of ``src/orchestra/session.py``: ``request``/``reply``,
``native_request``/``native_result``, ``status``) over stdio, so the tests
exercise existing frames and acceptance semantics rather than a bespoke
bridge API. The native injector and context reader are supplied by the test
exactly as the host slice will supply them: a session-bound callable returning
the host's real scheduling bool (matching Hermes ``ctx.inject_message``, whose
``True`` only SCHEDULES delivery) and a session-bound callable returning the
host's real captured context text. Report acceptance is proven separately
through the bridge's public observation entry point
(``observe_native_message``, the seam the host's native message hook calls),
so a scheduled-but-never-admitted report can never be relayed as accepted.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

# The hermes bundle has no plugin.py entry yet (bundle registration is a
# later slice), so the bridge module is loaded straight from its bundle path.
_BRIDGE_PATH = (
    Path(__file__).resolve().parents[1] / "plugins" / "hermes" / "host" / "bridge.py"
)
_spec = importlib.util.spec_from_file_location("hermes_host_bridge_under_test", _BRIDGE_PATH)
assert _spec is not None and _spec.loader is not None
_bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_bridge)
# The bridge module is loaded by path, so mypy sees ``_bridge`` as a plain
# module and its class as an opaque value, not a type. Cast it once here so
# annotations below name the real class instead of inventing a shape.
SessionBridge = cast(type, _bridge.SessionBridge)
BridgeError = _bridge.BridgeError
default_argv = _bridge.default_argv

# A stub Orchestra core: records every inbound frame to a receipt, answers
# requests with a correlated reply, and (per mode) emits the native_request
# frames the real core emits for report delivery.
STUB_CORE = r"""
import json, os, sys

receipt_path = os.environ["BRIDGE_STUB_RECEIPT"]
mode = os.environ.get("BRIDGE_STUB_MODE", "echo")


def note(entry):
    with open(receipt_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


note({"kind": "argv", "argv": sys.argv[1:]})

for line in sys.stdin:
    try:
        frame = json.loads(line)
    except ValueError:
        continue
    kind = frame.get("kind")
    if kind == "request":
        note({"kind": "frame", "frame": frame})
        rid = frame.get("id")
        op = frame.get("operation")
        if mode == "hang":
            continue  # never reply: exercises the client's bounded wait
        if mode == "error":
            send({"kind": "reply", "id": rid, "error": "stub core refusal"})
        else:
            # The real core emits a status frame on every evaluation pass.
            send({"kind": "status", "text": "(Orchestra: on) 2 running",
                  "mode_text": "(Orchestra: on)", "mode": "on",
                  "native_session_ids": [], "running_roles": {"builder": 2}})
            send({"kind": "reply", "id": rid,
                  "result": {"text": "stub reply to " + str(op)}})
        if mode == "deliver" and op == "status":
            send({"kind": "native_request", "id": "deliver-1",
                  "operation": "deliver_report",
                  "arguments": {"text": "ORCHESTRA REPORT BODY",
                                "report": {"run_ids": ["run-1"],
                                           "text": "ORCHESTRA REPORT BODY"}}})
        if mode == "bad_text" and op == "status":
            send({"kind": "native_request", "id": "deliver-1",
                  "operation": "deliver_report",
                  "arguments": {"text": 42, "report": {}}})
        if mode == "unsupported" and op == "status":
            send({"kind": "native_request", "id": "ctx-1",
                  "operation": "native_probe", "arguments": {}})
        if mode == "context" and op == "status":
            send({"kind": "native_request", "id": "ctx-1",
                  "operation": "get_parent_context", "arguments": {}})
    elif kind == "native_result":
        note({"kind": "frame", "frame": frame})
        sys.exit(0)
    else:
        note({"kind": "frame", "frame": frame})
"""


@pytest.fixture()
def receipt(tmp_path: Path) -> Path:
    return tmp_path / "bridge_receipt.jsonl"


def stub_env(receipt: Path, mode: str | None = None, **extra: str) -> dict[str, str]:
    env = {"BRIDGE_STUB_RECEIPT": str(receipt), **extra}
    if mode is not None:
        env["BRIDGE_STUB_MODE"] = mode
    return env


def start_stub(
    receipt: Path,
    mode: str | None = None,
    *,
    injector: Callable[[str], bool] = lambda text: True,
    context_reader: Callable[[], str] = lambda: "",
    **extra: str,
) -> Any:
    bridge = SessionBridge(
        "native-session-42",
        injector=injector,
        context_reader=context_reader,
        env=stub_env(receipt, mode, **extra),
        argv=[sys.executable, "-c", STUB_CORE],
    )
    bridge.start()
    return bridge


def _frames(receipt: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines() if line.strip()]


def _native_results(receipt: Path, req_id: str) -> list[dict[str, Any]]:
    if not receipt.exists():
        return []
    return [
        entry["frame"] for entry in _frames(receipt)
        if entry.get("kind") == "frame"
        and (entry.get("frame") or {}).get("kind") == "native_result"
        and entry["frame"].get("id") == req_id
    ]


def _wait_until(predicate: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail(f"timed out waiting for {what}")


def _wait_native_result(receipt: Path, req_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if receipt.exists():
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


def test_default_argv_pins_the_session_entry_contract() -> None:
    # The real core entry: python -m orchestra __session --parent-session <id>.
    assert default_argv("native-session-42") == [
        sys.executable, "-m", "orchestra", "__session", "--parent-session",
        "native-session-42",
    ]


def test_failed_send_raises_the_real_cause_and_leaves_no_pending_entry(
    receipt: Path,
) -> None:
    # A core that already exited closed the read end of its stdin, so the send
    # is a raw BrokenPipeError. The caller must get BridgeError naming that real
    # cause, and the request whose send failed must not stay pending.
    bridge = SessionBridge(
        "native-session-42",
        injector=lambda text: True,
        context_reader=lambda: "",
        env=stub_env(receipt),
        argv=[sys.executable, "-c", "import sys; sys.exit(0)"],
    )
    bridge.start()
    assert bridge._process is not None and bridge._process.wait(timeout=5) == 0

    with pytest.raises(BridgeError) as excinfo:
        bridge.request("status", timeout=2.0)

    assert excinfo.type is BridgeError  # never the raw OSError
    assert "status" in str(excinfo.value)
    assert "Broken pipe" in str(excinfo.value) or "BrokenPipeError" in str(excinfo.value)
    assert bridge._pending == {}  # the failed request's holder is gone


def test_attach_binds_the_trusted_session_and_answers_requests(tmp_path: Path, receipt: Path) -> None:
    # The default argv runs `-m orchestra`; a fake package at PYTHONPATH stands
    # in for the real entry so the trusted identity flow is exercised end to end.
    pkg = tmp_path / "orchestra"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(STUB_CORE, encoding="utf-8")
    bridge = SessionBridge(
        "native-session-42",
        injector=lambda text: True,
        context_reader=lambda: "",
        env=stub_env(receipt, PYTHONPATH=str(tmp_path)),
    )
    bridge.start()
    try:
        result = bridge.request("status")
    finally:
        bridge.close()
    assert result == {"text": "stub reply to status"}
    argv = next(e for e in _frames(receipt) if e["kind"] == "argv")["argv"]
    # The native identity is bound from the host-supplied argument, never the
    # prompt: it lands verbatim in the core launch argv.
    assert argv == ["__session", "--parent-session", "native-session-42"]
    with pytest.raises(ValueError):
        SessionBridge("", injector=lambda text: True, context_reader=lambda: "")


def test_error_reply_surfaces_the_core_cause(receipt: Path) -> None:
    bridge = start_stub(receipt, mode="error")
    try:
        with pytest.raises(BridgeError, match="stub core refusal"):
            bridge.request("dispatch", {"goal": "do the thing"})
    finally:
        bridge.close()
    # The request frame carried the operation and arguments as data.
    request = next(
        e["frame"] for e in _frames(receipt)
        if e["kind"] == "frame" and e["frame"].get("kind") == "request"
    )
    assert request["operation"] == "dispatch"
    assert request["arguments"] == {"goal": "do the thing"}


def test_hang_mode_fails_the_request_loudly_after_the_bound(receipt: Path) -> None:
    bridge = start_stub(receipt, mode="hang")
    try:
        with pytest.raises(BridgeError, match="no reply to 'status'"):
            bridge.request("status", timeout=0.5)
    finally:
        bridge.close()


def test_delivered_report_relays_true_acceptance(receipt: Path) -> None:
    # Scheduling (injector True) proves nothing about admission: no receipt
    # travels to core until the host explicitly observes the exact report text
    # in the bound native session.
    delivered: list[str] = []

    def injector(text: str) -> bool:
        delivered.append(text)
        return True  # Hermes inject_message: True only SCHEDULES delivery

    bridge = SessionBridge(
        "native-session-42", injector=injector, context_reader=lambda: "",
        env=stub_env(receipt, mode="deliver"),
        argv=[sys.executable, "-c", STUB_CORE],
    )
    bridge.start()
    try:
        bridge.request("status")
        _wait_until(lambda: bool(delivered), "the injector to schedule the report")
        # The schedule landed, but nothing was admitted yet: no reply of any
        # kind may reach core on the strength of a scheduling bool.
        assert _native_results(receipt, "deliver-1") == []
        assert bridge.observe_native_message(
            session_id="native-session-42", text="ORCHESTRA REPORT BODY"
        ) is True
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    assert delivered == ["ORCHESTRA REPORT BODY"]
    assert frame["accepted"] is True
    assert "error" not in frame
    assert _native_results(receipt, "deliver-1") == [frame]  # exactly one reply


def test_scheduled_report_never_observed_fails_unconfirmed_within_the_bound(
    receipt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A session that never shows the report fails the delivery honestly,
    # bounded, and is never re-injected.
    monkeypatch.setattr(_bridge, "_REPORT_CONFIRM_SECONDS", 0.2)
    calls: list[str] = []

    def injector(text: str) -> bool:
        calls.append(text)
        return True  # scheduled, then silently dropped by the native session

    bridge = start_stub(receipt, mode="deliver", injector=injector)
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    assert frame["accepted"] is False
    assert "not admitted to native session native-session-42" in frame["error"]
    assert calls == ["ORCHESTRA REPORT BODY"]  # one schedule, never a retry


def test_mismatched_observation_never_confirms_a_report(receipt: Path) -> None:
    # Wrong session or wrong text confirms nothing and changes nothing; the
    # armed receipt stays honest for a later matching observation or its bound.
    delivered: list[str] = []

    def injector(text: str) -> bool:
        delivered.append(text)
        return True

    bridge = start_stub(receipt, mode="deliver", injector=injector)
    try:
        bridge.request("status")
        _wait_until(lambda: bool(delivered), "the injector to schedule the report")
        assert bridge.observe_native_message(
            session_id="other-session", text="ORCHESTRA REPORT BODY"
        ) is False
        assert bridge.observe_native_message(
            session_id="native-session-42", text="SOME OTHER MESSAGE"
        ) is False
        assert _native_results(receipt, "deliver-1") == []
        assert bridge.observe_native_message(
            session_id="native-session-42", text="ORCHESTRA REPORT BODY"
        ) is True
        frame = _wait_native_result(receipt, "deliver-1")
        # The delivery is settled: a second matching observation confirms nothing.
        assert bridge.observe_native_message(
            session_id="native-session-42", text="ORCHESTRA REPORT BODY"
        ) is False
    finally:
        bridge.close()
    assert frame["accepted"] is True
    assert len(_native_results(receipt, "deliver-1")) == 1  # only one reply wins


def test_observation_during_scheduling_confirms_the_armed_receipt(
    receipt: Path,
) -> None:
    # The receipt must be armed BEFORE the injector runs: the native session
    # can admit the message while inject_message is still executing.
    bridge_ref: list[Any] = []
    confirmed: list[bool] = []

    def injector(text: str) -> bool:
        confirmed.append(
            bridge_ref[0].observe_native_message(
                session_id="native-session-42", text=text
            )
        )
        return True

    bridge = SessionBridge(
        "native-session-42", injector=injector, context_reader=lambda: "",
        env=stub_env(receipt, mode="deliver"),
        argv=[sys.executable, "-c", STUB_CORE],
    )
    bridge_ref.append(bridge)
    bridge.start()
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    assert confirmed == [True]  # matched while the injector was still running
    assert frame["accepted"] is True


def test_close_retires_an_unconfirmed_report_receipt(receipt: Path) -> None:
    # Closing the connection retires the armed receipt: no reply is squeezed
    # out, and a later observation confirms nothing.
    delivered: list[str] = []

    def injector(text: str) -> bool:
        delivered.append(text)
        return True

    bridge = start_stub(receipt, mode="deliver", injector=injector)
    bridge.request("status")
    _wait_until(lambda: bool(delivered), "the injector to schedule the report")
    bridge.close()
    assert bridge.observe_native_message(
        session_id="native-session-42", text="ORCHESTRA REPORT BODY"
    ) is False
    time.sleep(0.3)
    assert _native_results(receipt, "deliver-1") == []  # retired, never answered


def test_refused_report_relays_false_acceptance(receipt: Path) -> None:
    bridge = SessionBridge(
        "native-session-42", injector=lambda text: False, context_reader=lambda: "",
        env=stub_env(receipt, mode="deliver"),
        argv=[sys.executable, "-c", STUB_CORE],
    )
    bridge.start()
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    # Native failure is reported as failure, never a success-shaped result,
    # and nothing stays armed for an observation to confirm afterwards.
    assert frame["accepted"] is False
    assert bridge.observe_native_message(
        session_id="native-session-42", text="ORCHESTRA REPORT BODY"
    ) is False


def test_injector_failure_is_relayed_as_failure_with_its_cause(receipt: Path) -> None:
    def injector(text: str) -> bool:
        raise RuntimeError("injector refused the message")

    bridge = SessionBridge(
        "native-session-42", injector=injector, context_reader=lambda: "",
        env=stub_env(receipt, mode="deliver"),
        argv=[sys.executable, "-c", STUB_CORE],
    )
    bridge.start()
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    assert frame["accepted"] is False
    assert "injector refused the message" in frame["error"]


def test_non_text_report_is_refused_with_the_protocol_reason(receipt: Path) -> None:
    bridge = start_stub(receipt, mode="bad_text")
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "deliver-1")
    finally:
        bridge.close()
    assert frame["accepted"] is False
    assert frame["error"] == "deliver_report requires a text argument"


def test_unsupported_native_operation_is_refused(receipt: Path) -> None:
    bridge = start_stub(receipt, mode="unsupported")
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "ctx-1")
    finally:
        bridge.close()
    assert frame["accepted"] is False
    assert frame["error"] == "unsupported native operation: native_probe"


def test_requested_parent_context_relays_the_read_capture(receipt: Path) -> None:
    # Core asks for context; the bridge answers from the host's session-bound
    # reader, in the same native_result framing report delivery uses.
    reads: list[int] = []

    def context_reader() -> str:
        reads.append(1)
        return "user: build the widget\nassistant: I will inspect the source\n"

    bridge = start_stub(
        receipt, mode="context", injector=lambda text: True,
        context_reader=context_reader,
    )
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "ctx-1")
    finally:
        bridge.close()
    assert reads == [1]  # read once, only because core requested it
    assert frame["accepted"] is True
    assert frame["data"] == {
        "text": "user: build the widget\nassistant: I will inspect the source\n"
    }


def test_empty_parent_context_is_relayed_without_invented_content(receipt: Path) -> None:
    # A genuinely empty session is an accepted capture of "", not fabricated text.
    bridge = start_stub(receipt, mode="context", context_reader=lambda: "")
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "ctx-1")
    finally:
        bridge.close()
    assert frame["accepted"] is True
    assert frame["data"] == {"text": ""}


def test_parent_context_read_failure_is_relayed_as_refusal(receipt: Path) -> None:
    def context_reader() -> str:
        raise RuntimeError("no transcript for native session native-session-42")

    bridge = start_stub(receipt, mode="context", context_reader=context_reader)
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "ctx-1")
    finally:
        bridge.close()
    # The real cause survives; no capture is invented in its place.
    assert frame["accepted"] is False
    assert frame["error"] == "no transcript for native session native-session-42"
    assert "data" not in frame


def test_non_text_parent_context_is_refused_with_the_protocol_reason(receipt: Path) -> None:
    bridge = start_stub(receipt, mode="context", context_reader=cast(Callable[[], str], lambda: None))
    try:
        bridge.request("status")
        frame = _wait_native_result(receipt, "ctx-1")
    finally:
        bridge.close()
    assert frame["accepted"] is False
    assert frame["error"] == (
        "get_parent_context requires a text result from the context reader"
    )


def test_close_ends_the_connection_and_later_requests_fail(receipt: Path) -> None:
    bridge = start_stub(receipt)
    bridge.request("status")
    bridge.close()
    with pytest.raises(BridgeError, match="closed"):
        bridge.request("status")
