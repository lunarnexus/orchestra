"""The contract of the Orchestra-owned Hermes worker entrypoint (``agent_worker.py``).

These are the child-side framing rules, run in-process: the payload frame that
starts a job, the frames the worker emits back, what the terminal frame says for
each native turn shape, and what the live control channel does with the frames
that arrive after the payload. The Hermes import is lazy in the entrypoint, so
this whole surface is testable with no Hermes install — the native seams
(``run_agent``, ``persistence_assembly``, ``agent.interrupt_compat``) are
replaced here, and the transport above the child, including the real launch and
the real ``Outcome``, is covered end to end in ``tests/test_hermes_worker.py``.

Expectations are the framing contract: stdout carries ONLY whole JSON frames,
the identity frame is what the native agent confirmed, and a steer ack reports
queueing and nothing more.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Same loading seam as the transport suite: the entrypoint is loaded from the
# bundle directory by path, so its framing is testable without discovery.
_ENTRYPOINT = _REPO_ROOT / "plugins" / "hermes" / "agent_worker.py"
_spec = importlib.util.spec_from_file_location("hermes_agent_worker_under_test", _ENTRYPOINT)
assert _spec is not None and _spec.loader is not None
_agent_worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_agent_worker)

PAYLOAD = {"session_id": "orchestra-worker-j1", "model": "planned-model",
           "system_prompt": "SKILL TEXT", "prompt": "DO THE THING"}
WAIT_S = 5.0


def emit_into(seen: list[dict[str, Any]]) -> Callable[[dict[str, Any]], None]:
    def emit(frame: dict[str, Any]) -> None:
        seen.append(frame)
    return emit


def events(seen: list[dict[str, Any]]) -> list[str | None]:
    return [frame.get("event") for frame in seen]


def wait_for(predicate: Callable[[], bool], timeout: float = WAIT_S) -> bool:
    """Poll a control-thread effect without sleeping on it blindly."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class RecordingStore:
    """A writable store handle that records its own release."""

    read_only = False

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class ScriptedAgent:
    """A native agent that records what the worker asked it to do.

    The turn returns whatever the test scripted. Control frames the worker
    forwards arrive through ``steer``/``interrupt``, so a scripted sequence is
    deterministic with no waiting on the native loop.
    """

    def __init__(self, *, session_id: Any = "native-confirmed",
                 result: dict[str, Any] | None = None, steer_queues: bool = True,
                 steer_raises: bool = False, raises: bool = False) -> None:
        self.session_id = session_id
        self.result = {"completed": True, "interrupted": False, "api_calls": 1,
                       "final_response": "the reply"} if result is None else result
        self._steer_queues = steer_queues
        self._steer_raises = steer_raises
        self._raises = raises
        self.steers: list[str] = []
        self.interrupts: list[tuple[Any, dict[str, Any]]] = []
        self.prompt: str | None = None

    def steer(self, text: str, **kwargs: Any) -> bool:
        self.steers.append(text)
        if self._steer_raises:
            raise RuntimeError("native steer refused the call")
        return self._steer_queues

    def interrupt(self, message: Any = None, **kwargs: Any) -> bool:
        self.interrupts.append((message, kwargs))
        return True

    def run_conversation(self, user_message: str, **kwargs: Any) -> dict[str, Any]:
        self.prompt = user_message
        if self._raises:
            raise RuntimeError("native loop died")
        return self.result


def run(agent: Any, *, control: str = "", store: RecordingStore | None = None,
        open_store: Callable[[], Any] | None = None,
        agent_factory: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], RecordingStore, bool]:
    """Run one job through the entrypoint against scripted native seams."""
    seen: list[dict[str, Any]] = []
    handle = store if store is not None else RecordingStore()
    factory = agent_factory if agent_factory is not None else (
        lambda payload, on_step, persistence: agent
    )
    saved = _agent_worker.open_store
    # The worker opens its own store, so this is the seam that hands it the
    # recording handle (or refuses, for a store test).
    _agent_worker.open_store = open_store if open_store is not None else (lambda: handle)  # type: ignore[attr-defined]
    try:
        ok = _agent_worker.run_job(dict(PAYLOAD), io.StringIO(control),
                                   emit_into(seen), agent_factory=factory)
    finally:
        _agent_worker.open_store = saved  # type: ignore[attr-defined]
    return seen, handle, ok


def test_payload_frame_is_the_whole_job_and_must_be_usable() -> None:
    # The first object frame on stdin is the job; anything missing a required
    # string field is a launch fault, never an empty turn.
    good = json.dumps(PAYLOAD)
    assert _agent_worker.read_payload(io.StringIO(f"{good}\n")) == PAYLOAD
    # Unparseable and non-object lines are skipped, not fatal.
    assert _agent_worker.read_payload(io.StringIO(f"garbage\n[1,2]\n{good}\n")) == PAYLOAD
    for unusable in (
        '{"model": "m"}',
        '{"session_id":"s","model":"m","prompt":"p"}',
        '{"session_id":"s","model":"m","prompt":"p","system_prompt":null}',
    ):
        assert _agent_worker.read_payload(io.StringIO(unusable + "\n")) is None, unusable
    # A stdin that ends before any usable frame is the same fault.
    assert _agent_worker.read_payload(io.StringIO("")) is None


def test_main_reports_an_unusable_payload_and_starts_no_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames_out, chatter = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stderr", chatter)
    assert _agent_worker.main(stdin=io.StringIO("nope\n"), stdout=frames_out) == 1
    frame = json.loads(frames_out.getvalue())
    assert frame["event"] == "result" and frame["completed"] is False
    assert frame["error"] == "no usable job payload on stdin"
    assert chatter.getvalue() == ""


def test_terminal_frame_reports_the_native_turn_exactly_as_it_is() -> None:
    # A completed turn: its text, no invented cause.
    done = _agent_worker.result_frame({"completed": True, "interrupted": False,
                                       "api_calls": 3, "final_response": "the reply"})
    assert done == {"event": "result", "completed": True, "interrupted": False,
                    "output": "the reply", "error": None}
    # A turn that failed and named its own cause: that cause travels, and the
    # partial text it did produce is kept.
    failed = _agent_worker.result_frame({"completed": False, "interrupted": False,
                                         "final_response": "partial", "error": "boom"})
    assert failed["completed"] is False and failed["error"] == "boom"
    assert failed["output"] == "partial"
    # No error field: the native ``turn_exit_reason`` is the cause the loop
    # actually recorded, so that is what travels.
    exited = _agent_worker.result_frame({"completed": False, "interrupted": False,
                                         "final_response": "",
                                         "turn_exit_reason": "provider_error"})
    assert exited["error"] == "provider_error"
    # An interrupted turn is the stop's consequence: no cause is invented for it.
    stopped = _agent_worker.result_frame({"completed": False, "interrupted": True,
                                          "final_response": "partial work"})
    assert stopped["interrupted"] is True and stopped["error"] is None
    # Text the native loop reported as anything else is still reported as text.
    structured = _agent_worker.result_frame({"completed": True,
                                             "final_response": {"text": "structured"}})
    assert structured["output"] == "{'text': 'structured'}"
    # An envelope that is not a turn envelope says so, instead of reporting an
    # empty success.
    nothing = _agent_worker.result_frame(None)
    assert nothing["completed"] is False and nothing["output"] == ""
    assert nothing["error"] == "hermes turn returned no result envelope"


def test_run_job_reports_the_confirmed_identity_and_releases_its_store() -> None:
    agent = ScriptedAgent()
    seen, store, ok = run(agent)
    assert ok is True
    assert events(seen) == ["identity", "result"]
    # The identity reported is the one the native agent CONFIRMED, never the id
    # that was merely requested: naming an id the child did not run under would
    # point the caller at a session that does not exist.
    assert seen[0]["session_id"] == "native-confirmed"
    # The assignment reached the native turn as its user message.
    assert agent.prompt == PAYLOAD["prompt"]
    assert seen[-1]["completed"] is True and seen[-1]["output"] == "the reply"
    # The worker opened the store, so the worker releases it — once, after the
    # turn it was opened for.
    assert store.closed is True


def test_run_job_uses_the_requested_identity_only_when_native_confirms_nothing() -> None:
    # Honoring a requested id is Hermes's call. When the native layer confirms
    # nothing, the worker reports the id it asked for rather than inventing a
    # third one; every variant below behaves the same way.
    for unconfirmed in (None, "", 42):
        agent = ScriptedAgent(session_id=unconfirmed)
        seen, _store, ok = run(agent)
        assert ok is True
        assert seen[0]["session_id"] == PAYLOAD["session_id"], unconfirmed


def test_run_job_reports_a_store_it_cannot_open_and_runs_no_turn() -> None:
    # A turn with no writable session behind it is reported with the store's own
    # cause and never started; nothing acquired means nothing to release.
    built: list[str] = []

    def refuse() -> RecordingStore:
        raise RuntimeError("stub store cannot open")

    seen, _store, ok = run(
        None,
        open_store=refuse,
        agent_factory=lambda *args: built.append("agent") or None,  # type: ignore[func-returns-value]
    )
    assert ok is False
    assert built == []  # no agent, so no turn, so no session that cannot exist
    assert events(seen) == ["result"]
    assert seen[0]["error"] == (
        "hermes agent build failed: RuntimeError: stub store cannot open"
    )


def test_run_job_reports_an_agent_that_cannot_be_built_and_releases_the_store() -> None:
    # The store WAS acquired here, so it is released even though no turn ran.
    store = RecordingStore()

    def boom(payload: dict[str, Any], on_step: Any, persistence: Any) -> Any:
        raise RuntimeError("stub provider unavailable")

    seen, _handle, ok = run(
        None, store=store, open_store=lambda: store, agent_factory=boom
    )
    assert ok is False
    assert events(seen) == ["result"]
    assert seen[-1]["error"] == (
        "hermes agent build failed: RuntimeError: stub provider unavailable"
    )
    assert store.closed is True


def test_run_job_reports_a_turn_that_raised_and_still_releases_the_store() -> None:
    agent = ScriptedAgent(raises=True)
    seen, store, ok = run(agent, store=RecordingStore())
    # The turn's failure IS the outcome, and it was reported, so the job
    # reported: the exit code says "reported", not "failed".
    assert ok is True
    assert events(seen) == ["identity", "result"]
    assert seen[-1]["completed"] is False
    assert seen[-1]["error"] == "hermes turn failed: RuntimeError: native loop died"
    assert store.closed is True


def test_control_frames_drive_the_native_agent_and_ack_queueing_only() -> None:
    # A steer frame hands the text to the native call and acks what that call
    # said: queueing, never delivery.
    agent = ScriptedAgent(result={"completed": True, "interrupted": False,
                                  "final_response": "wrapped up"})
    control = json.dumps({"event": "steer", "text": "wrap up now"}) + "\n"
    seen, _store, _ok = run(agent, control=control)
    assert agent.steers == ["wrap up now"]
    assert wait_for(lambda: [f for f in seen if f.get("event") == "steer"]
                    == [{"event": "steer", "queued": True}]), seen


def test_a_refused_native_steer_is_reported_as_not_queued_and_the_reader_survives() -> None:
    # A native steer that raises is a refusal, never a crash: the ack says not
    # queued and the control thread stays reading for the frames after it. An
    # empty steer never reaches the native call at all.
    agent = ScriptedAgent(steer_raises=True)
    control = (json.dumps({"event": "steer", "text": "wrap up now"}) + "\n"
               + json.dumps({"event": "steer", "text": ""}) + "\n")
    seen, _store, _ok = run(agent, control=control)
    assert agent.steers == ["wrap up now"]
    assert wait_for(lambda: len([f for f in seen if f.get("event") == "steer"]) == 2), seen
    assert all(frame["queued"] is False
               for frame in seen if frame.get("event") == "steer")


def test_unknown_control_frames_are_ignored_and_eof_ends_the_reader() -> None:
    # An unknown frame produces no ack and no native call, and stdin EOF (the
    # parent closing the pipe) leaves the turn and the store alone.
    agent = ScriptedAgent()
    control = json.dumps({"event": "not-a-command"}) + "\n"
    seen, store, ok = run(agent, control=control)
    assert wait_for(lambda: events(seen) == ["identity", "result"]), seen
    assert agent.steers == [] and agent.interrupts == []
    assert ok is True
    assert store.closed is True


def test_a_stop_frame_asks_for_the_native_hard_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A requested stop is a native interrupt naming who asked, and the partial
    # turn survives it. No stop-producer helper is importable here, so the
    # harness's own ``hard_cancel`` request is what the agent must receive.
    monkeypatch.delitem(sys.modules, "agent", raising=False)
    monkeypatch.delitem(sys.modules, "agent.interrupt_compat", raising=False)
    agent = ScriptedAgent(result={"completed": False, "interrupted": True,
                                  "final_response": "partial work preserved"})
    control = json.dumps({"event": "interrupt"}) + "\n"
    seen, _store, ok = run(agent, control=control)
    assert wait_for(lambda: len(agent.interrupts) == 1), agent.interrupts
    message, kwargs = agent.interrupts[0]
    assert message == _agent_worker.STOP_MESSAGE
    assert kwargs.get("hard_cancel") is True
    assert ok is True
    assert seen[-1]["interrupted"] is True
    assert seen[-1]["output"] == "partial work preserved"


def test_stop_prefers_the_hermes_stop_producer_then_the_plain_abis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Hermes's shipped stop producer is the first choice: it knows the native
    # hard-interrupt ABI. Without it the worker asks for ``hard_cancel`` itself,
    # then falls back for an agent that predates the keyword, and an agent with
    # no stop path at all is reported honestly instead of raising.
    used: list[tuple[Any, dict[str, Any]]] = []
    package = types.ModuleType("agent")
    helper = types.ModuleType("agent.interrupt_compat")

    def request_hard_interrupt(agent: Any, message: Any = None, **kwargs: Any) -> bool:
        used.append((message, kwargs))
        return True

    helper.request_hard_interrupt = request_hard_interrupt  # type: ignore[attr-defined]
    package.interrupt_compat = helper  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, "agent.interrupt_compat", helper)

    class NoAbi:
        pass

    assert _agent_worker.request_interrupt(NoAbi(), "stop please") is True
    assert used == [("stop please", {})]

    monkeypatch.delitem(sys.modules, "agent")
    monkeypatch.delitem(sys.modules, "agent.interrupt_compat")

    class KeywordAgent:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, dict[str, Any]]] = []

        def interrupt(self, message: Any = None, **kwargs: Any) -> bool:
            self.calls.append((message, kwargs))
            return True

    keyword = KeywordAgent()
    assert _agent_worker.request_interrupt(keyword, "stop") is True
    assert keyword.calls == [("stop", {"hard_cancel": True})]

    class Legacy:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        def interrupt(self, message: Any = None) -> bool:
            # Rejects the hard-cancel keyword the way a pre-ABI agent does.
            self.calls.append(message)
            return True

    class KeywordRefuser(Legacy):
        def interrupt(self, message: Any = None, **kwargs: Any) -> bool:
            if kwargs:
                raise TypeError("unexpected keyword argument 'hard_cancel'")
            self.calls.append(message)
            return True

    refuser = KeywordRefuser()
    assert _agent_worker.request_interrupt(refuser, "stop") is True
    assert refuser.calls == ["stop"]

    class Silent:
        pass

    assert _agent_worker.request_interrupt(Silent(), "stop") is False


def test_usage_frames_come_from_the_native_step_hook() -> None:
    # Every native provider tick becomes exactly one usage frame, in the native
    # order: identity first, then one frame per tick, then one terminal frame.
    class Ticking(ScriptedAgent):
        def bind(self, on_step: Callable[[int], None]) -> Ticking:
            self._on_step = on_step
            return self

        def run_conversation(self, user_message: str, **kwargs: Any) -> dict[str, Any]:
            for calls in (1, 2, 3):
                self._on_step(calls)
            return super().run_conversation(user_message, **kwargs)

    def factory(payload: dict[str, Any], on_step: Callable[[int], None], persistence: Any) -> Any:
        return Ticking().bind(on_step)

    frames, _store, ok = run(None, agent_factory=factory)
    assert ok is True
    assert events(frames) == ["identity", "usage", "usage", "usage", "result"]
    assert [f["api_calls"] for f in frames if f["event"] == "usage"] == [1, 2, 3]


def test_main_owns_stdout_so_native_chatter_cannot_reach_a_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stdout carries frames only, for the whole job, whatever the native stack prints.

    The framing seam is run in-process with the two native seams replaced: the
    store assembly's entry, and a ``run_agent`` fake whose agent prints to
    stdout at the points the real stack does. Everything the child prints must
    land on stderr; the frames must be the entire stdout channel, in order.
    """
    store = RecordingStore()
    built: list[dict[str, Any]] = []

    class ChatterAgent:
        """A native agent that behaves like the real one about stdout and persistence."""

        session_id = "native-confirmed"

        def __init__(self, **kwargs: Any) -> None:
            built.append(kwargs)
            print("NATIVE-CHATTER agent-constructed")

        def run_conversation(self, user_message: str, **kwargs: Any) -> dict[str, Any]:
            print("NATIVE-CHATTER turn-status")
            return {"completed": True, "interrupted": False, "api_calls": 1,
                    "final_response": "chatter survived"}

    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = ChatterAgent  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    monkeypatch.setattr(_agent_worker, "open_store", lambda: store)

    payload = json.dumps({"session_id": "s1", "model": "m1",
                          "system_prompt": "", "prompt": "DO THE THING"})
    frames_out, chatter_out = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stderr", chatter_out)

    assert _agent_worker.main(stdin=io.StringIO(payload + "\n"), stdout=frames_out) == 0

    emitted = [json.loads(line)["event"] for line in frames_out.getvalue().splitlines()]
    assert emitted == ["identity", "result"]
    assert json.loads(frames_out.getvalue().splitlines()[-1])["output"] == (
        "chatter survived"
    )
    assert "NATIVE-CHATTER" not in frames_out.getvalue()
    assert "NATIVE-CHATTER agent-constructed" in chatter_out.getvalue()
    assert "NATIVE-CHATTER turn-status" in chatter_out.getvalue()

    # The agent is built on the worker's writable handle, and that handle is
    # released on the way out of the job.
    assert built[0]["persistence"] is store
    assert store.closed is True
