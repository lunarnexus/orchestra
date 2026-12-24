"""Connected tests for explicit session shutdown.

Real boundaries: two real ``__session`` core processes, the real independent
dispatcher workers they launch, the real queue/SQLite, and real controlled
harness worker subprocesses (a scripted pi RPC stub that holds execution open).
No live Pi, no model, no network.

Properties under test: an explicit ``shutdown`` cancels the requesting session's
owned work — running AND pending — terminates its owned execution and dispatchers
and verifies they exited, records the cancellation, and leaves another session's
independent execution untouched. It stays repeatable per session, and refuses new
admission afterwards.

Ordinary connection death must stay passive; that guarantee is held by
``test_session_survival.py``, which these tests must not weaken.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_A = "pi:SHUTDOWN-A"
SESSION_B = "pi:SHUTDOWN-B"

# Long enough that no controlled worker can finish on its own during a test.
WORKER_DELAY = "180"

# Bound on a shutdown reply while a native parent-context capture is still
# outstanding. A core that waits for that reply instead of releasing it either
# burns the capture's own bound or gives up joining the parked admission and
# reports it unsettled; either way it cannot answer inside this bound.
NATIVE_REPLY_BOUND = 30.0


def _config_dir(tmp_path: Path) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nlog_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 600\nsoft_timeout: 500\nturn_limit: 20\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    # The controlled harness: a scripted pi RPC stub that holds the prompt open
    # so a shutdown is observed while real execution is genuinely in flight.
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys,time\n"
        "delay=float(os.environ.get('FAKE_PI_DELAY','180'))\n"
        "for raw in sys.stdin:\n"
        "    raw=raw.strip()\n"
        "    if not raw: continue\n"
        "    m=json.loads(raw)\n"
        "    if m.get('type')=='prompt':\n"
        "        time.sleep(delay)\n"
        "        sys.stdout.write(json.dumps({'id':m.get('id','prompt-1'),"
        "'type':'response','success':True})+chr(10))\n"
        "        print(json.dumps({'type':'message_end','message':{'role':'assistant',"
        "'stopReason':'stop','content':[{'type':'text','text':'done'+chr(10)+"
        "'Task status: succeeded'}]}}))\n"
        "        sys.stdout.write(json.dumps({'type':'agent_settled','aborted':False})+chr(10))\n"
        "        sys.stdout.flush()\n"
        "    elif m.get('type')=='get_last_assistant_text':\n"
        "        sys.stdout.write(json.dumps({'id':m.get('id'),'type':'response',"
        "'command':'get_last_assistant_text','data':{'text':'done'}})+chr(10))\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )
    fake_pi.chmod(0o755)
    (d / "harnesses.yaml").write_text(
        f'pi:\n  harness: pi\n  command: ["{fake_pi}"]\n', encoding="utf-8"
    )
    # auto_verify queues the verifier at submit time, so one dispatch owns a
    # running builder AND a pending follow-up: the two states a shutdown must
    # cancel together.
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: true\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: true\n"
        "    parent_context: false\n"
        "  verifier:\n    enabled: internal\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Verify.\n    auto_verify: false\n"
        "    parent_context: false\n"
        # The only role that opts into native parent context: dispatching it
        # parks an admission on a blocking ``get_parent_context`` capture the
        # host owes.
        "  contextual:\n    enabled: true\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build with context.\n    auto_verify: false\n"
        "    parent_context: true\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "pi-sessions").mkdir()
    return d


def _env(config: Path, tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["ORCHESTRA_CONFIG"] = str(config)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["FAKE_PI_DELAY"] = WORKER_DELAY
    env["PI_CODING_AGENT_SESSION_DIR"] = str(tmp_path / "pi-sessions")
    return env


def _send(proc: subprocess.Popen[bytes], frame: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _read_frame(
    proc: subprocess.Popen[bytes],
    predicate: Callable[[dict[str, Any]], bool],
    timeout: float,
    description: str,
) -> dict[str, Any]:
    """Read frames until ``predicate`` accepts one; return that frame."""
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"session process closed its output before {description}")
        try:
            frame = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if predicate(frame):
            return cast(dict[str, Any], frame)
    raise AssertionError(f"no {description} within {timeout}s")


def _read_reply(proc: subprocess.Popen[bytes], req_id: Any, timeout: float = 90.0) -> dict[str, Any]:
    """Read frames until the reply for ``req_id`` arrives; return that frame."""
    return _read_frame(
        proc,
        lambda frame: frame.get("kind") == "reply" and frame.get("id") == req_id,
        timeout,
        f"reply for request {req_id!r}",
    )


def _read_native_context(proc: subprocess.Popen[bytes], timeout: float = 90.0) -> dict[str, Any]:
    """Read frames until core asks the host for parent context; return that frame."""
    return _read_frame(
        proc,
        lambda frame: frame.get("kind") == "native_request"
        and frame.get("operation") == "get_parent_context",
        timeout,
        "native parent-context request",
    )


def _start_session(name: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
    """Start one core session and confirm it is ready to serve.

    The ready probe (a ``snapshot`` read) is answered only after the process
    has loaded its config, opened the shared queue database, and entered the
    serve loop. Starting sessions one at a time through this helper keeps two
    fresh SQLite initializations from racing; both sessions are still alive
    and owning simultaneous work by the time a test shuts one down.
    """
    proc = subprocess.Popen(
        [sys.executable, "-m", "orchestra", "__session", "--parent-session", name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    # A failing probe must not orphan the process: a caller can only record
    # what this helper returns, so anything it raises takes the process too.
    try:
        _send(proc, {"kind": "request", "id": 0, "operation": "snapshot", "arguments": {}})
        reply = _read_reply(proc, 0)
        assert "error" not in reply, reply
    except BaseException:
        _terminate_tree(proc)
        raise
    return proc


def _dispatch(proc: subprocess.Popen[bytes], req_id: int, goal: str) -> str:
    _send(
        proc,
        {
            "kind": "request",
            "id": req_id,
            "operation": "dispatch",
            "arguments": {"goal": goal, "role": "builder"},
        },
    )
    reply = _read_reply(proc, req_id)
    assert "error" not in reply, reply
    return str(reply["result"]["run_id"])


def _shutdown(proc: subprocess.Popen[bytes], req_id: int, timeout: float = 120.0) -> dict[str, Any]:
    _send(proc, {"kind": "request", "id": req_id, "operation": "shutdown", "arguments": {}})
    return _read_reply(proc, req_id, timeout=timeout)


# -- durable-state and process observation ----------------------------------


def _rows(db: Path, session: str) -> list[tuple[str, str, str, int | None]]:
    if not db.exists():
        return []
    conn = sqlite3.connect(db)
    try:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone() is None:
            return []
        rows = conn.execute(
            "SELECT job_id, run_id, status, child_pgid FROM jobs"
            " WHERE parent_session = ? ORDER BY run_id, sequence",
            (session,),
        ).fetchall()
    finally:
        conn.close()
    return [(str(r[0]), str(r[1]), str(r[2]), r[3]) for r in rows]


def _statuses(db: Path, session: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for _, _, status, _ in _rows(db, session):
        counts[status] = counts.get(status, 0) + 1
    return counts


def _child_pgids(db: Path, session: str) -> set[int]:
    return {pgid for _, _, _, pgid in _rows(db, session) if pgid is not None}


def _ps_rows() -> dict[int, tuple[int, str]]:
    out = subprocess.run(
        ["ps", "-o", "pid=", "-o", "pgid=", "-o", "stat=", "-ax"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    rows: dict[int, tuple[int, str]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            try:
                rows[int(parts[0])] = (int(parts[1]), parts[2])
            except ValueError:
                pass
    return rows


def _live_group(pgid: int) -> set[int]:
    """Live (non-zombie) members of one process group, read from the OS."""
    return {
        pid
        for pid, (group, state) in _ps_rows().items()
        if group == pgid and not state.startswith("Z")
    }


def _children(pid: int) -> set[int]:
    out = subprocess.run(
        ["ps", "-o", "pid=", "-o", "ppid=", "-ax"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    kids: set[int] = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == str(pid):
            try:
                kids.add(int(parts[0]))
            except ValueError:
                pass
    return kids


def _wait_for(predicate: Any, timeout: float = 40.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL every process group one started session owns, then reap it.

    Sessions, their dispatchers, and harness workers each run in their own
    process group, so killing the session's group alone would leave a failed
    test's dispatchers and sleeping workers alive. Collect the whole tree
    first, then kill each group it owns; teardown never raises.
    """
    groups: set[int] = set()
    try:
        groups.add(os.getpgid(proc.pid))
        for dispatcher in _children(proc.pid):
            try:
                groups.add(os.getpgid(dispatcher))
            except (ProcessLookupError, OSError):
                continue
            for worker in _children(dispatcher):
                try:
                    groups.add(os.getpgid(worker))
                except (ProcessLookupError, OSError):
                    pass
    except (ProcessLookupError, OSError):
        pass
    for pgid in groups:
        _kill_group(pgid)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def test_shutdown_cancels_only_the_requesting_session(tmp_path: Path) -> None:
    """Two sessions with running + pending work: shut one down, the other lives."""
    config = _config_dir(tmp_path)
    env = _env(config, tmp_path)
    db = tmp_path / "state" / "queue.db"

    started: list[subprocess.Popen[bytes]] = []
    child_pgids: set[int] = set()
    try:
        # Sequential confirmed-ready starts: neither session's fresh-queue
        # initialization overlaps the other's, yet both own simultaneous work
        # when the shutdown below happens.
        session_a = _start_session(SESSION_A, env)
        started.append(session_a)
        session_b = _start_session(SESSION_B, env)
        started.append(session_b)

        run_a = _dispatch(session_a, 1, "long builder for A")
        _dispatch(session_b, 1, "long builder for B")

        # Both sessions own one running builder and one pending verifier.
        assert _wait_for(lambda: _statuses(db, SESSION_A) == {"running": 1, "pending": 1}), (
            f"session A must own running+pending work: {_statuses(db, SESSION_A)}"
        )
        assert _wait_for(lambda: _statuses(db, SESSION_B) == {"running": 1, "pending": 1}), (
            f"session B must own running+pending work: {_statuses(db, SESSION_B)}"
        )

        # Execution groups register asynchronously: the job reaches "running"
        # at claim, and child_pgid is written later by the harness launch
        # callback. Wait for the actual registered group instead of reading it
        # the instant the status assertion passes. Recorded as soon as each
        # session registers, so teardown covers it even on a later failure.
        assert _wait_for(lambda: _child_pgids(db, SESSION_A)), (
            f"session A must register its execution group: {_child_pgids(db, SESSION_A)}"
        )
        child_pgids.update(_child_pgids(db, SESSION_A))
        assert _wait_for(lambda: _child_pgids(db, SESSION_B)), (
            f"session B must register its execution group: {_child_pgids(db, SESSION_B)}"
        )
        child_pgids.update(_child_pgids(db, SESSION_B))
        pgids_a = _child_pgids(db, SESSION_A)
        pgids_b = _child_pgids(db, SESSION_B)
        assert not (pgids_a & pgids_b), "the two runs must own distinct groups"
        for pgid in pgids_a | pgids_b:
            assert _live_group(pgid), f"execution group {pgid} must be live before shutdown"

        dispatchers_a = _children(session_a.pid)
        assert dispatchers_a, "session A must own a launched dispatcher"

        reply = _shutdown(session_a, 2)
        assert "error" not in reply, reply
        result = reply["result"]
        assert result["mode"] == "off"
        assert isinstance(result["text"], str) and result["text"].strip()

        # A's owned work is terminal: nothing left running or pending.
        assert _wait_for(lambda: not (set(_statuses(db, SESSION_A)) & {"running", "pending"})), (
            f"session A work must be terminal: {_statuses(db, SESSION_A)}"
        )
        assert set(_statuses(db, SESSION_A)) <= {"failed", "skipped"}

        # The cancellation is recorded as a requested cancellation, not a crash:
        # the core's own report path classifies A's run that way.
        report = subprocess.run(
            [
                sys.executable, "-m", "orchestra", "session-return",
                "--session-id", SESSION_A, "--run-id", run_a,
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert report.returncode == 0, report.stderr
        assert json.loads(report.stdout)["return"]["category"] == "cancelled_by_request"

        # A's owned execution groups and dispatcher are verifiably gone.
        assert _wait_for(lambda: all(not _live_group(p) for p in pgids_a), 30), (
            f"session A execution groups must be gone: "
            f"{ {p: sorted(_live_group(p)) for p in pgids_a} }"
        )
        assert _wait_for(lambda: all(not _live_group(p) for p in dispatchers_a), 30), (
            "session A's dispatcher must have exited"
        )

        # Isolation: session B's work, execution, and dispatcher are untouched.
        assert _statuses(db, SESSION_B) == {"running": 1, "pending": 1}, (
            f"the other session must be untouched: {_statuses(db, SESSION_B)}"
        )
        assert all(_live_group(p) for p in pgids_b), "session B execution must still run"
        assert _children(session_b.pid), "session B's dispatcher must still run"

        # A refuses new admission once it has shut down.
        _send(
            session_a,
            {
                "kind": "request",
                "id": 3,
                "operation": "dispatch",
                "arguments": {"goal": "after shutdown", "role": "builder"},
            },
        )
        before = _rows(db, SESSION_A)
        refused = _read_reply(session_a, 3)
        assert "error" in refused and "shutting down" in refused["error"], refused
        assert _rows(db, SESSION_A) == before, "a refused dispatch must not add work"

        # The operation is repeatable per session: B shuts down the same way.
        reply_b = _shutdown(session_b, 2)
        assert "error" not in reply_b, reply_b
        assert reply_b["result"]["mode"] == "off"
        assert _wait_for(lambda: not (set(_statuses(db, SESSION_B)) & {"running", "pending"})), (
            f"session B work must be terminal: {_statuses(db, SESSION_B)}"
        )
        assert _wait_for(lambda: all(not _live_group(p) for p in pgids_b), 30), (
            "session B execution groups must be gone after its own shutdown"
        )
        assert _wait_for(lambda: not _children(session_b.pid), 30), (
            "session B's dispatcher must have exited"
        )
    finally:
        # Clean teardown even when the test fails midway: registered worker
        # groups first, then every group of every session this fixture
        # started (dispatchers and workers run in their own process groups).
        for pgid in child_pgids:
            _kill_group(pgid)
        for proc in started:
            _terminate_tree(proc)


def test_shutdown_does_not_wait_for_an_outstanding_native_reply(
    tmp_path: Path,
) -> None:
    """An outstanding parent-context capture is released, never waited on.

    The role opts into native parent context, so Submit parks an admission
    thread on a blocking ``get_parent_context`` capture and the host — this
    test — never answers it. Shutdown must release that waiter and answer on
    its own: the refused dispatch names the shutdown that caused it rather than
    a native timeout, the capture that would resolve late admits no job, and the
    same connection can turn mode back on.
    """
    config = _config_dir(tmp_path)
    env = _env(config, tmp_path)
    db = tmp_path / "state" / "queue.db"

    started: list[subprocess.Popen[bytes]] = []
    try:
        session = _start_session(SESSION_A, env)
        started.append(session)

        _send(
            session,
            {
                "kind": "request",
                "id": 1,
                "operation": "dispatch",
                "arguments": {"goal": "needs parent context", "role": "contextual"},
            },
        )
        # Core has asked the host for the capture and its admission thread is
        # now parked on it. The capture stays outstanding for the rest of the
        # test: no ``native_result`` is sent for it until after the shutdown.
        capture = _read_native_context(session)
        capture_id = capture["id"]
        assert isinstance(capture_id, str) and capture_id, capture

        _send(session, {"kind": "request", "id": 2, "operation": "shutdown", "arguments": {}})
        # Shutdown releases and joins the parked admission before replying.
        refused = _read_reply(session, 1, timeout=NATIVE_REPLY_BOUND)
        reply = _read_reply(session, 2, timeout=NATIVE_REPLY_BOUND)
        assert "error" not in reply, reply
        assert reply["result"]["mode"] == "off"
        assert "error" in refused, refused
        assert "shutting down" in refused["error"], refused
        assert "timed out" not in refused["error"], refused
        assert _rows(db, SESSION_A) == [], (
            f"a released capture must admit no job: {_rows(db, SESSION_A)}"
        )

        # A host result that arrives late is inert: the capture it would resolve
        # was already released, so it neither admits a job nor starts work.
        _send(
            session,
            {
                "kind": "native_result",
                "id": capture_id,
                "accepted": True,
                "data": {"text": "late parent context"},
            },
        )
        _send(session, {"kind": "request", "id": 3, "operation": "snapshot", "arguments": {}})
        snapshot = _read_reply(session, 3, timeout=NATIVE_REPLY_BOUND)
        assert "error" not in snapshot, snapshot
        assert snapshot["result"]["jobs"] == [], snapshot["result"]
        assert snapshot["result"]["open_admissions"] == [], snapshot["result"]
        assert _rows(db, SESSION_A) == [], (
            f"a late native result must admit no job: {_rows(db, SESSION_A)}"
        )

        # Turning Orchestra back on does not resurrect the cancelled admission.
        _send(
            session,
            {
                "kind": "request",
                "id": 4,
                "operation": "mode",
                "arguments": {"mode": "on"},
            },
        )
        turned = _read_reply(session, 4, timeout=NATIVE_REPLY_BOUND)
        assert turned["result"]["mode"] == "on", turned
        assert _rows(db, SESSION_A) == []
    finally:
        for proc in started:
            _terminate_tree(proc)


def test_shutdown_leaves_untracked_work_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jobs from an earlier connection are not part of this cleanup."""
    from orchestra.config import load_orchestra_config
    from orchestra.queue import JobQueue
    from orchestra.session import SessionRuntime

    config_dir = _config_dir(tmp_path)
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(config_dir))
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT / "src"))
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "pi-sessions"))

    config = load_orchestra_config()
    queue = JobQueue(Path(config.runtime.state_dir) / "queue.db")
    frames: list[dict[str, Any]] = []
    runtime = SessionRuntime(
        queue=queue,
        parent_session=SESSION_A,
        state_dir=config.runtime.state_dir,
        prompts=config.prompts,
        send=frames.append,
        mode="on",
        config=config,
    )
    try:
        # One running job attributed to a dispatcher that left no lifetime lock:
        # its death cannot be proven, so the shared path retains it rather than
        # finalizing or signalling on a guess.
        queue.add_job(
            run_id="run:1",
            parent_session=SESSION_A,
            role="builder",
            model="m1",
        )
        claimed = queue.claim_next(
            global_limit=4, per_session_limit=2, run_id="run:1",
            dispatcher_token="unknown-dispatcher",
        )
        assert claimed is not None
        reply = runtime.handle(
            {"kind": "request", "id": "shut", "operation": "shutdown", "arguments": {}}
        )
        assert reply is not None
        assert reply["result"]["mode"] == "off", reply
        assert queue.get_job(claimed.job_id).status == "running"
        assert not (config.runtime.state_dir / "stops").exists()
    finally:
        runtime.close()
        queue.close()
