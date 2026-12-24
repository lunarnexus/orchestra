"""Native-session-identity transport over the existing dispatch machinery.

Covers the Pi ``get_state`` confirmed-path fact reaching the origin observer:

* the harness issues ONE correlated ``get_state`` only after the prompt, in the
  child RPC read loop (bounded, non-blocking, never leaks the reply into the
  job's returned text);
* the confirmed native session id/file ride the generic event channel to the
  worker notifier as a self-describing ``session_identity`` frame;
* a query that fails, is ignored, or never arrives leaves the job unaffected
  (a live-view concern, never a job failure);
* every real worker notification channel opts in (automatic opening AND the
  on-demand default target both need the confirmed identity), and the native
  query is never issued for a caller without such a channel (inline dispatch);
* an absent session root short-circuits transcript discovery (no retry budget).

Child RPC is exercised with a real stub subprocess that speaks the protocol, so
the response path and id correlation are proven for real, not mocked. The child
environment is cleaned of leaked Orchestra subagent markers.
"""

from __future__ import annotations

import importlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from orchestra import plugin_interface
from orchestra.dispatcher import JobEvent, run
from orchestra.harness import AgentPlan, Budgets, CommandJob, Outcome
from orchestra.plugins import discover
from orchestra.queue import Job, JobQueue

# Pi runtime symbols come from the discovered pi bundle's worker module,
# retrieved through the same loader production routing uses.
_pi_worker = importlib.import_module(f"{discover()['pi'].__package__}.worker")
PiHarness = _pi_worker.PiHarness
_find_transcript = _pi_worker._find_transcript
_PiRpcHandle = _pi_worker._PiRpcHandle

# Leaked subagent environment that must never reach a controlled child harness
# test (the accepted clean-suite baseline removes the same set).
_LEAKED_ENV = (
    "ORCHESTRA_DISPATCH_BUDGET",
    "ORCHESTRA_CONFIG",
    "PYTHONPATH",
    "PI_SESSION_ID",
    "PI_SESSION_FILE",
    "CMUX_WORKSPACE_ID",
    "CMUX_SURFACE_ID",
)

SESSION = "sess-main"
NATIVE_ID = "pi-native-abc123"
NATIVE_FILE = "/var/pi/sessions/2030-01-01T00-00-00-000Z_SECRET-SENTINEL.jsonl"

# A real child that speaks the Pi RPC protocol. ``STUB_STATE`` picks the
# get_state reply mode; ``STUB_SETTLE`` chooses whether settle waits for the
# state request (so the harness can read a reply before settle) or settles on
# the prompt. Command types are appended to ``STUB_ORDER`` to prove the real
# request ordering, and ``STUB_GOT_STATE`` is created only if a get_state is
# ever received.
STUB_PI = r"""
import json, os, sys

sid = sys.argv[sys.argv.index("--session-id") + 1]
state_mode = os.environ.get("STUB_STATE", "answer")
settle_mode = os.environ.get("STUB_SETTLE", "after_state")
native_id = os.environ.get("STUB_NATIVE_ID", sid)
native_file = os.environ.get("STUB_NATIVE_FILE", "")
order_path = os.environ.get("STUB_ORDER", "")
got_state_path = os.environ.get("STUB_GOT_STATE", "")
text = os.environ.get("STUB_TEXT", "stub ok")


def note(name):
    if order_path:
        with open(order_path, "a") as f:
            f.write(name + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


prompted = False
for line in sys.stdin:
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    kind = obj.get("type")
    if kind == "prompt":
        note("prompt")
        send({"id": obj.get("id"), "type": "response", "success": True})
        send({"type": "message", "message": {"role": "assistant"}})
        prompted = True
        send({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
              "content": [{"type": "text", "text": text}]}})
        if settle_mode == "on_prompt":
            send({"type": "agent_settled"})
    elif kind == "get_state":
        note("get_state")
        if got_state_path:
            open(got_state_path, "w").write("1")
        if state_mode == "answer":
            send({"id": obj.get("id"), "type": "response", "success": True,
                  "data": {"sessionId": native_id, "sessionFile": native_file}})
        elif state_mode == "nopath":
            send({"id": obj.get("id"), "type": "response", "success": True,
                  "data": {"sessionId": native_id}})
        elif state_mode == "fail":
            send({"id": obj.get("id"), "type": "response", "success": False,
                  "error": "state unavailable"})
        # "ignore": send nothing back.
        if settle_mode == "after_state" and prompted:
            send({"type": "agent_settled"})
    elif kind == "get_last_assistant_text":
        send({"type": "response", "command": "get_last_assistant_text",
              "data": {"text": text}})
"""


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _LEAKED_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def stub_script(tmp_path: Path) -> Path:
    path = tmp_path / "stub_pi.py"
    path.write_text(STUB_PI, encoding="utf-8")
    return path


@pytest.fixture()
def absent_session_dir(monkeypatch: pytest.MonkeyPatch) -> Path:
    # A non-existent root so transcript discovery early-returns instantly and
    # never touches the developer's real Pi sessions.
    missing = Path("/tmp/__orch_liveview_absent_sessions__") / os.urandom(4).hex()
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(missing))
    return missing


def _plan(stub: Path, tmp_path: Path, **env: str) -> AgentPlan:
    base = {
        "STUB_ORDER": str(tmp_path / "order.txt"),
        "STUB_GOT_STATE": str(tmp_path / "got_state.txt"),
        "STUB_NATIVE_ID": NATIVE_ID,
        "STUB_NATIVE_FILE": NATIVE_FILE,
    }
    base.update(env)
    return AgentPlan(command=("python3", str(stub)), model="m1", env=base)


def _execute(
    stub: Path, tmp_path: Path, **env: str
) -> tuple[Outcome, list[tuple[str, str | None]]]:
    """Run one harness job with a session-identity callback attached to a handle."""
    harness = PiHarness({"j1": _plan(stub, tmp_path, **env)}, "budget!")
    handle = harness.new_handle()
    assert isinstance(handle, _PiRpcHandle)  # Pi's new_handle returns the concrete handle
    seen: list[tuple[str, str | None]] = []
    handle.on_session_identity = lambda nid, nfile: seen.append((nid, nfile))
    handle.on_launch = lambda *_a: None
    outcome = harness.execute(CommandJob(job_id="j1", argv=("do the work",)), Budgets(), handle)
    return outcome, seen


# --- harness child RPC: correlated response path / id ---


def test_get_state_correlated_identity_reaches_callback(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    outcome, seen = _execute(stub_script, tmp_path, STUB_STATE="answer")
    # Exactly one correlated report with the Pi-RETURNED id/file (not predicted).
    assert seen == [(NATIVE_ID, NATIVE_FILE)]
    assert outcome.success is True
    assert outcome.output == "stub ok"


def test_get_state_sent_after_prompt_not_before(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    _execute(stub_script, tmp_path, STUB_STATE="answer")
    order = (tmp_path / "order.txt").read_text(encoding="utf-8").split()
    # The confirmed query never delays prompt submission: prompt precedes state.
    assert order == ["prompt", "get_state"]


def test_missing_session_file_reports_id_with_none(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    # sessionFile absent in the confirmed payload -> (id, None), job succeeds.
    outcome, seen = _execute(stub_script, tmp_path, STUB_STATE="nopath")
    assert seen == [(NATIVE_ID, None)]
    assert outcome.success is True


# --- fail-fast query failure leaves execution independent ---


def test_state_query_failure_does_not_fail_job(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    outcome, seen = _execute(stub_script, tmp_path, STUB_STATE="fail")
    assert seen == []  # a failed query is no identity, not a job failure
    assert outcome.success is True
    assert outcome.output == "stub ok"


def test_state_query_ignored_does_not_block_job(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    # A reply that never comes is bounded by the read loop; the job still runs.
    outcome, seen = _execute(stub_script, tmp_path, STUB_STATE="ignore")
    assert seen == []
    assert outcome.success is True


def test_state_reply_never_leaks_into_returned_text(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    outcome, _seen = _execute(stub_script, tmp_path, STUB_STATE="answer")
    assert NATIVE_FILE not in outcome.output
    assert NATIVE_ID not in outcome.output
    assert outcome.output == "stub ok"


# --- opt-in gating: no consumer, no native query ---


def test_query_not_issued_without_opt_in(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    harness = PiHarness({"j1": _plan(stub_script, tmp_path, STUB_SETTLE="on_prompt")}, "b")
    # Default handle: no on_session_identity wired -> no get_state is sent.
    outcome = harness.execute(
        CommandJob(job_id="j1", argv=("do the work",)), Budgets(), harness.new_handle()
    )
    assert outcome.success is True
    assert not (tmp_path / "got_state.txt").exists()
    order = (tmp_path / "order.txt").read_text(encoding="utf-8").split()
    assert order == ["prompt"]


# --- connected dispatcher -> worker channel transport ---


def _add(queue: JobQueue, run_id: str) -> Job:
    return queue.add_job(
        run_id=run_id, parent_session=SESSION, role="pi", model="m1"
    )


def test_dispatcher_transports_identity_over_channel(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    q = JobQueue(tmp_path / "state.db")
    try:
        job = _add(q, "r1")
        events: list[JobEvent] = []

        def capture(event: JobEvent) -> None:
            events.append(event)

        capture.wants_session_identity = True  # type: ignore[attr-defined]
        harness = PiHarness({job.job_id: _plan(stub_script, tmp_path, STUB_STATE="answer")}, "b")
        run(
            q,
            tmp_path / "state",
            harness,
            "r1",
            global_limit=2,
            per_session_limit=2,
            payloads={job.job_id: ["do the work"]},
            on_event=capture,
        )
        identity = [e for e in events if e.native_session_id is not None]
        assert identity and identity[0].native_session_file == NATIVE_FILE
        assert identity[0].native_session_id == NATIVE_ID
        assert identity[0].job_id == job.job_id
        assert q.get_job(job.job_id).status == "succeeded"
    finally:
        q.close()


def test_dispatcher_no_query_for_non_opt_in_channel(
    stub_script: Path, tmp_path: Path, absent_session_dir: Path
) -> None:
    q = JobQueue(tmp_path / "state.db")
    try:
        job = _add(q, "r1")
        events: list[JobEvent] = []

        def capture(event: JobEvent) -> None:
            events.append(event)

        # No ``wants_session_identity`` attribute -> dispatcher never wires it.
        harness = PiHarness(
            {job.job_id: _plan(stub_script, tmp_path, STUB_SETTLE="on_prompt")}, "b"
        )
        run(
            q,
            tmp_path / "state",
            harness,
            "r1",
            global_limit=2,
            per_session_limit=2,
            payloads={job.job_id: ["do the work"]},
            on_event=capture,
        )
        assert not (tmp_path / "got_state.txt").exists()
        assert all(e.native_session_id is None for e in events)
    finally:
        q.close()


# --- worker notifier frame contract ---


class _FakeRuntime:
    def __init__(self, enabled: bool) -> None:
        self.liveview_enabled = enabled


class _FakeConfig:
    def __init__(self, enabled: bool) -> None:
        self.runtime = _FakeRuntime(enabled)


def _drain_frames(read_fd: int, count: int) -> list[dict[str, Any]]:
    # Read a known number of flushed lines; each notify() flushes, so no wait
    # for EOF is needed and the write end stays owned by the notifier.
    frames: list[dict[str, Any]] = []
    reader = os.fdopen(read_fd, "r")
    try:
        for _ in range(count):
            line = reader.readline()
            if line.strip():
                frames.append(json.loads(line))
    finally:
        reader.close()
    return frames


def _read_with_writer(
    notify_on: Callable[[int | None], Callable[[JobEvent], None] | None],
    events: list[JobEvent],
) -> list[dict[str, Any]]:
    read_fd, write_fd = os.pipe()
    notify = notify_on(write_fd)
    assert notify is not None
    for event in events:
        notify(event)
    # The notifier owns ``write_fd`` (opened via os.fdopen); do not close it
    # here or its file wrapper double-closes on teardown.
    return _drain_frames(read_fd, len(events))


def test_notifier_lifecycle_and_identity_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_interface, "load_orchestra_config", lambda *a, **k: _FakeConfig(True))
    events = [
        JobEvent("j1", "r1", SESSION, "running"),
        JobEvent("j1", "r1", SESSION, "running", native_session_id=NATIVE_ID,
                 native_session_file=NATIVE_FILE),
        JobEvent("j1", "r1", SESSION, "succeeded"),
    ]
    frames = _read_with_writer(plugin_interface._worker_notifier, events)
    # Lifecycle frames keep the exact prior wake-trigger shape.
    assert frames[0] == {"run_id": "r1", "job_id": "j1", "status": "running"}
    assert frames[2] == {"run_id": "r1", "job_id": "j1", "status": "succeeded"}
    # The identity frame is self-describing with the confirmed native path.
    assert frames[1] == {
        "type": "session_identity",
        "run_id": "r1",
        "job_id": "j1",
        "native_session_id": NATIVE_ID,
        "native_session_file": NATIVE_FILE,
    }


def test_notifier_opts_in_regardless_of_liveview_enabled(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    # The confirmed native identity feeds the on-demand default target as well as
    # automatic opening, so a real notification channel always advertises it:
    # ``liveview_enabled`` gates automatic opening only and never the transport.
    for enabled in (True, False):
        read_fd, write_fd = os.pipe()
        monkeypatch.setattr(
            plugin_interface,
            "load_orchestra_config",
            lambda *a, _enabled=enabled, **k: _FakeConfig(_enabled),
        )
        notify = plugin_interface._worker_notifier(write_fd)
        assert getattr(notify, "wants_session_identity", None) is True
        os.close(read_fd)  # write_fd is owned by the notifier's channel


def test_notifier_opts_in_without_reading_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # The opt-in needs no config, so an unreadable one cannot strand the
    # on-demand default target: the notifier never consults the runtime config.
    def _boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("no config")

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(plugin_interface, "load_orchestra_config", _boom)
    notify = plugin_interface._worker_notifier(write_fd)
    assert getattr(notify, "wants_session_identity", None) is True
    os.close(read_fd)


def _drain_available(read_fd: int) -> list[dict[str, Any]]:
    # Read every frame already written and flushed: each notify() flushes, so
    # once a run returns the whole channel content is buffered in the pipe.
    os.set_blocking(read_fd, False)
    raw = b""
    try:
        while True:
            try:
                chunk = os.read(read_fd, 65536)
            except BlockingIOError:
                break
            if not chunk:
                break
            raw += chunk
    finally:
        os.close(read_fd)
    return [json.loads(line) for line in raw.decode().splitlines() if line.strip()]


def test_real_channel_requests_identity_with_liveview_off(
    stub_script: Path,
    tmp_path: Path,
    absent_session_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Production wiring, not a flag check: the worker's own notifier IS the
    # dispatcher channel, so a job launched with automatic opening OFF still
    # transports its confirmed native identity -- the only fact that can confirm
    # the default target of an id-less on-demand live view.
    q = JobQueue(tmp_path / "state.db")
    read_fd, write_fd = os.pipe()
    try:
        monkeypatch.setattr(
            plugin_interface, "load_orchestra_config", lambda *a, **k: _FakeConfig(False)
        )
        job = _add(q, "r1")
        notify = plugin_interface._worker_notifier(write_fd)
        assert notify is not None
        harness = PiHarness(
            {job.job_id: _plan(stub_script, tmp_path, STUB_STATE="answer")}, "b"
        )
        run(
            q,
            tmp_path / "state",
            harness,
            "r1",
            global_limit=2,
            per_session_limit=2,
            payloads={job.job_id: ["do the work"]},
            on_event=notify,
        )
        identity = [f for f in _drain_available(read_fd) if f.get("type") == "session_identity"]
        assert identity == [
            {
                "type": "session_identity",
                "run_id": "r1",
                "job_id": job.job_id,
                "native_session_id": NATIVE_ID,
                "native_session_file": NATIVE_FILE,
            }
        ], "auto-off must not suppress the identity transport"
        assert q.get_job(job.job_id).status == "succeeded"  # transport never gates execution
    finally:
        q.close()


# --- absent-root transcript short-circuit ---


def test_find_transcript_absent_root_returns_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", "/nonexistent/orch/root/xyz")

    def _no_sleep(*_a: object, **_k: object) -> None:
        raise AssertionError("absent root must not spend the retry budget")

    monkeypatch.setattr(time, "sleep", _no_sleep)
    started = time.monotonic()
    assert _find_transcript("orchestra-worker-run:1") is None
    assert time.monotonic() - started < 0.5
