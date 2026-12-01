"""Connected live-view workflow: real Submit + SQLite + execution.

This is the end-to-end acceptance evidence for the live-view feature that the
per-slice tests could not pin: an actual dispatch of an auto-verified builder
whose automatic verifier is queued by Submit itself, executed by the real
independent dispatcher worker, while live view auto-opens an OWN viewer for
EACH job on its OWN native (``get_state``-confirmed) session and autocloses it
per the master-switch policy.

Boundaries (mirrors ``test_session_execution.py``):
* REAL :class:`JobQueue` / SQLite — ownership, dependency, and terminal state
  are read back from the database, never from fakes.
* REAL ``submit`` — the verifier is the automatic Submit follow-up, a dependent
  job of the same run (not a manually inserted unrelated row).
* REAL independent ``__run`` worker subprocess driving the dispatcher.
* Controlled Pi RPC stub for execution + the native ``get_state`` identity, so
  no live model / network / credentials / cmux tab is ever touched.
* A controlled ``liveview_factory`` injects the REAL :class:`LiveView`
  coordinator over fake renderer + presentation adapters, so the trusted
  native-identity frames that the worker emits over the real notify channel
  open/close exactly the viewers this session created — no real cmux.

What each test pins:
* an auto-verified dispatch yields TWO separate native identities and TWO
  separately-owned viewers (the builder's and the automatic verifier's), each
  opened on the auto/wait path;
* one consolidated native acceptance (dispatch ack) and one consolidated report
  for the run, with the persisted end state read from SQLite;
* the completion autoclose policy applied to each OWN viewer on success and on a
  non-success, including the verifier's own viewer being kept open when a
  non-success is retained for inspection.

Manual (on-demand) retention is proven in ``test_liveview_manual_policy.py`` and
is intentionally NOT duplicated here.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from orchestra import session as session_mod
from orchestra.config import load_orchestra_config
from orchestra.liveview import (
    CallerContext,
    LiveView,
    LiveViewSettings,
    ViewerHandle,
)
from orchestra.queue import JobQueue

REPO_ROOT = Path(__file__).resolve().parents[1]
PARENT = "pi:LIVEFLOW"

# Environment the live worker leaks into a test run; a connected dispatch and a
# worker subprocess both read these, so every test strips them and re-sets the
# ones it actually needs. Leaving ORCHESTRA_DISPATCH_BUDGET set would trip the
# no-nested-dispatch guard and fail the in-process submit closed.
_LEAKED_ENV = (
    "ORCHESTRA_DISPATCH_BUDGET",
    "ORCHESTRA_CONFIG",
    "PYTHONPATH",
    "PI_SESSION_ID",
    "PI_SESSION_FILE",
    "CMUX_WORKSPACE_ID",
    "CMUX_SURFACE_ID",
)


# --- controlled adapters (no cmux, no node) ---------------------------------


class FakeRenderer:
    """Records the confirmed source each viewer is opened on (no real node)."""

    def __init__(self) -> None:
        self.command_for: list[Path] = []
        self.wait_for: list[bool] = []
        self.status_files: list[Path] = []

    def available(self) -> tuple[bool, str]:
        return (True, "")

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        # The connected auto path always supplies a confirmed path, so this
        # arbitrary-source branch is never exercised here; keep it fail-fast.
        return (None, f"no saved source for {session_id!r}")

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        self.command_for.append(source)
        self.wait_for.append(wait)
        if status_file is not None:
            self.status_files.append(status_file)
        argv = ("node", "viewer.mjs", str(source))
        return (argv + ("--wait",)) if wait else argv


class FakePresentation:
    """Records opens/closes and maps each created surface to its command."""

    def __init__(self) -> None:
        self._counter = 0
        self.open_calls: list[tuple[str, tuple[str, ...], bool]] = []
        self.titles: list[str] = []
        self.surface_for_command: dict[tuple[str, ...], str] = {}
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        return (True, "pane-uuid")

    def open(
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self._counter += 1
        surface = f"surface-{self._counter}-uuid"
        self.open_calls.append((pane, command, follow_focus))
        self.titles.append(title)
        self.surface_for_command[command] = surface
        return (ViewerHandle(session_id="", surface_id=surface, pane=pane), "")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        self.closed.append(handle)
        return (True, "")


# --- real-checkout / worker fixtures ----------------------------------------


def _clean_worker_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    config_dir: Path,
    pi_sessions: Path,
    session_file_dir: Path,
    fail_suffix: str,
    delay: float,
    verdict_suffix: str = "",
) -> None:
    for var in _LEAKED_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(config_dir))
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT / "src"))
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(pi_sessions))
    # Read by the controlled Pi stub, launched by the real worker subprocess.
    monkeypatch.setenv("FAKE_PI_SESSION_FILE_DIR", str(session_file_dir))
    monkeypatch.setenv("FAKE_PI_FAIL_SUFFIX", fail_suffix)
    monkeypatch.setenv("FAKE_PI_VERDICT_SUFFIX", verdict_suffix)
    monkeypatch.setenv("FAKE_PI_DELAY", str(delay))


def _write_config(
    tmp_path: Path,
    *,
    autoclose: bool,
    autoclose_error: bool,
    delay: float,
) -> Path:
    """Config with an auto-verified builder + a single auto-enabled verifier.

    Submit turns a builder dispatch into builder(seq 1) + verifier(seq 2,
    dependent on builder) in ONE run — the genuine automatic-verifier workflow.
    """
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 60\nsoft_timeout: 50\nturn_limit: 20\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n"
        "liveview_enabled: true\nliveview_follow_focus: true\n"
        f"liveview_autoclose: {'true' if autoclose else 'false'}\n"
        f"liveview_autoclose_error: {'true' if autoclose_error else 'false'}\n",
        encoding="utf-8",
    )
    fake_pi = tmp_path / "fake-pi"
    fake_pi.write_text(_FAKE_PI, encoding="utf-8")
    fake_pi.chmod(0o755)
    (d / "harnesses.yaml").write_text(
        f'pi:\n  harness: pi\n  command: ["{fake_pi}"]\n', encoding="utf-8"
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: manual\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: true\n"
        "  verifier:\n    enabled: auto\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Verify.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "pi-sessions").mkdir()
    (tmp_path / "session-files").mkdir()
    return d


# A controlled Pi RPC stub. It confirms its native identity via the ``get_state``
# reply the harness requests after launching, so each job reports a distinct
# native session id/path derived from its ``--session-id`` (orchestra-worker-
# <run_id>:<sequence>). The builder is sequence 1, the Submit-queued verifier is
# sequence 2, so the two jobs get separate native identities. When the session id
# ends with FAKE_PI_FAIL_SUFFIX the stub reports an aborted settlement, turning
# that job into an authoritative non-success.
_FAKE_PI = """\
#!/usr/bin/env python3
import json, os, sys, time

sid = ""
argv = sys.argv[1:]
for i, tok in enumerate(argv):
    if tok == "--session-id" and i + 1 < len(argv):
        sid = argv[i + 1]

delay = float(os.environ.get("FAKE_PI_DELAY", "0.2"))
fail_suffix = os.environ.get("FAKE_PI_FAIL_SUFFIX", "")
verdict_suffix = os.environ.get("FAKE_PI_VERDICT_SUFFIX", "")
session_dir = os.environ.get("FAKE_PI_SESSION_FILE_DIR", "/tmp")
session_file = os.path.join(session_dir, sid.replace(":", "_") + ".jsonl")


def emit(obj):
    sys.stdout.write(json.dumps(obj) + chr(10))
    sys.stdout.flush()


for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    m = json.loads(raw)
    t = m.get("type")
    if t == "prompt":
        time.sleep(delay)
        emit({"id": m.get("id", "prompt-1"), "type": "response", "success": True})
    elif t == "get_state":
        aborted = bool(fail_suffix) and sid.endswith(fail_suffix)
        emit({"id": m.get("id"), "type": "response", "success": True,
              "data": {"sessionId": sid, "sessionFile": session_file}})
        emit({"type": "agent_settled", "aborted": aborted})
    elif t == "get_last_assistant_text":
        # A verdict-failure session settles cleanly (exit/success) but returns a
        # heading-style FAILED verdict as its final answer text.
        if verdict_suffix and sid.endswith(verdict_suffix):
            text = "## Verification Verdict: FAILED\\n\\nfound 3 critical issues"
        else:
            text = "ok " + sid
        emit({"id": m.get("id"), "type": "response",
              "command": "get_last_assistant_text",
              "data": {"text": text}})
"""


def _wait_for(cond: Any, timeout: float = 40.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return bool(cond())


def _job_statuses(db: Path, run_id: str) -> dict[str, tuple[str, str]]:
    if not db.exists():
        return {}
    import sqlite3

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT job_id, role, status FROM jobs WHERE run_id = ? ORDER BY sequence",
            (run_id,),
        ).fetchall()
    finally:
        conn.close()
    return {str(jid): (role, str(status)) for jid, role, status in rows}


class _Send:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def __call__(self, message: dict[str, Any]) -> None:
        with self._lock:
            self.sent.append(message)

    def find(self, kind: str, operation: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            for m in self.sent:
                if m.get("kind") == kind and (
                    operation is None or m.get("operation") == operation
                ):
                    return m
        return None


class Workflow:
    """Real submit + SQLite + worker, with a fake-adapter live view injected."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        autoclose: bool,
        autoclose_error: bool,
        fail_suffix: str = "",
        verdict_suffix: str = "",
        delay: float = 0.2,
    ) -> None:
        self.tmp = tmp_path
        config_dir = _write_config(
            tmp_path, autoclose=autoclose, autoclose_error=autoclose_error, delay=delay
        )
        _clean_worker_env(
            monkeypatch,
            config_dir=config_dir,
            pi_sessions=tmp_path / "pi-sessions",
            session_file_dir=tmp_path / "session-files",
            fail_suffix=fail_suffix,
            verdict_suffix=verdict_suffix,
            delay=delay,
        )
        self.config = load_orchestra_config()
        self.db = Path(self.config.runtime.state_dir) / "queue.db"
        self.queue = JobQueue(self.db)
        self.sender = _Send()
        self.renderer = FakeRenderer()
        self.presentation = FakePresentation()
        self.view = LiveView(
            LiveViewSettings(
                enabled=True,
                follow_focus=True,
                autoclose=autoclose,
                autoclose_error=autoclose_error,
            ),
            self.renderer,
            self.presentation,
            CallerContext("3", "34"),
        )
        self.runtime = session_mod.SessionRuntime(
            queue=self.queue,
            parent_session=PARENT,
            state_dir=self.config.runtime.state_dir,
            prompts=self.config.prompts,
            send=self.sender,
            mode="on",
            interval=1.0,
            config=self.config,
            liveview_factory=lambda _cfg: self.view,
        )

    def close(self) -> None:
        with suppress(Exception):
            self.runtime.close()
        with suppress(Exception):
            self.queue.close()

    def dispatch(self, *, task_label: str | None = None) -> dict[str, Any]:
        """Dispatch a builder; submit queues the dependent auto verifier.

        Returns the consolidated dispatch ack (native acceptance).
        """
        arguments: dict[str, Any] = {"goal": "implement the feature"}
        if task_label is not None:
            arguments["taskLabel"] = task_label
        reply = self.runtime.handle(
            {
                "kind": "request",
                "id": "d1",
                "operation": "dispatch",
                "arguments": arguments,
            }
        )
        assert reply is None, "dispatch reply is out-of-band"
        ack_ok = _wait_for(
            lambda: any(
                m.get("kind") == "reply" and m.get("id") == "d1" and "result" in m
                for m in self.sender.sent
            )
        )
        assert ack_ok, f"dispatch ack never arrived: {self.sender.sent}"
        ack = next(
            m for m in self.sender.sent
            if m.get("kind") == "reply" and m.get("id") == "d1" and "result" in m
        )
        result = ack["result"]
        assert isinstance(result, dict)
        return result

    def await_two_viewers(self) -> None:
        assert _wait_for(lambda: len(self.presentation.open_calls) >= 2), (
            f"expected two auto-opened viewers (builder + verifier); "
            f"got {len(self.presentation.open_calls)}"
        )

    def await_terminal(self, run_id: str) -> dict[str, tuple[str, str]]:
        """Poll the durable rows over a fresh connection until all jobs settle.

        The originating connection's snapshot is read on the evaluator thread;
        this reads SQLite directly so the assertion reflects the persisted end
        state the worker wrote, not a cached view.
        """
        terminal = {"succeeded", "failed", "skipped"}

        def settled() -> bool:
            rows = _job_statuses(self.db, run_id)
            return bool(rows) and all(st in terminal for _role, st in rows.values())

        assert _wait_for(settled), "owned jobs never reached terminal"
        return _job_statuses(self.db, run_id)

    def await_report(self) -> dict[str, Any]:
        assert _wait_for(
            lambda: self.sender.find("native_request", "deliver_report") is not None
        ), f"no consolidated report delivered: {[m.get('operation') for m in self.sender.sent]}"
        frame = self.sender.find("native_request", "deliver_report")
        assert frame is not None
        report = frame["arguments"]["report"]
        assert isinstance(report, dict)
        return report


def _confirmed_sources(presentation: FakePresentation) -> list[str]:
    return [cmd[2] for _pane, cmd, _follow in presentation.open_calls]


# --- tests ------------------------------------------------------------------


def test_auto_verifier_each_gets_own_viewer_and_consolidated_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Builder + automatic verifier each own a separate viewer; one return.

    This is the dedicated automatic-verifier own-viewer evidence: it drives the
    ACTUAL normal workflow (Submit-queued dependent verifier, real worker), not
    manually inserted unrelated rows.
    """
    w = Workflow(tmp_path, monkeypatch, autoclose=False, autoclose_error=False)
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        assert run_id, "native acceptance must carry a run id"

        # Both the builder and the verifier auto-open exactly one viewer each.
        w.await_two_viewers()
        assert len(w.presentation.open_calls) == 2

        # Each opened on the auto (wait) path with focus following the setting.
        assert w.renderer.wait_for == [True, True]
        assert all(follow is True for _pane, _cmd, follow in w.presentation.open_calls)

        # Separate native identity + separately owned viewer per job.
        sources = _confirmed_sources(w.presentation)
        assert len(set(sources)) == 2, f"two distinct confirmed sources expected: {sources}"
        surfaces = set(w.presentation.surface_for_command.values())
        assert len(surfaces) == 2, "each viewer owns a distinct surface"

        # The run really holds a builder and a verifier job (persisted).
        statuses = w.await_terminal(run_id)
        roles = [role for _jid, (role, _st) in statuses.items()]
        assert "builder" in roles and "verifier" in roles, statuses

        # One consolidated return covering both jobs.
        report = w.await_report()
        assert report["run_ids"] == [run_id], "exactly one run in the consolidated return"
        job_roles = [job["role"] for job in report["jobs"]]
        assert job_roles.count("builder") >= 1
        assert job_roles.count("verifier") == 1
        assert report["category"] == "all_succeeded"

        # Accept the delivery; the run is reported once and persisted reported.
        deliver = w.sender.find("native_request", "deliver_report")
        assert deliver is not None
        w.runtime.handle(
            {"kind": "native_result", "id": deliver["id"], "accepted": True}
        )
        assert _wait_for(
            lambda: run_id in w.queue.snapshot(PARENT).reported_run_ids
        ), "run must be recorded as reported"

        # autoclose disabled: neither viewer is closed.
        assert w.presentation.closed == []
    finally:
        w.close()


def test_auto_verifier_success_autocloses_both_owned_viewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On success with autoclose on, EACH auto viewer (incl. verifier's) closes."""
    w = Workflow(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        w.await_two_viewers()
        w.await_report()
        w.await_terminal(run_id)

        statuses = _job_statuses(w.db, run_id)
        assert statuses and all(
            st == "succeeded" for _role, st in statuses.values()
        )
        assert _wait_for(lambda: len(w.presentation.closed) == 2), (
            f"both auto viewers should autoclose on success; closed "
            f"{len(w.presentation.closed)}"
        )
        closed_surfaces = {h.surface_id for h in w.presentation.closed}
        assert closed_surfaces == set(w.presentation.surface_for_command.values())
    finally:
        w.close()


def test_auto_verifier_nonsuccess_retains_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hard non-success in a run retains EVERY automatic viewer in that run.

    Owner-settled policy: the run's outcome drives the close policy for every
    eligible automatic viewer, not each job's own status. The verifier
    (sequence 2) is forced to an authoritative non-success while the builder
    succeeds. With ``liveview_autoclose=true`` and ``liveview_autoclose_error=
    false`` the run failed, so BOTH the succeeded builder viewer and the failed
    verifier viewer are retained for inspection -- a succeeded builder is kept
    open because its sibling failed. The builder's OWN footer still reports its
    own ``succeeded`` outcome (no relabel).
    """
    # The native session id sanitizes a job id's colon to a dash, so the
    # Submit-queued verifier (sequence 2) runs under a session id ending "-2";
    # force only that job to an authoritative non-success.
    w = Workflow(
        tmp_path,
        monkeypatch,
        autoclose=True,
        autoclose_error=False,
        fail_suffix="-2",
    )
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        w.await_two_viewers()
        statuses = w.await_terminal(run_id)
        builder_terminal = [st for _jid, (role, st) in statuses.items() if role == "builder"]
        verifier_terminal = [st for _jid, (role, st) in statuses.items() if role == "verifier"]
        assert builder_terminal == ["succeeded"], statuses
        assert verifier_terminal and verifier_terminal[0] != "succeeded", statuses

        # The run failed, so NO automatic viewer in it closes (error flag off).
        # With the error flag off nothing closes regardless of timing, so a
        # settled run keeps both automatic viewers open for inspection.
        assert w.presentation.closed == [], (
            f"a failed run retains every automatic viewer; closed "
            f"{[h.surface_id for h in w.presentation.closed]}"
        )
        # The succeeded builder's OWN footer stays its own outcome (no relabel).
        builder_footer = next(
            p for p in w.renderer.status_files
            if json.loads(p.read_text())["session_id"].endswith("-1")
        )
        assert json.loads(builder_footer.read_text())["status"] == "succeeded"
    finally:
        w.close()


def test_auto_verifier_reported_failure_verdict_retains_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verifier that exits 0 but reports a FAILED verdict retains the whole run.

    This is the connected repro the process-status-only closure got wrong: the
    Submit-queued verifier settles successfully (queue status 'succeeded') yet
    its final answer is a heading-style ``## Verification Verdict: FAILED``.
    The advisory report category becomes ``verification_disagreement``; the
    builder's own footer stays its own ``succeeded`` outcome while the
    verifier's footer reports ``reported_failure``; and because the RUN failed,
    BOTH automatic viewers are retained under autoclose-on/error-off -- even
    though each job's queue status is 'succeeded'.
    """
    w = Workflow(
        tmp_path,
        monkeypatch,
        autoclose=True,
        autoclose_error=False,
        verdict_suffix="-2",
    )
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        w.await_two_viewers()
        statuses = w.await_terminal(run_id)
        # Queue statuses are unchanged: BOTH jobs succeeded (no state flip).
        assert all(st == "succeeded" for _role, st in statuses.values()), statuses

        # The advisory report catches the reported failure via the shared parser.
        report = w.await_report()
        assert report["category"] == "verification_disagreement"

        # The run failed on the reported verdict, so NO automatic viewer closes.
        assert w.presentation.closed == [], (
            f"a reported-failure run retains every automatic viewer; closed "
            f"{[h.surface_id for h in w.presentation.closed]}"
        )

        # Each job keeps its OWN footer outcome: builder succeeded, verifier
        # shows the reported-failure display label (not a relabel to 'failed').
        by_session = {
            json.loads(p.read_text())["session_id"]: json.loads(p.read_text())["status"]
            for p in w.renderer.status_files
        }
        builder_footer = next(v for k, v in by_session.items() if k.endswith("-1"))
        verifier_footer = next(v for k, v in by_session.items() if k.endswith("-2"))
        assert builder_footer == "succeeded", by_session
        assert verifier_footer == "reported_failure", by_session
    finally:
        w.close()


def test_auto_verifier_reported_failure_verdict_closes_when_error_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same reported-failure run closes BOTH viewers when the error flag is on."""
    w = Workflow(
        tmp_path,
        monkeypatch,
        autoclose=True,
        autoclose_error=True,
        verdict_suffix="-2",
    )
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        w.await_two_viewers()
        statuses = w.await_terminal(run_id)
        assert all(st == "succeeded" for _role, st in statuses.values()), statuses
        assert _wait_for(lambda: len(w.presentation.closed) == 2), (
            f"a failed run with the error flag on closes every automatic viewer; "
            f"closed {len(w.presentation.closed)}"
        )
        closed_surfaces = {h.surface_id for h in w.presentation.closed}
        assert closed_surfaces == set(w.presentation.surface_for_command.values())
    finally:
        w.close()


def test_connected_env_is_cleaned_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaked dispatch marker must not survive into a connected workflow.

    Reproduces the real worker-env leak: with the nested-dispatch marker present
    Submit fails closed. The workflow fixture must strip it so a connected
    dispatch actually submits.
    """
    monkeypatch.setenv("ORCHESTRA_DISPATCH_BUDGET", "1")
    monkeypatch.setenv("ORCHESTRA_CONFIG", "/nonexistent/from/parent")
    w = Workflow(tmp_path, monkeypatch, autoclose=False, autoclose_error=False)
    try:
        assert "ORCHESTRA_DISPATCH_BUDGET" not in os.environ
        ack = w.dispatch()
        assert ack["run_id"]
    finally:
        w.close()


# --- tab titles through the real submit + worker + controlled cmux ----------


def test_auto_verifier_titles_share_task_label_roles_differ_without_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The builder and its automatic verifier of one run each title with the SAME
    # human task label and only their differing role; no session/job id appears.
    w = Workflow(tmp_path, monkeypatch, autoclose=False, autoclose_error=False)
    try:
        ack = w.dispatch(task_label="Ship the widget")
        run_id = ack["run_id"]
        job_ids = [job["job_id"] for job in ack["jobs"]]
        w.await_two_viewers()

        assert sorted(w.presentation.titles) == sorted(
            ["builder \u00b7 Ship the widget", "verifier \u00b7 Ship the widget"]
        )
        for title in w.presentation.titles:
            assert run_id not in title
            for job_id in job_ids:
                assert job_id not in title
            assert "orchestra-worker" not in title
    finally:
        w.close()


def test_auto_verifier_titles_goal_fallback_without_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With no taskLabel both roles title with the shortened assignment goal.
    w = Workflow(tmp_path, monkeypatch, autoclose=False, autoclose_error=False)
    try:
        ack = w.dispatch()
        run_id = ack["run_id"]
        w.await_two_viewers()

        assert sorted(w.presentation.titles) == sorted(
            ["builder \u00b7 implement the feature", "verifier \u00b7 implement the feature"]
        )
        for title in w.presentation.titles:
            assert run_id not in title and "orchestra-worker" not in title
    finally:
        w.close()
