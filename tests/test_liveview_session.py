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
* an id-less on-demand request defaults to this attachment's latest confirmed
  launch (independent of automatic opening, still eligible after completion) or
  reports that concrete reason, while an id-less request without that control's
  marker still requires a sessionId;
* no view action runs after the originating session closes.
"""

from __future__ import annotations

import importlib
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from orchestra import plugins
from orchestra import results
from orchestra import session as session_mod
from orchestra.config import load_orchestra_config
from orchestra.dispatcher import record_response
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
        resolved_source: Path | None = None,
    ) -> None:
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
        self.titles: list[str] = []
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        self.probe_calls += 1
        return (self.probe_ok, self.detail)

    def open(
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
        self.titles.append(title)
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
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
        if len(self.open_calls) <= self.fail_count:
            return (None, self.reason)
        return super().open(pane, command, follow_focus, title=title)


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
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self._entered.set()
        assert self._release.wait(5.0), "cmux open was never released"
        return super().open(pane, command, follow_focus, title=title)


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
        "  builder:\n    enabled: true\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n"
        "  cmd:\n    enabled: true\n    harness_config: shell\n"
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
        renderers: dict[str, FakeRenderer] | None = None,
        **settings: bool,
    ) -> None:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
        self.config = load_orchestra_config()
        self.queue = JobQueue(Path(self.config.runtime.state_dir) / "queue.db")
        self.sent: list[dict[str, Any]] = []
        # One renderer per runtime this config can select. The default is the
        # single pi renderer the fixture config's default role runs.
        self.renderers = (
            dict(renderers)
            if renderers is not None
            else {"pi": FakeRenderer()}
        )
        self.renderer = self.renderers["pi"]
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
        view = LiveView(view_settings, self.renderers, self.presentation, CallerContext("3", "34"))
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
        # Neutralize the independent worker subprocess: real Submit into real
        # SQLite still runs (so ``_run_titles`` and the task artifact are produced
        # exactly as a genuine dispatch), but no dispatcher child is launched, so
        # the identity frames a title test needs stay under controlled injection.
        monkeypatch.setattr(
            session_mod.SessionRuntime,
            "_launch_worker",
            staticmethod(lambda submission: None),
        )

    def add_job(self, *, parent: str = PARENT, run: str = RUN, role: str = "builder",
                prereq: str | None = None) -> str:
        prerequisites = (prereq,) if prereq is not None else ()
        return self.queue.add_job(
            run_id=run, parent_session=parent, role=role, model="m1",
            prerequisites=prerequisites,
        ).job_id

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

    def record_answer(self, job_id: str, text: str) -> None:
        """Persist one job's authoritative final answer (the same Response record
        and ``.output`` the dispatcher writes), so the advisory verdict parser can
        read it exactly as the report path does -- no native tool output substitute.
        """
        record_response(self.config.runtime.state_dir, RUN, job_id, "", text)

    def dispatch(
        self, goal: str, *, task_label: str | None = None
    ) -> tuple[str, str]:
        """Dispatch a builder through the real submit path; return (run_id, job_id).

        Submit runs for real into SQLite and the run title is captured, but the
        worker launch is a no-op, so no identity frame arrives automatically --
        the caller injects the exact frame whose title it wants to assert.
        """
        arguments: dict[str, Any] = {"goal": goal}
        if task_label is not None:
            arguments["taskLabel"] = task_label
        assert self.runtime.handle(
            {"kind": "request", "id": "d1", "operation": "dispatch",
             "arguments": arguments}
        ) is None  # ack is out-of-band
        deadline = time.time() + 5.0
        while time.time() < deadline:
            ack = next(
                (m for m in self.sent
                 if m.get("kind") == "reply" and m.get("id") == "d1" and "result" in m),
                None,
            )
            if ack is not None:
                result = ack["result"]
                return str(result["run_id"]), str(result["jobs"][0]["job_id"])
            time.sleep(0.02)
        raise AssertionError(f"dispatch ack never arrived: {self.sent}")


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


# --- run-delayed closure: retain a viewer until the whole run settles -------


def test_builder_viewer_retained_until_verifier_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reported defect: a builder viewer must NOT autoclose the instant the
    # builder is terminal while its run still has a pending sibling (the auto
    # verifier). With autoclose on, the builder footer is published immediately
    # but the tab is retained until the run's last job settles, then closes.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)  # dependent sibling, same run
    h.identity(builder, native_file="/tmp/builder.jsonl")
    builder_footer = h.renderer.status_files[0]

    # Builder succeeds while the verifier is still pending (not yet run).
    h.finish(builder, "succeeded")
    # Footer published now, but the run is not complete, so nothing closes.
    assert json.loads(builder_footer.read_text())["status"] == "succeeded"
    assert h.presentation.closed == []  # RED under the old per-job close
    assert h.view.tracked_sessions() == ("native-" + builder,)  # still open

    # The verifier settles: the run is complete, so the builder viewer closes.
    h.finish(verifier, "succeeded")
    assert len(h.presentation.closed) == 1
    assert h.presentation.closed[0].surface_id == "surface-1-uuid"
    assert h.view.tracked_sessions() == ()


def test_deferred_terminal_footer_is_not_rewritten_on_each_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While a viewer is retained (run incomplete), intervening idle evaluations
    # must not rewrite its published footer or re-close it: the status sidecar
    # keeps the same content and presentation.close is never called.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)
    h.identity(builder)
    footer = h.renderer.status_files[0]
    h.finish(builder, "succeeded")
    assert h.queue.get_job(verifier).status == "pending"  # sibling keeps the run open
    mtime = footer.stat().st_mtime_ns
    # Extra wake triggers (sibling still pending) re-enter settlement for the
    # builder but publish nothing new and close nothing.
    h.runtime.request_evaluation()
    h.runtime.request_evaluation()
    assert json.loads(footer.read_text())["status"] == "succeeded"
    assert footer.stat().st_mtime_ns == mtime  # identical status: no re-write
    assert h.presentation.closed == []


def test_unviewed_sibling_gates_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pending sibling with NO viewer (e.g. a shell/plain job) still counts
    # toward run completion: a builder viewer stays open until that sibling
    # reaches a terminal outcome, not merely when the builder finishes.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    sibling = h.add_job(role="cmd")  # same run, never gets an identity/viewer
    h.identity(builder)

    h.finish(builder, "succeeded")
    assert h.presentation.closed == []  # sibling still pending -> retained

    h.finish(sibling, "succeeded")  # run's last job settles
    assert len(h.presentation.closed) == 1


def test_independent_run_closes_while_other_run_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Per-run grouping: run A releases at A's completion even though run B (same
    # parent) is still active. Unrelated runs never block one another.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    run_b = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    job_a = h.add_job()
    job_b = h.add_job(run=run_b)
    h.identity(job_a)
    h.identity(job_b, run_id=run_b)

    h.finish(job_a, "succeeded")
    assert len(h.presentation.closed) == 1  # only run A's viewer closed
    assert h.presentation.closed[0].surface_id == "surface-1-uuid"
    assert h.view.tracked_sessions() == ("native-" + job_b,)  # run B retained

    h.finish(job_b, "succeeded")
    assert len(h.presentation.closed) == 2


def test_failed_builder_with_skipped_verifier_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failed builder cascades its verifier to skipped, so the run is complete
    # at the builder's terminal transition. With autoclose on but
    # autoclose_error off, the failed builder viewer is retained for inspection.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    h.add_job(prereq=builder)  # auto verifier, cascaded to skipped on failure
    h.identity(builder)

    h.finish(builder, "failed")  # cascades the verifier -> skipped
    assert h.presentation.closed == []  # non-success retained for inspection
    assert h.view.tracked_sessions() == ("native-" + builder,)


def test_failed_builder_with_skipped_verifier_closes_when_error_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same run-complete release, but with autoclose_error on the failed builder
    # viewer closes once the run settles (builder failed + verifier skipped).
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    builder = h.add_job()
    h.add_job(prereq=builder)
    h.identity(builder)

    h.finish(builder, "failed")
    assert len(h.presentation.closed) == 1


def test_budget_exhausted_builder_and_skipped_verifier_autoclose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Budget exhaustion is a scheduling failure, not a tab-retention reason:
    # with autoclose on and the error flag off, the budget builder's viewer
    # closes when its run settles (builder failed + verifier skipped by the
    # budget failure), and the footer still shows the job's own outcome.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    h.add_job(prereq=builder)  # cascaded to skipped on the failure
    h.identity(builder)
    footer = h.renderer.status_files[0]

    record_response(
        h.config.runtime.state_dir,
        RUN,
        builder,
        "failed: budget wrap-up (turn limit)",
        "handoff continues later\n\nTask status: succeeded",
        failure_category="budget_exhausted",
    )
    h.finish(builder, "failed")  # run settles: builder failed + verifier skipped

    assert _footer(footer) == "failed"  # footer statuses unchanged
    assert len(h.presentation.closed) == 1
    assert h.view.tracked_sessions() == ()


def test_mixed_budget_and_real_error_run_still_retains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A budget failure alone stops retaining, but ANY other failure in the
    # same run still retains the whole run per the existing policy: the
    # budget job's viewer is kept open alongside the real-error job's.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    budget_job = h.add_job()
    error_job = h.add_job()
    h.identity(budget_job)
    h.identity(error_job)

    record_response(
        h.config.runtime.state_dir,
        RUN,
        budget_job,
        "failed: budget wrap-up (turn limit)",
        "handoff continues later",
        failure_category="budget_exhausted",
    )
    record_response(
        h.config.runtime.state_dir,
        RUN,
        error_job,
        "failed: exit status 1",
        "",
        failure_category="hard_failure",
    )
    h.finish(budget_job, "failed")
    assert h.presentation.closed == []  # run not complete yet; nothing closes
    h.finish(error_job, "failed")

    assert h.presentation.closed == []  # real error retains the whole run
    assert set(h.view.tracked_sessions()) == {
        "native-" + budget_job,
        "native-" + error_job,
    }


def test_unreadable_failure_evidence_retains_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Conservative floor: a failed job whose failure evidence cannot be read
    # (no Response record at all) is still treated as a retained failure.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    job = h.add_job()
    h.identity(job)

    h.finish(job, "failed")  # no record_response: evidence unreadable
    assert h.presentation.closed == []


# --- verdict-aware run retention: a reported failure keeps the whole run -----


def _footer(path: Path) -> str:
    status: str = json.loads(path.read_text())["status"]
    return status


def test_succeeded_job_with_failed_verdict_retains_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both jobs succeed in the queue, but the verifier's authoritative final
    # answer reports a heading-style FAILED verdict. The RUN is therefore a
    # failure: with autoclose on / error flag off BOTH automatic viewers are
    # retained (the succeeded builder is kept open by its failing sibling), and
    # each keeps its OWN footer -- builder 'succeeded', verifier 'reported_failure'.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)
    h.identity(builder)
    h.identity(verifier)
    builder_footer, verifier_footer = h.renderer.status_files[0], h.renderer.status_files[1]

    h.record_answer(builder, "## Verdict: PASS\nbuild complete")
    h.finish(builder, "succeeded")
    assert _footer(builder_footer) == "succeeded"  # builder keeps its own clean outcome

    h.record_answer(verifier, "## Verification Verdict: FAILED\nfound critical issues")
    h.finish(verifier, "succeeded")  # queue success, reported failure

    assert _footer(verifier_footer) == "reported_failure", "verdict footer label"
    assert _footer(builder_footer) == "succeeded", "no sibling relabel of the builder"
    assert h.presentation.closed == []  # failed run: every automatic viewer retained
    assert h.view.tracked_sessions()  # still open for inspection


def test_succeeded_job_with_failed_verdict_closes_when_error_flag_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same reported-failure run, but the error flag on closes every automatic
    # viewer once the run settles (the run failure drives the close policy).
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)
    h.identity(builder)
    h.identity(verifier)

    h.record_answer(builder, "## Verdict: PASS\nbuild complete")
    h.finish(builder, "succeeded")
    h.record_answer(verifier, "## Verification Verdict: FAILED\nfound critical issues")
    h.finish(verifier, "succeeded")

    closed = {h.surface_id for h in h.presentation.closed}
    assert closed == {"surface-1-uuid", "surface-2-uuid"}, closed


def test_all_verdicts_clean_run_autocloses_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Contrast: a clean verdict on the verifier keeps the run successful, so the
    # succeeded automatic viewers DO autoclose (no reported-failure retention).
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)
    h.identity(builder)
    h.identity(verifier)

    h.record_answer(builder, "## Verdict: PASS\nbuild complete")
    h.finish(builder, "succeeded")
    h.record_answer(verifier, "## Verification Verdict: PASS\nno issues")
    h.finish(verifier, "succeeded")

    assert h.renderer.status_files[1].read_text()  # verifier footer published
    closed = {h.surface_id for h in h.presentation.closed}
    assert closed == {"surface-1-uuid", "surface-2-uuid"}, closed


def test_builder_pass_with_trailing_prose_reports_all_succeeded_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Connected regression for the reported verdict-parser bug, run through the
    # REAL SQLite queue + REAL LiveView coordinator + the shared report/retention
    # parser (results.reports_failure -> guidance.is_semantic_failure) -- not a
    # parser unit test in isolation. The builder's authoritative final answer is
    # the exact real verifier form ``Verdict: PASS with observations`` (bare
    # colon, so the colon parser DOES capture it; the old regex absorbed the
    # trailing prose word -> misclassified as a reported failure -> the whole run
    # was retained). With the fix the builder is a clean success, the verifier is
    # clean, so the run is all_succeeded: with autoclose master on / error flag
    # off BOTH automatic viewers close on run completion.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=False)
    builder = h.add_job()
    verifier = h.add_job(prereq=builder)
    h.identity(builder)
    h.identity(verifier)

    h.record_answer(builder, "Verdict: PASS with observations \u2014 scoped change conforms")
    h.finish(builder, "succeeded")
    h.record_answer(verifier, "## Verification Verdict: PASS\nno issues")
    h.finish(verifier, "succeeded")

    # The report/retention path must treat the builder as a clean success (the
    # same shared advisory parser the assembled report uses to decide
    # all_succeeded vs verification_disagreement).
    assert results.reports_failure(h.config.runtime.state_dir, RUN, h.queue.get_job(builder)) is False
    assert results.reports_failure(h.config.runtime.state_dir, RUN, h.queue.get_job(verifier)) is False

    closed = {h.surface_id for h in h.presentation.closed}
    assert closed == {"surface-1-uuid", "surface-2-uuid"}, closed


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
                              "arguments": {"sessionId": job}})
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
    # Unavailability is now solely the cmux presentation-control probe failing
    # (no renderer preflight). The reason is the adapter's own probe reason.
    h.presentation.probe_ok = False
    h.presentation.detail = "cmux control unavailable"
    j1 = h.add_job(run=RUN)
    h.identity(j1)
    # A second owned, active job of a different run, to prove no per-job noise.
    j2 = h.add_job(run="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    h.identity(j2, run_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert h.presentation.open_calls == []
    out = capsys.readouterr().err
    assert out.count("cmux control unavailable") == 1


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
        h.runtime._op_liveview({"sessionId": job})


# --- on-demand request ------------------------------------------------------


def test_on_demand_requires_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        h.runtime._op_liveview({})
    with pytest.raises(ValueError):
        h.runtime._op_liveview({"sessionId": "   "})


def test_on_demand_missing_source_fails_fast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    with pytest.raises(ValueError) as exc:
        h.runtime._op_liveview({"sessionId": job})
    assert "could not open" in str(exc.value)


def test_on_demand_completed_reported_failure_shows_footer_and_never_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A user-requested viewer of a completed job that succeeded in the queue but
    # reported a FAILED verdict shows the same 'reported_failure' footer (same
    # shared parser) yet is NEVER closed, even with both autoclose flags on.
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    job = h.add_job()
    h.record_answer(job, "## Verification Verdict: FAILED\nfound critical issues")
    h.finish(job, "succeeded")  # queue success, reported failure
    h.renderer.resolved_source = Path("/tmp/manual-child.jsonl")

    reply = _open(h, job)  # on-demand by job id -> the child session
    assert "error" not in reply

    footer = json.loads(h.renderer.status_files[0].read_text())
    assert footer["status"] == "reported_failure"
    assert h.presentation.closed == []  # a manual viewer is never autoclosed


# --- on-demand target resolution: job id -> child, never parent --------------


def _child_id(job_id: str) -> str:
    from orchestra.plugins import discover

    return cast(str, importlib.import_module(f"{discover()['pi'].__package__}.worker").worker_session_id(job_id))


def _open(h: Harness, target: str) -> dict[str, Any]:
    reply = h.runtime.handle(
        {"kind": "request", "id": "lv", "operation": "liveview",
         "arguments": {"sessionId": target}}
    )
    assert reply is not None
    return reply


def _placed_bundle(root: Path, name: str) -> None:
    """Place one discovered bundle carrying the fixed live-view exports.

    A drop-in runtime supplies its own renderer and its own native session id
    through its bundle entry, so core names neither. This fixture exports only
    those two, which is all live-view selection needs.
    """
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "plugin.py").write_text(
        f'''"""{name} fixture bundle: the fixed live-view exports only."""

from __future__ import annotations


class Renderer:
    """Marker renderer; a test asserts on WHICH one a job selected."""


def make_harness(plans: object, budget_prompt: object) -> object:
    """This fixture exercises live view only, so it builds no harness."""
    return None


def make_renderer() -> Renderer:
    return Renderer()


def native_session_id(job_id: str) -> str:
    return "{name}-worker-" + job_id.replace(":", "-")
''',
        encoding="utf-8",
    )


def _harness_only_bundle(root: Path, name: str) -> None:
    """Place one discovered bundle implementing only ``make_harness``.

    The minimal drop-in shape: a runtime must supply its harness, while a
    renderer and a native session id are optional capabilities. Core must
    tolerate a bundle that exports neither.
    """
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "plugin.py").write_text(
        f'''"""{name} fixture bundle: the required harness export only."""

from __future__ import annotations


def make_harness(plans: object, budget_prompt: object) -> object:
    """The one required export; no renderer, no native session id."""
    return None
''',
        encoding="utf-8",
    )


def test_renderer_is_selected_by_the_jobs_own_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both open paths render through the renderer of the runtime the job's OWN
    # role selects: the pi-runtime builder and the shell-runtime cmd role never
    # share a viewer command, and no runtime is guessed from the caller, the
    # default role, or the shape of a native id.
    registry = tmp_path / "plugins"
    registry.mkdir()
    _placed_bundle(registry, "shell")
    shutil.copytree(REPO_ROOT / "plugins" / "pi", registry / "pi")
    monkeypatch.setattr(plugins, "plugin_root", lambda: registry)

    pi_renderer = FakeRenderer(resolved_source=Path("/tmp/pi-child.jsonl"))
    shell_renderer = FakeRenderer(resolved_source=Path("/tmp/shell-child.jsonl"))
    h = Harness(
        tmp_path,
        monkeypatch,
        renderers={"pi": pi_renderer, "shell": shell_renderer},
    )
    builder = h.add_job()  # role builder -> the pi runtime
    command = h.add_job(role="cmd")  # role cmd -> the shell runtime

    # User-requested: each job opens through its own runtime's renderer, and the
    # native session id it opens comes from that runtime's own bundle.
    _open(h, builder)
    _open(h, command)
    pi_id = importlib.import_module(
        f"{plugins.discover()['pi'].__package__}.plugin"
    ).native_session_id(builder)
    shell_id = importlib.import_module(
        f"{plugins.discover()['shell'].__package__}.plugin"
    ).native_session_id(command)
    assert pi_id != shell_id  # each runtime names its own sessions
    assert pi_renderer.resolved_for == [pi_id]
    assert shell_renderer.resolved_for == [shell_id]

    # Automatic: each identity frame opens through its own runtime's renderer,
    # on the confirmed path that runtime supplied.
    pi_auto = h.add_job()
    shell_auto = h.add_job(role="cmd")
    h.identity(pi_auto, native_id="pi-native", native_file="/tmp/pi-native.jsonl")
    h.identity(
        shell_auto, native_id="shell-native", native_file="/tmp/shell-native.jsonl"
    )
    assert pi_renderer.command_for == [
        Path("/tmp/pi-child.jsonl"),  # the user-requested open
        Path("/tmp/pi-native.jsonl"),  # the automatic open
    ]
    assert shell_renderer.command_for == [
        Path("/tmp/shell-child.jsonl"),  # the user-requested open
        Path("/tmp/shell-native.jsonl"),  # the automatic open
    ]


def test_harness_only_bundle_keeps_liveview_and_status_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bundle that implements only ``make_harness`` must not break live view
    # or status for the jobs running on it: the default factory ignores a
    # bundle with no ``make_renderer`` instead of failing the whole
    # coordinator, and a job whose bundle exports no ``native_session_id``
    # maps to no native id instead of raising on every status frame. The pi
    # bundle beside it keeps rendering and contributing its own ids.
    from orchestra import cmux as cmux_mod

    registry = tmp_path / "plugins"
    registry.mkdir()
    _harness_only_bundle(registry, "shell")  # make_harness only
    shutil.copytree(REPO_ROOT / "plugins" / "pi", registry / "pi")
    monkeypatch.setattr(plugins, "plugin_root", lambda: registry)
    # The real cmux probe is an external boundary: keep it controlled.
    monkeypatch.setattr(
        cmux_mod.CmuxPresentationAdapter,
        "probe",
        lambda self, caller: (True, "pane-uuid"),
    )
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
    monkeypatch.setenv("CMUX_WORKSPACE_ID", "3")
    monkeypatch.setenv("CMUX_SURFACE_ID", "34")
    config = load_orchestra_config()

    # Factory: the renderer-less bundle is ignored, not fatal. The pi runtime
    # still renders through the renderer of its own bundle.
    view = session_mod._default_liveview_factory(config)
    assert isinstance(view, LiveView)
    shell_open = view.open_for("shell-native", runtime="shell")
    assert not shell_open.opened
    assert shell_open.reason == "no live-view renderer for runtime 'shell'"
    pi_open = view.open_for("pi-native", runtime="pi")
    assert not pi_open.opened  # no saved pi session exists for this id
    assert "no saved session source found for 'pi-native'" in pi_open.reason

    # Status: a job on the harness-only runtime contributes no native id
    # instead of raising, beside the pi job's own mapped id.
    queue = JobQueue(Path(config.runtime.state_dir) / "queue.db")
    frames: list[dict[str, Any]] = []
    runtime = session_mod.SessionRuntime(
        queue=queue,
        parent_session=PARENT,
        state_dir=config.runtime.state_dir,
        prompts=config.prompts,
        send=frames.append,
        mode="on",
        config=config,
    )
    builder = queue.add_job(
        run_id=RUN, parent_session=PARENT, role="builder", model="m1"
    ).job_id
    worker = queue.add_job(
        run_id=RUN, parent_session=PARENT, role="cmd", model="m1"
    ).job_id
    runtime.request_evaluation()  # red before the fix: AttributeError escapes
    status = next(f for f in frames if f["kind"] == "status")
    pi_plugin = importlib.import_module(
        f"{plugins.discover()['pi'].__package__}.plugin"
    )
    assert status["native_session_ids"] == [pi_plugin.native_session_id(builder)]

    # Viewing at the runtime level: the pi job resolves through pi's bundle
    # (its renderer reports the missing saved source for an id with no
    # session), while the job on the harness-only runtime gets the actionable
    # no-live-view error rather than a crash.
    with pytest.raises(ValueError) as exc:
        runtime._op_liveview({"sessionId": builder})
    assert pi_plugin.native_session_id(builder) in str(exc.value)
    with pytest.raises(ValueError) as exc:
        runtime._op_liveview({"sessionId": worker})
    assert "no live view" in str(exc.value)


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


def test_on_demand_native_session_id_resolves_to_same_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both supported inputs resolve to the SAME Orchestra job before opening:
    # the job's native session id enrolls the viewer as that job's manual
    # viewer (job footer + dedupe), and the job-id request then reuses the
    # same surface instead of opening a second tab.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    child = _child_id(job)
    h.renderer.resolved_source = Path("/tmp/child.jsonl")

    by_native = _open(h, child)  # native id first: must resolve to the job
    assert "error" not in by_native
    assert by_native["result"]["session_id"] == child
    assert h.runtime._liveview_native.get(job) == child  # enrolled, not pass-through
    assert json.loads(h.renderer.status_files[0].read_text())["status"] == "following"

    h.finish(job, "succeeded")  # the enrolled viewer follows the job's outcome
    assert json.loads(h.renderer.status_files[0].read_text())["status"] == "succeeded"

    by_job = _open(h, job)  # job id reuses the SAME surface
    assert "error" not in by_job
    assert by_job["result"]["session_id"] == child
    assert len(h.presentation.open_calls) == 1  # no duplicate tab
    assert h.view.tracked_sessions() == (child,)


def test_on_demand_unknown_colon_id_is_rejected_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A job-shaped id that is not a known job is NOT blindly ':'-substituted
    # into a worker id: it is rejected as an unknown target, named verbatim,
    # before the renderer is ever asked to resolve a source.
    h = Harness(tmp_path, monkeypatch)
    with pytest.raises(ValueError) as exc:
        h.runtime._op_liveview({"sessionId": "deadbeefdead:9"})
    assert "deadbeefdead:9" in str(exc.value)
    # It was rejected verbatim, not transformed into a worker id.
    assert h.renderer.resolved_for == []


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
    job = h.add_job()

    replies: dict[str, Any] = {}

    def fire_liveview() -> None:
        replies["view"] = h.runtime.handle(
            {"kind": "request", "id": "lv", "operation": "liveview",
             "arguments": {"sessionId": job}}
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
    from orchestra.plugins import discover

    renderer = importlib.import_module(f"{discover()['pi'].__package__}.worker").PiLiveViewRenderer()
    source = Path("/tmp/orchestra-worker-run-1.jsonl")
    assert renderer.viewer_command(source) == ("node", str(_default_viewer()), str(source))
    waiting = renderer.viewer_command(source, wait=True)
    assert waiting[-1] == "--wait"
    assert waiting[:-1] == ("node", str(_default_viewer()), str(source))


def _default_viewer() -> Path:
    from orchestra.plugins import discover

    return cast(Path, importlib.import_module(f"{discover()['pi'].__package__}.worker")._default_viewer_path())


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
        record_response(h.config.runtime.state_dir, RUN, job, CANCEL_REASON_MARK, "", failure_category="cancelled_by_request")
    h.finish(job, "succeeded" if outcome == "succeeded" else "failed")
    assert json.loads(path.read_text())["status"] == outcome
    assert h.presentation.closed == []


def test_pi_viewer_command_passes_status_path_as_data() -> None:
    from orchestra.plugins import discover

    renderer = importlib.import_module(f"{discover()['pi'].__package__}.worker").PiLiveViewRenderer()
    path = Path("/tmp/viewer status ; $(not-a-command).json")
    command = renderer.viewer_command(Path("/tmp/session.jsonl"), status_file=path)
    assert command[-1] == f"--status-file={path}"


# --- G2: cancelled sibling drives the run-barrier close policy --------------


def _cancel_sibling(h: Harness, job_id: str) -> None:
    """Persist the real cancellation marker for ``job_id`` so its authoritative
    outcome displays as ``cancelled``. The queue has no ``cancelled`` enum: a
    cancelled job is a persisted ``failed`` whose recorded reason carries
    :data:`CANCEL_REASON_MARK`, exactly as the dispatcher records a real cancel.
    """
    from orchestra.guidance import CANCEL_REASON_MARK

    record_response(h.config.runtime.state_dir, RUN, job_id, CANCEL_REASON_MARK, "", failure_category="cancelled_by_request")


@pytest.mark.parametrize("autoclose_error", [False, True])
def test_cancelled_sibling_gates_run_barrier_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, autoclose_error: bool
) -> None:
    # A succeeded builder and a cancelled sibling in one run. Cancellation is a
    # hard non-success, so the whole run is failed: with autoclose on / error
    # flag off BOTH automatic viewers are retained (the succeeded builder is kept
    # by its cancelled sibling); with the error flag on both close once the run
    # settles. Each viewer keeps its own footer -- builder 'succeeded', sibling
    # 'cancelled' (driven by the persisted marker, not a queue-status flip).
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=autoclose_error)
    builder = h.add_job()
    sibling = h.add_job(prereq=builder)  # dependent sibling, same run
    h.identity(builder)
    h.identity(sibling)
    builder_footer, sibling_footer = h.renderer.status_files[0], h.renderer.status_files[1]

    h.finish(builder, "succeeded")  # run incomplete while sibling pending
    assert _footer(builder_footer) == "succeeded"
    assert h.presentation.closed == []  # deferred: sibling not yet terminal

    _cancel_sibling(h, sibling)
    h.finish(sibling, "failed")  # cancelled: persisted marker + failed outcome

    assert _footer(builder_footer) == "succeeded"
    assert _footer(sibling_footer) == "cancelled"
    if autoclose_error:
        closed = {cl.surface_id for cl in h.presentation.closed}
        assert closed == {"surface-1-uuid", "surface-2-uuid"}, closed
        assert h.view.tracked_sessions() == ()
    else:
        assert h.presentation.closed == []  # master on, error off: retain the failed run
        assert set(h.view.tracked_sessions()) == {"native-" + builder, "native-" + sibling}


# --- G5: a cmux close raise warns, never flips outcome, next viewer processed -


class RaisingClosePresentation(FakePresentation):
    """Fails ``close`` for one named surface, succeeding for all others.

    Models an operational cmux ``close-surface`` fault on exactly one viewer: the
    settle path must surface an actionable warning, leave that job's outcome and
    report untouched, and still process the NEXT viewer's close in the same
    settlement pass.
    """

    def __init__(self, *, raise_surface: str) -> None:
        super().__init__()
        self.raise_surface = raise_surface

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        if handle.surface_id == self.raise_surface:
            raise RuntimeError("cmux close-surface fault")
        return super().close(handle)


def test_close_raise_warns_and_preserves_outcome_and_next_viewer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Two independent runs both settle in ONE evaluation. The first viewer's cmux
    # close raises; the settle loop must warn, keep both jobs' persisted outcomes
    # and the report healthy, and still close the second (unfaulty) viewer.
    other = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    h = Harness(
        tmp_path,
        monkeypatch,
        presentation=RaisingClosePresentation(raise_surface="surface-1-uuid"),
        autoclose=True,
        autoclose_error=False,
    )
    a = h.add_job()  # run RUN -> surface-1 (close raises)
    b = h.add_job(run=other)  # run other -> surface-2 (closes fine)
    h.identity(a)
    h.identity(b, run_id=other)

    # Settle BOTH runs in a single pass: complete both, then one wake.
    for job in (a, b):
        if h.queue.get_job(job).status == "pending":
            h.start(h.queue.get_job(job).run_id)
        h.queue.complete_job(job, "succeeded")
    h.runtime.request_evaluation()

    err = capsys.readouterr().err
    assert "live view close warning" in err
    assert "cmux close-surface fault" in err  # the real cause, reported verbatim

    # Outcomes and reporting are unaffected by a tab-close fault.
    assert h.queue.get_job(a).status == "succeeded"
    assert h.queue.get_job(b).status == "succeeded"
    status = h.runtime.handle(
        {"kind": "request", "id": "st", "operation": "status", "arguments": {}}
    )
    assert status is not None and "error" not in status

    # The next viewer in the same pass still closes despite the prior raise.
    closed = {cl.surface_id for cl in h.presentation.closed}
    assert "surface-2-uuid" in closed


# --- All four settings: connected wiring matrix (every config works) ---------
#
# Coverage table (orthogonal wiring, asserted as observable behavior, never a
# shipped-config value). For each of the 4 settings this matrix proves the
# setting reaches the real SessionRuntime -> LiveView -> fake-adapter path:
#   enabled        -> automatic opening only (on-demand always works)      [G4]
#   follow_focus   -> the focus flag delivered to presentation.open, auto+manual [G4]
#   autoclose      -> master switch: a succeeded viewer closes iff on (error flag inert on success)
#   autoclose_error-> narrows which NON-success closes: closes iff autoclose AND autoclose_error
# Manual viewers never autoclose regardless of any flag. Existing targeted tests
# already cover the cancelled/budget run barrier (G2), reported-verdict retention,
# close faults (G5), and per-job footer timing; this matrix proves the settings
# wiring end-to-end through the injected factory rather than the unit policy only.


_CONFIG_MATRIX = [
    (enabled, follow_focus, autoclose, autoclose_error)
    for enabled in (True, False)
    for follow_focus in (True, False)
    for autoclose in (True, False)
    for autoclose_error in (True, False)
]


@pytest.mark.parametrize(
    "enabled,follow_focus,autoclose,autoclose_error", _CONFIG_MATRIX
)
def test_all_four_settings_wired_through_session_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    follow_focus: bool,
    autoclose: bool,
    autoclose_error: bool,
) -> None:
    # Explicit fixture values for every cell -- never a shipped-default assertion.
    h = Harness(
        tmp_path,
        monkeypatch,
        enabled=enabled,
        follow_focus=follow_focus,
        autoclose=autoclose,
        autoclose_error=autoclose_error,
    )

    # 1. ``enabled`` gates automatic opening only; ``follow_focus`` reaches open.
    auto = h.add_job()
    h.identity(auto)
    assert (len(h.presentation.open_calls) == 1) is enabled
    if enabled:
        assert h.presentation.open_calls[-1][2] is follow_focus

    # 2. On-demand opens regardless of ``enabled`` and applies ``follow_focus``.
    h.renderer.resolved_source = Path("/tmp/manual.jsonl")
    manual_job = h.add_job(run="c" * 32)
    before = len(h.presentation.open_calls)
    reply = _open(h, manual_job)
    assert "error" not in reply
    assert len(h.presentation.open_calls) == before + 1
    assert h.presentation.open_calls[-1][2] is follow_focus

    if not enabled:
        # No automatic viewer exists, so nothing was ever autoclosed; the manual
        # viewer is retained forever regardless of the autoclose flags.
        assert h.presentation.closed == []
        assert _child_id(manual_job) in h.view.tracked_sessions()
        return

    # 3. ``autoclose``/``autoclose_error`` drive closure of automatic viewers,
    #    released once each single-job run settles, under the run outcome.
    ok_job = h.add_job(run="a" * 32)
    h.identity(ok_job, run_id="a" * 32)
    h.finish(ok_job, "succeeded")  # success: closes iff the master switch is on
    assert ("native-" + ok_job in h.view.tracked_sessions()) is (not autoclose)

    fail_job = h.add_job(run="b" * 32)
    h.identity(fail_job, run_id="b" * 32)
    h.finish(fail_job, "failed")  # hard non-success: closes iff autoclose AND error flag
    assert ("native-" + fail_job in h.view.tracked_sessions()) is (
        not (autoclose and autoclose_error)
    )

    # The manual viewer is never autoclosed regardless of any setting.
    assert _child_id(manual_job) in h.view.tracked_sessions()


# --- tab title flows through the real runtime + Submit/SQLite ---------------


def test_dispatch_task_label_titles_auto_open_without_any_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dispatched run carrying a taskLabel auto-opens titled ``role · taskLabel``;
    # no session/job id (nor the native worker id) appears anywhere in it.
    h = Harness(tmp_path, monkeypatch)
    run_id, job = h.dispatch("implement the widget", task_label="Ship the widget")
    h.identity(job, run_id=run_id, native_file="/tmp/confirmed.jsonl")

    assert h.presentation.titles == ["builder \u00b7 Ship the widget"]
    title = h.presentation.titles[0]
    for token in (run_id, job, f"native-{job}", "orchestra-worker"):
        assert token not in title


def test_dispatch_goal_fallback_title_when_no_task_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without a taskLabel the title uses the assignment goal (first line).
    h = Harness(tmp_path, monkeypatch)
    run_id, job = h.dispatch("Rename the login button to Sign in")
    h.identity(job, run_id=run_id, native_file="/tmp/confirmed.jsonl")

    assert h.presentation.titles == ["builder \u00b7 Rename the login button to Sign in"]
    assert run_id not in h.presentation.titles[0] and job not in h.presentation.titles[0]


def test_dispatch_long_multiline_goal_is_bounded_and_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestra.liveview import _TASK_NAME_MAX

    long_first = "word " * 40  # 200 chars on the first line
    h = Harness(tmp_path, monkeypatch)
    run_id, job = h.dispatch(f"{long_first}\nsecond line detail\nthird line")
    h.identity(job, run_id=run_id, native_file="/tmp/confirmed.jsonl")

    title = h.presentation.titles[0]
    assert title.startswith("builder \u00b7 ")
    assert "\n" not in title  # single line
    assert title.endswith("\u2026")  # bounded with an ellipsis
    assert len(title) <= len("builder \u00b7 ") + _TASK_NAME_MAX + 1
    assert "second line" not in title  # only the first line is shown


def test_on_demand_known_job_title_uses_run_task_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An on-demand view of a known job in this attachment reuses the captured
    # run task label (same human task), with the role supplied by the job.
    h = Harness(tmp_path, monkeypatch)
    _run_id, job = h.dispatch("implement the widget", task_label="Ship the widget")
    h.renderer.resolved_source = Path("/tmp/child.jsonl")
    reply = _open(h, job)
    assert "error" not in reply
    assert h.presentation.titles == ["builder \u00b7 Ship the widget"]


def test_on_demand_known_job_title_falls_back_to_stored_task_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Historical/manual view with no transient run title: the task name is read
    # from the job's own structured Task artifact (its goal), never guessed.
    h = Harness(tmp_path, monkeypatch)
    _run_id, job = h.dispatch("Repair the parser edge case")
    h.runtime._run_titles.clear()  # simulate a view from another attachment
    h.renderer.resolved_source = Path("/tmp/child.jsonl")
    reply = _open(h, job)
    assert "error" not in reply
    assert h.presentation.titles == ["builder \u00b7 Repair the parser edge case"]
    assert job not in h.presentation.titles[0]


def test_on_demand_native_session_id_view_is_titled_from_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A view opened by the job's native session id resolves to the owning job,
    # so its tab title comes from the job's role — never a neutral label for
    # an unmatched arbitrary session.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()  # role builder, no dispatch title captured
    h.renderer.resolved_source = Path("/tmp/child.jsonl")
    reply = _open(h, _child_id(job))
    assert "error" not in reply
    assert h.presentation.titles == ["builder"]


# --- id-less on-demand default: this attachment's latest confirmed launch -----
#
# An omitted id on the shared live-view operation selects the core-owned default:
# the latest subagent launch CONFIRMED for the current attachment -- a trusted
# identity frame for a job this session owns -- tracked independently of
# automatic opening and still eligible after that subagent completed, or the
# concrete reason this attachment has none. An id-less request is a native user
# control's, so it arrives with the core default-target marker; an id-less
# request without that marker (the agent-facing tool's shape) still requires an
# explicit sessionId.


def _default(h: Harness) -> dict[str, Any]:
    """One id-less on-demand request, exactly as a native control forwards it."""
    reply = h.runtime.handle(
        {"kind": "request", "id": "lv", "operation": "liveview",
         "arguments": {"defaultTarget": True}}
    )
    assert reply is not None
    return reply


def test_id_less_liveview_reports_when_no_launch_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A job the queue knows -- even one already claimed and running -- is not a
    # confirmed launch: only a native identity frame this attachment received
    # is. With none, the request reports that concrete reason (what is missing is
    # the confirmation, never a claim that nothing ran) plus the explicit-id
    # alternative, and never guesses a target or opens an empty viewer.
    h = Harness(tmp_path, monkeypatch)
    job = h.add_job()
    h.start(job)  # queued work that never reported a native session identity
    reply = _default(h)
    assert "error" in reply
    assert "has been confirmed" in reply["error"]
    assert "attachment" in reply["error"]
    assert "has launched" not in reply["error"]  # never asserts nothing ran
    assert "native session id" in reply["error"]
    assert h.presentation.open_calls == []
    assert h.renderer.resolved_for == []  # no target was ever guessed


def test_id_less_liveview_opens_latest_confirmed_launch_after_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Automatic opening is disabled AND the subagent already finished: the launch
    # this attachment saw confirmed is still its default, opened through the same
    # on-demand path (the job's own child session, never the parent) with the
    # job's authoritative terminal footer and no wait intent.
    h = Harness(tmp_path, monkeypatch, enabled=False)
    run_id, job = h.dispatch("Review the retry logic", task_label="Retry review")
    h.identity(job, run_id=run_id, native_id=_child_id(job))
    assert h.presentation.open_calls == []  # automatic opening stays off

    h.finish(job, "succeeded")  # completion never retires the default target
    h.renderer.resolved_source = Path("/tmp/child.jsonl")

    reply = _default(h)
    assert "error" not in reply, reply
    assert reply["result"]["session_id"] == _child_id(job)
    assert h.renderer.resolved_for == [_child_id(job)]
    assert PARENT not in h.renderer.resolved_for
    assert h.renderer.wait_for == [False]  # on-demand never waits
    assert h.presentation.titles == ["builder \u00b7 Retry review"]
    footer = json.loads(h.renderer.status_files[0].read_text())
    assert footer["status"] == "succeeded"
    assert h.presentation.closed == []  # a manual viewer is never autoclosed


def test_id_less_liveview_defaults_to_latest_confirmed_not_queued_or_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default is the latest launch CONFIRMED FOR THIS ATTACHMENT: a newer
    # job that never launched and a newer confirmed launch belonging to another
    # session are both passed over, and a later confirmed launch of this
    # attachment then takes over the default.
    queued_run = "b" * 32
    foreign_run = "f" * 32
    h = Harness(tmp_path, monkeypatch, enabled=False)
    first = h.add_job()
    h.identity(first, native_id=_child_id(first))
    newer_queued = h.add_job(run=queued_run)
    h.start(newer_queued)  # newer, running, but never identity-confirmed here
    foreign = h.add_job(parent="pi:OTHER", run=foreign_run)
    h.identity(foreign, run_id=foreign_run, native_id=_child_id(foreign))
    h.renderer.resolved_source = Path("/tmp/child.jsonl")

    assert "error" not in _default(h)
    assert h.renderer.resolved_for == [_child_id(first)]

    # A newer confirmed launch for THIS attachment becomes the default.
    h.identity(newer_queued, run_id=queued_run, native_id=_child_id(newer_queued))
    assert "error" not in _default(h)
    assert h.renderer.resolved_for == [_child_id(first), _child_id(newer_queued)]
    assert _child_id(foreign) not in h.renderer.resolved_for


def test_explicit_id_overrides_the_id_less_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An explicit id always resolves exactly as before: it views the named job
    # even when this attachment has a newer confirmed launch, and asking once by
    # id leaves the default target untouched.
    older_run = "a" * 32
    h = Harness(tmp_path, monkeypatch, enabled=False)
    older = h.add_job(run=older_run)
    newer = h.add_job()
    h.identity(older, run_id=older_run, native_id=_child_id(older))
    h.identity(newer, native_id=_child_id(newer))  # the current default
    h.renderer.resolved_source = Path("/tmp/child.jsonl")

    assert "error" not in _open(h, older)
    assert h.renderer.resolved_for == [_child_id(older)]

    assert "error" not in _default(h)  # unaffected by the explicit request
    assert h.renderer.resolved_for == [_child_id(older), _child_id(newer)]


def test_id_less_liveview_default_is_scoped_to_its_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default is in-memory per attachment (no queue/durable state): a second
    # attachment over the SAME queue has seen no launch confirmed for itself, so
    # it gets the concrete reason and opens nothing while the first attachment's
    # confirmed launch stays its own default.
    h = Harness(tmp_path, monkeypatch, enabled=False)
    job = h.add_job()
    h.identity(job, native_id=_child_id(job))
    h.renderer.resolved_source = Path("/tmp/child.jsonl")
    assert "error" not in _default(h)  # the first attachment has its default

    frames: list[dict[str, Any]] = []
    other = session_mod.SessionRuntime(
        queue=h.queue,
        parent_session="pi:LV2",
        state_dir=h.config.runtime.state_dir,
        prompts=h.config.prompts,
        send=frames.append,
        mode="on",
        config=h.config,
        liveview_factory=lambda _cfg: h.view,
    )
    reply = other.handle(
        {"kind": "request", "id": "lv2", "operation": "liveview",
         "arguments": {"defaultTarget": True}}
    )
    assert reply is not None and "error" in reply
    assert "has been confirmed" in reply["error"]
    assert len(h.presentation.open_calls) == 1  # only the first attachment's own open
    assert h.renderer.resolved_for == [_child_id(job)]  # the second opened nothing


def test_id_less_default_never_replaces_a_required_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default belongs to the native user control's omission, not to "no id"
    # in general: with a confirmed launch already tracked, an id-less request
    # without the default-target marker (the model tool's shape) still names the
    # missing sessionId, and a marker that is not the boolean core was told to
    # accept is not treated as one.
    h = Harness(tmp_path, monkeypatch, enabled=False)
    job = h.add_job()
    h.identity(job, native_id=_child_id(job))
    for arguments in ({}, {"defaultTarget": "true"}, {"sessionId": "  "}):
        with pytest.raises(ValueError) as exc:
            h.runtime._op_liveview(arguments)
        assert "sessionId" in str(exc.value)
    assert h.presentation.open_calls == []
