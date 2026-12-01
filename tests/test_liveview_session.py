"""Connected live-view integration through the real core session runtime.

Exercises the core->coordinator->adapter wiring end to end against a REAL
SQLite-backed :class:`JobQueue` and the REAL :class:`LiveView` coordinator, with
controlled (fake) renderer and presentation adapters so no actual cmux tab or
node process is ever launched. A controlled ``liveview_factory`` injects that
coordinator; the native identity frames are the exact shape the worker→connection
channel emits (the transport itself is proven in ``test_liveview_transport.py``).

Covered behaviours of this slice:
* an owned, active job's identity frame auto-opens exactly one viewer on the
  trusted confirmed path with wait intent;
* authoritative terminal transitions autoclose/retain exactly that viewer per
  the master-switch policy;
* automatic opening is gated by ``liveview_enabled`` while on-demand remains
  available;
* unknown/foreign/malformed identity frames and already-terminal races open
  nothing;
* an unavailable view warns once, never per job, and never changes job outcome;
* on-demand opening resolves a native path (fail-fast when unreadable) and the
  on-demand action requires no confirmed path;
* no view action runs after the originating session closes.
"""

from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from typing import Any, Literal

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
PARENT = "pi:LV1"
RUN = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


# --- controlled adapters (no cmux / no node) --------------------------------


class FakeRenderer:
    def __init__(
        self,
        *,
        available: bool = True,
        reason: str = "",
        resolved_source: Path | None = None,
    ) -> None:
        self.available_flag = available
        self.reason = reason
        # When set, an arbitrary on-demand source resolves to this path (so a
        # requested viewer can open); default None keeps the fail-fast contract.
        self.resolved_source = resolved_source
        self.command_for: list[Path] = []
        self.wait_for: list[bool] = []
        self.status_files: list[Path] = []
        # Every native session id the coordinator asked to resolve, in call
        # order. Lets a test prove WHICH session a request opened (the resolved
        # child worker id vs. the parent), independent of the returned path.
        self.resolved_for: list[str] = []

    def available(self) -> tuple[bool, str]:
        return (self.available_flag, self.reason)

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        self.resolved_for.append(session_id)
        if self.resolved_source is not None:
            return (self.resolved_source, "")
        # On-demand path: report nothing readable so a missing source fails fast.
        return (None, f"no saved session source found for {session_id!r}")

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
    def __init__(self, *, probe_ok: bool = True, detail: str = "pane-uuid") -> None:
        self.probe_ok = probe_ok
        self.detail = detail
        self.probe_calls = 0
        self.open_calls: list[tuple[str, tuple[str, ...], bool]] = []
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        self.probe_calls += 1
        return (self.probe_ok, self.detail)

    def open(
        self, pane: str, command: tuple[str, ...], follow_focus: bool
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
        surface = f"surface-{len(self.open_calls)}-uuid"
        return (ViewerHandle(session_id="", surface_id=surface, pane=pane), "")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        self.closed.append(handle)
        return (True, "")


class FailingOpenPresentation(FakePresentation):
    """Presentation that probes OK but whose cmux ``open`` fails first.

    Models an operational cmux failure during automatic opening: ``probe``
    succeeds, then the first ``fail_count`` ``open`` calls return no handle with
    an actionable reason. After that it delegates to the working parent so a
    later valid frame proves the runtime keeps processing.
    """

    def __init__(self, *, reason: str, fail_count: int = 1) -> None:
        super().__init__()
        self.reason = reason
        self.fail_count = fail_count

    def open(
        self, pane: str, command: tuple[str, ...], follow_focus: bool
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
        if len(self.open_calls) <= self.fail_count:
            return (None, self.reason)
        return super().open(pane, command, follow_focus)


class BlockingPresentation(FakePresentation):
    """A presentation adapter whose cmux ``open`` blocks until released.

    Used to prove a slow native viewer open never blocks the evaluation path:
    ``open`` signals ``entered`` then waits on ``release`` while still holding
    the coordinator's ``_liveview_lock`` (the real on-demand open holds it across
    the blocking cmux call). Nothing else contends on ``_liveview_lock``, so any
    progress the test observes on the evaluator/host-read side proves the live-
    view path is NOT holding the *evaluation* lock.
    """

    def __init__(self, *, entered: threading.Event, release: threading.Event) -> None:
        super().__init__()
        self._entered = entered
        self._release = release

    def open(
        self, pane: str, command: tuple[str, ...], follow_focus: bool
    ) -> tuple[ViewerHandle | None, str]:
        self._entered.set()
        assert self._release.wait(5.0), "cmux open was never released"
        return super().open(pane, command, follow_focus)


# --- fixtures ---------------------------------------------------------------


def _config_dir(tmp_path: Path) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 300\nsoft_timeout: 240\nturn_limit: 60\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n"
        "liveview_enabled: true\nliveview_follow_focus: true\n"
        "liveview_autoclose: false\nliveview_autoclose_error: false\n",
        encoding="utf-8",
    )
    (d / "harnesses.yaml").write_text(
        'pi:\n  harness: pi\n  command: ["pi"]\n'
        'shell:\n  harness: shell\n  command: ["sh"]\n',
        encoding="utf-8",
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: manual\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n"
        "  cmd:\n    enabled: manual\n    harness_config: shell\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Run.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


class Harness:
    """A real session runtime over real SQLite with an injected fake-adapter view."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        presentation: FakePresentation | None = None,
        **settings: bool,
    ) -> None:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
        self.config = load_orchestra_config()
        self.queue = JobQueue(Path(self.config.runtime.state_dir) / "queue.db")
        self.sent: list[dict[str, Any]] = []
        self.renderer = FakeRenderer()
        self.presentation = presentation if presentation is not None else FakePresentation()
        eff = {
            "enabled": True,
            "follow_focus": True,
            "autoclose": False,
            "autoclose_error": False,
        }
        eff.update(settings)
        view_settings = LiveViewSettings(
            enabled=eff["enabled"],
            follow_focus=eff["follow_focus"],
            autoclose=eff["autoclose"],
            autoclose_error=eff["autoclose_error"],
        )
        # The injected factory builds the REAL coordinator over the fakes so the
        # full policy path runs while native tab operations stay controlled.
        view = LiveView(view_settings, self.renderer, self.presentation, CallerContext("3", "34"))
        self.view = view
        self.runtime = session_mod.SessionRuntime(
            queue=self.queue,
            parent_session=PARENT,
            state_dir=self.config.runtime.state_dir,
            prompts=self.config.prompts,
            send=self.sent.append,
            mode="on",
            config=self.config,
            liveview_factory=lambda _cfg: view,
        )

    def add_job(self, *, parent: str = PARENT, run: str = RUN, role: str = "builder") -> str:
        return self.queue.add_job(run_id=run, parent_session=parent, role=role, model="m1").job_id

    def identity(self, job_id: str, *, run_id: str = RUN, native_id: str | None = None,
                 native_file: str | None = "/tmp/orchestra-worker-job.jsonl") -> None:
        frame: dict[str, Any] = {
            "type": "session_identity",
            "run_id": run_id,
            "job_id": job_id,
            "native_session_id": native_id or f"native-{job_id}",
            "native_session_file": native_file,
        }
        self.runtime._consume_notify_line(json.dumps(frame))

    def lifecycle(self, job_id: str, status: str) -> None:
        self.runtime._consume_notify_line(
            json.dumps({"run_id": RUN, "job_id": job_id, "status": status})
        )

    def start(self, run: str = RUN) -> str | None:
        claimed = self.queue.claim_next(run_id=run, global_limit=10, per_session_limit=10)
        return claimed.job_id if claimed else None

    def finish(self, job_id: str, status: Literal["succeeded", "failed"]) -> None:
        # The job must be running before it can be completed (queue contract),
        # so claim it first, mirroring the real claim -> run -> complete order.
        if self.queue.get_job(job_id).status == "pending":
            self.start(self.queue.get_job(job_id).run_id)
        self.queue.complete_job(job_id, status)
        self.runtime.request_evaluation()


# --- identity -> automatic open -> terminal closure -------------------------


def test_identity_autopens_confirmed_path_with_wait_then_autocloses_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    job = h.add_job()
    h.identity(job, native_file="/tmp/confirmed.jsonl")
    assert len(h.presentation.open_calls) == 1  # exactly one viewer opened
    _pane, command, follow = h.presentation.open_calls[0]
    assert command == ("node", "viewer.mjs", "/tmp/confirmed.jsonl", "--wait")  # wait intent
    assert h.renderer.wait_for == [True] and follow is True
    assert h.view.tracked_sessions() == ("native-" + job,)

    # Authoritative terminal success autocloses exactly the created handle.
    opened_handle = h.view.tracked_sessions()
    assert opened_handle
    h.finish(job, "succeeded")
    assert len(h.presentation.closed) == 1
    assert h.presentation.closed[0].pane == "pane-uuid"


def test_terminal_autoclose_master_disabled_retains_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch, autoclose=False)
    job = h.add_job()
    h.identity(job)
    h.finish(job, "succeeded")
    assert h.presentation.closed == []  # master switch off: never close


def test_autoclose_keeps_error_when_error_flag_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    job = h.add_job()
    h.identity(job)
    h.finish(job, "failed")
    assert h.presentation.closed == []  # non-success retained for inspection


def test_autoclose_closes_error_when_error_flag_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    job = h.add_job()
    h.identity(job)
    h.finish(job, "failed")
    assert len(h.presentation.closed) == 1


def test_identity_idempotent_no_duplicate_tab_across_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.identity(job)
    h.identity(job)  # a repeated identity frame must not open a second tab
    h.lifecycle(job, "running")  # unrelated wake changes nothing
    assert len(h.presentation.open_calls) == 1


# --- enabled gating ---------------------------------------------------------


def test_enabled_false_gates_automatic_only_not_on_demand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch, enabled=False)
    job = h.add_job()
    h.identity(job)
    assert h.presentation.open_calls == []  # automatic opening disabled

    # On-demand viewing still works (subject to normal mode/tool controls).
    h.renderer.resolved_source = Path("/tmp/on-demand.jsonl")
    reply = h.runtime.handle({"kind": "request", "id": "lv", "operation": "liveview",
                              "arguments": {"sessionId": "some-native-session"}})
    assert reply is not None and "error" not in reply
    assert len(h.presentation.open_calls) == 1
    assert h.renderer.wait_for[-1] is False  # on-demand never waits


# --- rejection of untrusted identity ----------------------------------------


def test_foreign_job_identity_opens_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    other = h.add_job(parent="pi:OTHER", run="ffffffffffffffffffffffffffffffff")
    h.identity(other, run_id="ffffffffffffffffffffffffffffffff")
    assert h.presentation.open_calls == []


def test_unknown_job_identity_opens_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    h.identity("does-not-exist:1")
    assert h.presentation.open_calls == []


def test_run_mismatch_opens_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.identity(job, run_id="0000000000000000000000000000dead")  # frame run != job run
    assert h.presentation.open_calls == []


def test_malformed_identity_frame_wakes_but_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch)
    h.add_job()
    # Not JSON, then JSON but wrong shape: both must wake without opening a tab.
    h.runtime._consume_notify_line("not-json")
    h.runtime._consume_notify_line("[1,2,3]")
    h.runtime._consume_notify_line('{"type":"session_identity"}')
    assert h.presentation.open_calls == []


def test_identity_after_terminal_opens_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.start()
    h.queue.complete_job(job, "succeeded")  # already terminal before the identity arrives
    h.identity(job)
    assert h.presentation.open_calls == []


# --- availability / warning -------------------------------------------------


def test_unavailable_warns_once_and_never_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h = Harness(tmp_path, monkeypatch)
    h.renderer.available_flag = False
    h.renderer.reason = "renderer unavailable"
    j1 = h.add_job(run=RUN)
    h.identity(j1)
    # A second owned, active job of a different run, to prove no per-job noise.
    j2 = h.add_job(run="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    h.identity(j2, run_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert h.presentation.open_calls == []
    out = capsys.readouterr().err
    assert out.count("renderer unavailable") == 1


def test_failed_automatic_open_is_loud_and_not_enrolled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A presentation that probes OK but whose cmux open fails must emit an
    # actionable stderr diagnostic naming the job and the native session and
    # carrying the actual adapter reason verbatim, enroll no viewer (no fabricated
    # handle), and leave the job outcome and later processing unaffected.
    reason = "cmux could not create the surface"
    h = Harness(
        tmp_path,
        monkeypatch,
        presentation=FailingOpenPresentation(reason=reason, fail_count=1),
    )
    job = h.add_job()
    h.identity(job)

    err = capsys.readouterr().err
    assert "live view failed to open" in err
    assert job in err
    assert f"native-{job}" in err  # native session id from the trusted frame
    assert reason in err  # the actual adapter reason, reported verbatim

    # No fabricated handle and no autoclose enrollment for the failed open.
    assert h.runtime._liveview_native == {}
    assert h.view.tracked_sessions() == ()
    assert h.presentation.closed == []

    # The failed viewer never changes the job outcome: still active (not succeeded).
    assert h.queue.get_job(job).status != "succeeded"

    # A subsequent valid identity frame still auto-opens: the earlier failure did
    # not halt processing nor get hidden behind the once-per-attachment note.
    job2 = h.add_job(run="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    h.identity(job2, run_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert h.view.tracked_sessions() == (f"native-{job2}",)
    assert h.runtime._liveview_native.get(job2) == f"native-{job2}"

    # A real terminal outcome persists and is observed unaffected; reporting stays
    # healthy after the failed open.
    h.finish(job, "succeeded")
    assert h.queue.get_job(job).status == "succeeded"
    status = h.runtime.handle(
        {"kind": "request", "id": "st", "operation": "status", "arguments": {}}
    )
    assert status is not None and "error" not in status


def test_no_cmux_caller_context_is_silently_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch)
    # Replace the runtime's factory with one returning None (no cmux caller context).
    h.runtime._liveview = None
    h.runtime._liveview_built = False
    h.runtime._liveview_factory = lambda _cfg: None
    job = h.add_job()
    h.identity(job)
    assert h.presentation.open_calls == []
    with pytest.raises(ValueError):
        h.runtime._op_liveview({"sessionId": "x"})


# --- on-demand request ------------------------------------------------------


def test_on_demand_requires_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        h.runtime._op_liveview({})
    with pytest.raises(ValueError):
        h.runtime._op_liveview({"sessionId": "   "})


def test_on_demand_missing_source_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    with pytest.raises(ValueError) as exc:
        h.runtime._op_liveview({"sessionId": "no-such-native-session"})
    assert "could not open" in str(exc.value)


# --- on-demand target resolution: job id -> child, never parent --------------


def _child_id(job_id: str) -> str:
    from orchestra.pi_harness import worker_session_id

    return worker_session_id(job_id)


def _open(h: Harness, target: str) -> dict[str, Any]:
    reply = h.runtime.handle(
        {"kind": "request", "id": "lv", "operation": "liveview",
         "arguments": {"sessionId": target}}
    )
    assert reply is not None
    return reply


def test_on_demand_job_id_resolves_to_child_not_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The exact model-facing bug: a job id from the ack/report must open the
    # subagent's own session, NOT the parent session shown in the report header.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()  # a real, queue-known Orchestra job id
    h.renderer.resolved_source = Path("/tmp/child.jsonl")
    reply = _open(h, job)
    assert "error" not in reply
    # The renderer resolved the deterministic child worker id, never the parent.
    assert h.renderer.resolved_for == [_child_id(job)]
    assert PARENT not in h.renderer.resolved_for
    # The tracked viewer is keyed by the child id too.
    assert h.view.tracked_sessions() == (_child_id(job),)


def test_on_demand_job_id_resolves_for_active_and_completed_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Active (running) and completed Pi jobs both resolve to the deterministic
    # child session launched for the job.
    h = Harness(tmp_path, monkeypatch)
    active = h.add_job()
    done = h.add_job(run="cccccccccccccccccccccccccccccccc")
    h.start(active)                 # active -> running
    h.finish(done, "succeeded")     # completed Pi job
    h.renderer.resolved_source = Path("/tmp/x.jsonl")
    for job in (active, done):
        before = list(h.renderer.resolved_for)
        reply = _open(h, job)
        assert "error" not in reply
        assert h.renderer.resolved_for[len(before):] == [_child_id(job)]


def test_on_demand_native_id_passes_through_including_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An arbitrary native session id (here the PARENT, which itself contains a
    # colon) passes through unchanged: on-demand viewing of any local session,
    # including a deliberately-viewed parent, stays intentional.
    h = Harness(tmp_path, monkeypatch)
    h.renderer.resolved_source = Path("/tmp/parent.jsonl")
    reply = _open(h, PARENT)
    assert "error" not in reply
    assert h.renderer.resolved_for == [PARENT]
    assert h.view.tracked_sessions() == (PARENT,)


def test_on_demand_unknown_colon_id_is_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A job-shaped id that is not a known job is NOT blindly ':'-substituted;
    # it passes through as a native id and fails fast on the missing source.
    h = Harness(tmp_path, monkeypatch)
    with pytest.raises(ValueError) as exc:
        h.runtime._op_liveview({"sessionId": "deadbeefdead:9"})
    assert "could not open" in str(exc.value)
    # It was requested verbatim, not transformed into a worker id.
    assert h.renderer.resolved_for == ["deadbeefdead:9"]


def test_on_demand_foreign_job_id_still_resolves_and_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Any-local semantics: a foreign session's job id is a read-only viewable
    # local session; it resolves to that job's child (no ownership ban).
    h = Harness(tmp_path, monkeypatch)
    foreign = h.add_job(parent="pi:OTHER", run="ffffffffffffffffffffffffffffffff")
    h.renderer.resolved_source = Path("/tmp/foreign.jsonl")
    reply = _open(h, foreign)
    assert "error" not in reply
    assert h.renderer.resolved_for == [_child_id(foreign)]


def test_on_demand_unsupported_harness_job_errors_actionably(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A known job whose harness has no live-view mapping gets an actionable
    # error; no session is invented and no tab opens.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job(role="cmd")  # shell-harness role
    with pytest.raises(ValueError) as exc:
        h.runtime._op_liveview({"sessionId": job})
    msg = str(exc.value)
    assert "no live view" in msg
    assert h.presentation.open_calls == []
    assert h.renderer.resolved_for == []  # never reached the renderer


def test_on_demand_job_id_reuses_existing_auto_surface_no_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An active job already auto-opened (whose get_state-confirmed id equals the
    # deterministic worker id Pi launched with) reuses that surface: the manual
    # job-id request dedupes instead of opening a second tab.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    child = _child_id(job)
    h.identity(job, native_id=child, native_file="/tmp/child.jsonl")  # auto-open
    assert len(h.presentation.open_calls) == 1
    assert h.view.tracked_sessions() == (child,)
    # Manual request for the SAME job id reuses the confirmed surface.
    reply = _open(h, job)
    assert "error" not in reply
    assert "already open" in reply["result"]["text"]
    assert len(h.presentation.open_calls) == 1  # no duplicate tab



def test_on_demand_open_does_not_hold_the_evaluation_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression for the on-demand live-view holding the evaluation lock across
    # the blocking native cmux open. A controlled presentation blocks exactly
    # inside that open; while it is blocked, an evaluator pass and a host status
    # read (both contend on the evaluation lock) must still make progress. Under
    # the old code the live-view request held the evaluation lock for the whole
    # wait, so these concurrent calls would never finish -> the joins time out
    # and is_alive() is True. No sleeps or prompt-timing are used: progress is
    # proven by controlled events and bounded joins only.
    entered = threading.Event()
    release = threading.Event()
    h = Harness(tmp_path, monkeypatch, presentation=BlockingPresentation(entered=entered, release=release))
    h.renderer.resolved_source = Path("/tmp/confirm-on-demand.jsonl")  # openable source

    replies: dict[str, Any] = {}

    def fire_liveview() -> None:
        replies["view"] = h.runtime.handle(
            {"kind": "request", "id": "lv", "operation": "liveview",
             "arguments": {"sessionId": "native-x"}}
        )

    viewer = threading.Thread(target=fire_liveview, daemon=True)
    viewer.start()
    assert entered.wait(5.0), "the live-view native open never started"

    # A host status read (READ op) while the cmux open is blocked.
    status_done: list[Any] = []
    status_reader = threading.Thread(
        target=lambda: status_done.append(
            h.runtime.handle({"kind": "request", "id": "st", "operation": "status",
                              "arguments": {}})
        ),
        daemon=True,
    )
    status_reader.start()
    status_reader.join(5.0)
    assert not status_reader.is_alive(), "status read blocked behind the live-view open"
    assert status_done and "error" not in status_done[0]

    # An evaluator pass (request_evaluation) while the cmux open is blocked.
    eval_done: list[str] = []

    def run_evaluation() -> None:
        h.runtime.request_evaluation()
        eval_done.append("eval")

    evaluator = threading.Thread(target=run_evaluation, daemon=True)
    evaluator.start()
    evaluator.join(5.0)
    assert not evaluator.is_alive(), "request_evaluation blocked behind the live-view open"
    assert eval_done == ["eval"]

    # Release the cmux open; the deferred live-view request then completes.
    release.set()
    viewer.join(5.0)
    assert not viewer.is_alive()
    assert replies["view"] is not None and "error" not in replies["view"]
    assert len(h.presentation.open_calls) == 1


# --- originating-session close ----------------------------------------------


def test_no_view_action_after_originating_session_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.identity(job)
    opened = len(h.presentation.open_calls)
    assert opened == 1
    h.runtime.close()
    # A late identity frame for another owned job cannot open after close.
    job2 = h.add_job(run="cccccccccccccccccccccccccccccccc")
    h.identity(job2, run_id="cccccccccccccccccccccccccccccccc")
    assert len(h.presentation.open_calls) == opened


# --- Pi renderer wait-flag (renderer-level proof of the contract extension) --


def test_pi_viewer_command_appends_wait_only_when_requested() -> None:
    from orchestra.pi_harness import PiLiveViewRenderer

    renderer = PiLiveViewRenderer()
    source = Path("/tmp/orchestra-worker-run-1.jsonl")
    assert renderer.viewer_command(source) == ("node", str(_default_viewer()), str(source))
    waiting = renderer.viewer_command(source, wait=True)
    assert waiting[-1] == "--wait"
    assert waiting[:-1] == ("node", str(_default_viewer()), str(source))


def _default_viewer() -> Path:
    from orchestra.pi_harness import _default_viewer_path

    return _default_viewer_path()


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_connected_terminal_publishes_display_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from orchestra.dispatcher import record_response
    from orchestra.guidance import CANCEL_REASON_MARK

    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.identity(job)
    path = h.renderer.status_files[0]
    initial = json.loads(path.read_text())
    assert initial["role"] == "builder"
    assert initial["status"] == "following"
    if outcome == "cancelled":
        record_response(h.config.runtime.state_dir, RUN, job, CANCEL_REASON_MARK, "")
    h.finish(job, "succeeded" if outcome == "succeeded" else "failed")
    assert json.loads(path.read_text())["status"] == outcome
    assert h.presentation.closed == []


def test_pi_viewer_command_passes_status_path_as_data() -> None:
    from orchestra.pi_harness import PiLiveViewRenderer

    path = Path("/tmp/viewer status ; $(not-a-command).json")
    command = PiLiveViewRenderer().viewer_command(Path("/tmp/session.jsonl"), status_file=path)
    assert command[-1] == f"--status-file={path}"
