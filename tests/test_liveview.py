"""Behavior tests for the core LiveView coordinator and its adapter contracts.

Adapters are controlled fakes implementing the frozen Protocols so coordinator
policy is tested independently of any harness or cmux process. Tests pass
explicit ``LiveViewSettings`` values as fixtures and never load or pin shipped
configuration defaults.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestra.liveview import (
    _TASK_NAME_MAX,
    AutocloseDecision,
    CallerContext,
    LiveView,
    LiveViewSettings,
    ViewerHandle,
    _tab_title,
    shorten_display,
)


class FakeRenderer:
    def __init__(
        self,
        *,
        source: Path | None = Path("/tmp/session.jsonl"),
        source_reason: str = "",
    ) -> None:
        self._source = source
        self._source_reason = source_reason
        self.command_for: list[Path] = []
        self.wait_for: list[bool] = []
        self.status_files: list[Path] = []

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        return (self._source, self._source_reason)

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        if status_file is not None:
            self.status_files.append(status_file)
        self.command_for.append(source)
        self.wait_for.append(wait)
        return ("viewer", str(source))


class FakePresentation:
    def __init__(
        self,
        *,
        probe_ok: bool = True,
        probe_detail: str = "pane:12",
        open_ok: bool = True,
    ) -> None:
        self._probe_ok = probe_ok
        self._probe_detail = probe_detail
        self._open_ok = open_ok
        self.probe_calls = 0
        self.open_calls: list[tuple[str, tuple[str, ...], bool]] = []
        self.titles: list[str] = []
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        self.probe_calls += 1
        return (self._probe_ok, self._probe_detail)

    def open(
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
        self.titles.append(title)
        if not self._open_ok:
            return (None, "surface create rejected")
        surface = f"surface:{len(self.open_calls)}-uuid"
        return (ViewerHandle(session_id=command[1].split("/")[-1], surface_id=surface, pane=pane), "")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        self.closed.append(handle)
        return (True, "")


def _settings(
    enabled: bool = True,
    follow_focus: bool = True,
    autoclose: bool = False,
    autoclose_error: bool = False,
) -> LiveViewSettings:
    return LiveViewSettings(enabled, follow_focus, autoclose, autoclose_error)


def _view(
    renderer: FakeRenderer | None = None,
    presentation: FakePresentation | None = None,
    settings: LiveViewSettings | None = None,
    renderers: dict[str, FakeRenderer] | None = None,
) -> LiveView:
    selected = renderers if renderers is not None else {"pi": renderer or FakeRenderer()}
    return LiveView(
        settings or _settings(),
        selected,
        presentation or FakePresentation(),
        CallerContext(workspace="3", surface="34"),
    )


# --- availability -----------------------------------------------------------


def test_probe_failure_reports_reason() -> None:
    pres = FakePresentation(probe_ok=False, probe_detail="cmux control unreachable")
    view = _view(presentation=pres)
    ok, reason = view.availability()
    assert ok is False and reason == "cmux control unreachable"


def test_availability_probe_runs_once_and_caches() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres)
    assert view.availability()[0] is True
    assert view.availability()[0] is True
    view.open_for("job:1", runtime="pi")
    view.open_for("job:2", runtime="pi")
    assert pres.probe_calls == 1  # rechecked only on a new attachment, not per open


def test_automatic_open_enabled_reflects_enabled_only() -> None:
    assert _view(settings=_settings(enabled=True)).automatic_open_enabled is True
    assert _view(settings=_settings(enabled=False)).automatic_open_enabled is False


# --- open path --------------------------------------------------------------


def test_open_for_selects_the_renderer_of_the_requested_runtime() -> None:
    # One coordinator serves every runtime: each open renders through the
    # renderer registered for that open's runtime, and a runtime with no
    # registered renderer opens nothing rather than borrowing another's viewer.
    pi = FakeRenderer(source=Path("/tmp/pi-session.jsonl"))
    hermes = FakeRenderer(source=Path("/tmp/hermes-session.jsonl"))
    pres = FakePresentation()
    view = _view(presentation=pres, renderers={"pi": pi, "hermes": hermes})

    # Automatic open: the runtime's own confirmed source, with wait intent.
    automatic = view.open_for(
        "pi-session",
        runtime="pi",
        confirmed_source=Path("/tmp/pi-child.jsonl"),
    )
    # User-requested open: the coordinator resolves that runtime's source.
    manual = view.open_for("hermes-session", runtime="hermes")
    # A runtime with no renderer never opens.
    unrendered = view.open_for("atlas-session", runtime="atlas")

    assert automatic.opened is True and manual.opened is True
    assert pi.command_for == [Path("/tmp/pi-child.jsonl")]
    assert hermes.command_for == [Path("/tmp/hermes-session.jsonl")]
    assert [command for _, command, _ in pres.open_calls] == [
        ("viewer", "/tmp/pi-child.jsonl"),
        ("viewer", "/tmp/hermes-session.jsonl"),
    ]
    assert unrendered.opened is False and "atlas" in unrendered.reason
    assert view.tracked_sessions() == ("pi-session", "hermes-session")


def test_open_for_unavailable_does_not_open_tab() -> None:
    # Unavailability is the single presentation probe failing (no cmux control);
    # the renderer is never consulted and no viewer launches.
    pres = FakePresentation(probe_ok=False, probe_detail="cmux control unreachable")
    view = _view(presentation=pres)
    result = view.open_for("job:1", runtime="pi")
    assert result.opened is False and result.handle is None
    assert pres.open_calls == []  # never launches a viewer when unavailable


def test_open_for_unreadable_source_never_opens_empty_viewer() -> None:
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1", runtime="pi")
    assert result.opened is False and "not readable" in result.reason
    assert pres.open_calls == []  # no empty viewer launched
    assert view.tracked_sessions() == ()


def test_open_for_success_uses_source_path_and_follow_focus() -> None:
    src = Path("/tmp/orchestra-worker-job1.jsonl")
    renderer = FakeRenderer(source=src)
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres, settings=_settings(follow_focus=True))
    result = view.open_for("job:1", runtime="pi")
    assert result.opened is True and result.handle is not None
    assert renderer.command_for == [src]  # viewer renders the resolved source
    pane, command, follow = pres.open_calls[0]
    assert pane == "pane:12" and command == ("viewer", str(src)) and follow is True
    assert view.tracked_sessions() == ("job:1",)


def test_open_for_respects_follow_focus_false() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(follow_focus=False))
    view.open_for("job:1", runtime="pi")
    assert pres.open_calls[0][2] is False


def test_open_for_confirmed_source_opens_while_file_absent() -> None:
    # Automatic path: a native-runtime-confirmed path opens even when
    # resolve_source would report nothing readable yet, so the foreground viewer
    # can show a waiting message and follow the file on creation.
    confirmed = Path("/tmp/orchestra-worker-job1.jsonl")
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1", confirmed_source=confirmed, runtime="pi")
    assert result.opened is True and result.handle is not None
    assert renderer.command_for == [confirmed]  # viewer renders the confirmed path
    assert pres.open_calls[0][1] == ("viewer", str(confirmed))
    assert view.tracked_sessions() == ("job:1",)


def test_open_for_confirmed_source_is_idempotent() -> None:
    confirmed = Path("/tmp/orchestra-worker-job1.jsonl")
    pres = FakePresentation()
    view = _view(presentation=pres)
    first = view.open_for("job:1", confirmed_source=confirmed, runtime="pi")
    second = view.open_for("job:1", confirmed_source=confirmed, runtime="pi")
    assert first.opened and second.reason == "already open"
    assert second.handle == first.handle
    assert len(pres.open_calls) == 1


def test_open_for_without_confirmed_source_still_fails_fast_on_missing() -> None:
    # Arbitrary on-demand resolve stays fail-fast: a missing/unreadable source
    # opens nothing when no confirmed path is supplied.
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1", runtime="pi")
    assert result.opened is False and "not readable" in result.reason
    assert pres.open_calls == []


def test_open_for_confirmed_source_unavailable_does_not_open() -> None:
    # A confirmed path cannot bypass an unavailable LiveView (cmux control down).
    pres = FakePresentation(probe_ok=False, probe_detail="cmux control unreachable")
    view = _view(presentation=pres)
    result = view.open_for("job:1", confirmed_source=Path("/tmp/x.jsonl"), runtime="pi")
    assert result.opened is False
    assert pres.open_calls == []


def test_open_for_open_failure_reports_reason_and_does_not_track() -> None:
    pres = FakePresentation(open_ok=False)
    view = _view(presentation=pres)
    result = view.open_for("job:1", runtime="pi")
    assert result.opened is False and "open failed" in result.reason
    assert view.tracked_sessions() == ()


def test_open_for_is_idempotent_per_session() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres)
    first = view.open_for("job:1", runtime="pi")
    second = view.open_for("job:1", runtime="pi")
    assert first.opened and second.opened and second.reason == "already open"
    assert second.handle == first.handle
    assert len(pres.open_calls) == 1  # a viewer is created once per session


def test_tracks_independent_viewers_per_session() -> None:
    view = _view()
    view.open_for("job:1", runtime="pi")
    view.open_for("job:2", runtime="pi")
    assert set(view.tracked_sessions()) == {"job:1", "job:2"}


# --- descriptive tab title --------------------------------------------------


def test_tab_title_uses_role_and_task_name_without_any_id() -> None:
    # A supplied task label renders ``role · task`` and carries no session/job id.
    assert _tab_title("builder", "Ship the widget") == "builder \u00b7 Ship the widget"
    assert _tab_title("verifier", "Ship the widget") == "verifier \u00b7 Ship the widget"


def test_tab_title_empty_role_falls_back_to_task_then_session_label() -> None:
    # A task name without a role still renders the task; neither part present
    # yields the legitimate neutral session label (never a fabricated id).
    assert _tab_title("", "Ship the widget") == "Ship the widget"
    assert _tab_title("   ", "  ") == "Session"
    assert _tab_title("") == "Session"


def test_shorten_display_takes_first_line_and_caps() -> None:
    # A goal fallback shows its first line; a long or multi-line goal stays
    # bounded and single-line so a tab title remains readable.
    assert shorten_display("  Fix the parser  \n\nmore detail here") == "Fix the parser"
    long_goal = "word " * 40  # 200 chars of prose
    shortened = shorten_display(long_goal)
    assert "\n" not in shortened
    assert shortened.endswith("\u2026")
    assert len(shortened) <= _TASK_NAME_MAX + 1
    # A short goal passes through without an ellipsis.
    assert shorten_display("short goal") == "short goal"


# The bounded display width the goal fallback is capped to.


def test_open_for_passes_role_and_task_title_to_presentation() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres)
    view.open_for(
        "native-xyz",
        role="builder",
        task_name="Ship the widget",
        confirmed_source=Path("/tmp/x.jsonl"), runtime="pi")
    assert pres.titles == ["builder \u00b7 Ship the widget"]


def test_open_for_two_jobs_one_run_share_task_role_differs_no_id() -> None:
    # Builder and verifier of one run share the human task name; only the role
    # differs, and neither title embeds a session or job id.
    pres = FakePresentation()
    view = _view(presentation=pres)
    view.open_for(
        "native-builder", role="builder", task_name="Ship the widget",
        confirmed_source=Path("/tmp/b.jsonl"), runtime="pi")
    view.open_for(
        "native-verifier", role="verifier", task_name="Ship the widget",
        confirmed_source=Path("/tmp/v.jsonl"), runtime="pi")
    assert pres.titles == ["builder \u00b7 Ship the widget", "verifier \u00b7 Ship the widget"]
    assert pres.titles[0] != pres.titles[1]
    assert "native-" not in pres.titles[0] and "native-" not in pres.titles[1]


def test_open_for_goal_fallback_title_when_no_task_name() -> None:
    # With no task name supplied, the title is the role alone (no id appended).
    pres = FakePresentation()
    view = _view(presentation=pres)
    view.open_for("native-xyz", role="builder", confirmed_source=Path("/tmp/x.jsonl"), runtime="pi")
    assert pres.titles == ["builder"]


def test_open_for_unknown_role_no_task_is_session_label() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres)
    view.open_for("arbitrary-native-session", runtime="pi")  # no role, no task (arbitrary view)
    assert pres.titles == ["Session"]


def test_open_for_title_failure_does_not_drop_handle() -> None:
    # The title is core-supplied; the adapter owns applying it. The coordinator
    # only sees the presentation result: a created handle is always tracked so a
    # title problem never orphans a live surface (rename-failure reporting lives
    # in the adapter, exercised in tests/test_cmux.py).
    pres = FakePresentation()
    view = _view(presentation=pres)
    result = view.open_for("native-xyz", role="builder", task_name="Ship it", runtime="pi")
    assert result.opened is True and result.handle is not None
    assert view.tracked_sessions() == ("native-xyz",)


# --- autoclose policy -------------------------------------------------------


def test_open_for_confirmed_source_requests_wait_intent() -> None:
    # The automatic (confirmed) path tells the renderer the source may not exist
    # yet, so the foreground viewer can announce a wait and follow on creation.
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    view = _view(renderer=renderer)
    view.open_for("job:1", confirmed_source=Path("/tmp/orchestra-worker-job1.jsonl"), runtime="pi")
    assert renderer.wait_for == [True]


def test_open_for_on_demand_does_not_request_wait() -> None:
    # The arbitrary on-demand path resolves an existing readable source first,
    # so it never asks the renderer to wait.
    renderer = FakeRenderer(source=Path("/tmp/orchestra-worker-job1.jsonl"))
    view = _view(renderer=renderer)
    view.open_for("job:1", runtime="pi")
    assert renderer.wait_for == [False]


def test_autoclose_default_keeps_success_and_error_open() -> None:
    view = _view(settings=_settings(autoclose=False, autoclose_error=False))
    assert view.autoclose_decision(True) is AutocloseDecision.KEEP
    assert view.autoclose_decision(False) is AutocloseDecision.KEEP


def test_autoclose_true_error_false_closes_success_keeps_error() -> None:
    view = _view(settings=_settings(autoclose=True, autoclose_error=False))
    assert view.autoclose_decision(True) is AutocloseDecision.CLOSE
    assert view.autoclose_decision(False) is AutocloseDecision.KEEP


def test_autoclose_true_error_true_closes_both() -> None:
    view = _view(settings=_settings(autoclose=True, autoclose_error=True))
    assert view.autoclose_decision(True) is AutocloseDecision.CLOSE
    assert view.autoclose_decision(False) is AutocloseDecision.CLOSE


def test_autoclose_master_disabled_keeps_every_outcome_regardless_of_error_flag() -> None:
    # Master switch false: nothing ever closes, whatever autoclose_error is.
    for autoclose_error in (False, True):
        view = _view(settings=_settings(autoclose=False, autoclose_error=autoclose_error))
        assert view.autoclose_decision(True) is AutocloseDecision.KEEP
        assert view.autoclose_decision(False) is AutocloseDecision.KEEP


@pytest.mark.parametrize(
    ("autoclose", "autoclose_error", "success", "expected"),
    [
        # autoclose master off -> KEEP for every combination and outcome.
        (False, False, True, AutocloseDecision.KEEP),
        (False, False, False, AutocloseDecision.KEEP),
        (False, True, True, AutocloseDecision.KEEP),
        (False, True, False, AutocloseDecision.KEEP),
        # autoclose on -> successes always close.
        (True, False, True, AutocloseDecision.CLOSE),
        (True, True, True, AutocloseDecision.CLOSE),
        # autoclose on -> non-success closes only when autoclose_error is set.
        (True, False, False, AutocloseDecision.KEEP),
        (True, True, False, AutocloseDecision.CLOSE),
    ],
)
def test_autoclose_decision_full_truth_table(
    autoclose: bool, autoclose_error: bool, success: bool, expected: AutocloseDecision
) -> None:
    # Complete, explicit truth table: autoclose is the master switch; no
    # combination is left unresolved.
    view = _view(settings=_settings(autoclose=autoclose, autoclose_error=autoclose_error))
    assert view.autoclose_decision(success) is expected


# --- terminal publish (footer) ----------------------------------------------


def test_publish_terminal_writes_footer_and_never_closes() -> None:
    renderer = FakeRenderer()
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres,
                 settings=_settings(autoclose=True, autoclose_error=True))
    view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    view.publish_terminal("job:1", "succeeded")
    assert json.loads(renderer.status_files[0].read_text())["status"] == "succeeded"
    assert pres.closed == []  # publish never closes; closing is close_for's job


def test_publish_terminal_untracked_publishes_nothing() -> None:
    renderer = FakeRenderer()
    view = _view(renderer=renderer)
    view.publish_terminal("job:1", "succeeded")  # never opened
    assert renderer.status_files == []  # no sidecar fabricated


def test_publish_terminal_repeated_same_status_does_not_rewrite() -> None:
    # A deferred viewer whose run has not completed is re-notified on every
    # intervening evaluation; an identical status must not rewrite the sidecar.
    renderer = FakeRenderer()
    view = _view(renderer=renderer)
    view.open_for("job:1", role="builder", runtime="pi")
    view.publish_terminal("job:1", "succeeded")
    path = renderer.status_files[0]
    mtime = path.stat().st_mtime_ns
    view.publish_terminal("job:1", "succeeded")  # identical -> skip the write
    assert path.stat().st_mtime_ns == mtime
    view.publish_terminal("job:1", "failed")  # a genuine change rewrites
    assert json.loads(path.read_text())["status"] == "failed"


# --- terminal close (policy) ------------------------------------------------


def test_close_for_closes_only_tracked_created_surface() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    opened = view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    assert opened.handle is not None
    decision = view.close_for("job:1", "succeeded")
    assert decision is AutocloseDecision.CLOSE
    assert pres.closed == [opened.handle]  # closed the exact created handle
    assert view.tracked_sessions() == ()


def test_close_for_keep_leaves_viewer_open_and_tracked() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=False, autoclose_error=False))
    view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    decision = view.close_for("job:1", "failed")
    assert decision is AutocloseDecision.KEEP
    assert pres.closed == []  # never closed
    assert view.tracked_sessions() == ("job:1",)  # still readable


def test_close_for_non_success_status_is_error_outcome() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    assert view.close_for("job:1", "cancelled") is AutocloseDecision.KEEP  # non-success
    assert pres.closed == []


def test_close_for_untracked_session_closes_nothing() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    # Never opened (e.g. automatic opening disabled): nothing tracked, no policy, no close.
    assert view.close_for("job:1", "failed") is None
    assert pres.closed == []


def test_close_for_closes_only_the_finished_session() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    b = view.open_for("builder:1", autoclose_eligible=True, runtime="pi").handle
    view.open_for("verifier:1", autoclose_eligible=True, runtime="pi")
    view.close_for("builder:1", "succeeded")
    assert pres.closed == [b]  # only the finished builder closes
    assert view.tracked_sessions() == ("verifier:1",)  # verifier viewer untouched


def test_close_for_run_failed_retains_succeeded_viewer_when_error_flag_off() -> None:
    # A succeeded job's own viewer is retained when the RUN failed and the
    # error flag is off: the run outcome (not the job's own status) drives the
    # close policy for every eligible automatic viewer.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view.open_for("builder:1", autoclose_eligible=True, runtime="pi")
    assert view.close_for("builder:1", "succeeded", run_failed=True) is AutocloseDecision.KEEP
    assert pres.closed == []
    assert view.tracked_sessions() == ("builder:1",)


def test_close_for_run_failed_closes_succeeded_viewer_when_error_flag_on() -> None:
    # With the error flag on, a failed run closes every eligible automatic
    # viewer -- including a job whose own status was succeeded.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    opened = view.open_for("builder:1", autoclose_eligible=True, runtime="pi")
    assert view.close_for("builder:1", "succeeded", run_failed=True) is AutocloseDecision.CLOSE
    assert pres.closed == [opened.handle]


def test_close_for_run_success_closes_eligible_viewer() -> None:
    # run_failed=False is the success policy: with autoclose on a succeeded run
    # closes its automatic viewer regardless of the error flag.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view.open_for("builder:1", autoclose_eligible=True, runtime="pi")
    assert view.close_for("builder:1", "succeeded", run_failed=False) is AutocloseDecision.CLOSE


def test_close_for_run_failed_true_keeps_manual_viewer_never_closed() -> None:
    # A user-requested viewer is never closed, even when the run failed and both
    # flags are on.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    view.open_for("job:1", autoclose_eligible=False, runtime="pi")
    assert view.close_for("job:1", "succeeded", run_failed=True) is AutocloseDecision.KEEP
    assert pres.closed == []


def test_close_for_run_failed_none_falls_back_to_own_status() -> None:
    # No run grouping supplied -> the job's own status governs (unchanged path).
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    assert view.close_for("job:1", "failed") is AutocloseDecision.KEEP  # own non-success
    view2 = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view2.open_for("job:1", autoclose_eligible=True, runtime="pi")
    assert view2.close_for("job:1", "succeeded") is AutocloseDecision.CLOSE  # own success


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_core_publishes_viewer_identity_and_terminal_outcome(status: str) -> None:
    renderer = FakeRenderer()
    view = _view(renderer=renderer)
    view.open_for("native-session-1", role="intern", runtime="pi")
    path = renderer.status_files[0]
    assert json.loads(path.read_text()) == {
        "session_id": "native-session-1", "role": "intern", "status": "following"
    }
    view.publish_terminal("native-session-1", status)
    assert json.loads(path.read_text())["status"] == status


# --- autoclose ownership (origin) vs completion observation -----------------


def test_ineligible_viewer_publishes_footer_but_never_closes() -> None:
    # A user-requested (ineligible) viewer records the authoritative terminal
    # status like an automatic viewer, yet never closes even when BOTH autoclose
    # flags are true.
    renderer = FakeRenderer()
    pres = FakePresentation()
    view = _view(
        renderer=renderer,
        presentation=pres,
        settings=_settings(autoclose=True, autoclose_error=True),
    )
    view.open_for("job:1", autoclose_eligible=False, runtime="pi")
    path = renderer.status_files[0]
    assert json.loads(path.read_text())["status"] == "following"
    view.publish_terminal("job:1", "succeeded")
    assert json.loads(path.read_text())["status"] == "succeeded"  # footer published
    assert view.close_for("job:1", "succeeded") is AutocloseDecision.KEEP
    assert pres.closed == []  # never closed
    assert view.tracked_sessions() == ("job:1",)  # still open/readable


def test_eligibility_first_created_retained_on_reuse() -> None:
    # A viewer first opened manually stays manual: a later automatic open that
    # resolves to the same session must NOT make it autoclose-eligible.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    first = view.open_for("job:1", autoclose_eligible=False, runtime="pi")
    second = view.open_for("job:1", confirmed_source=Path("/tmp/x.jsonl"), autoclose_eligible=True, runtime="pi")
    assert second.reason == "already open" and second.handle == first.handle
    assert len(pres.open_calls) == 1  # no duplicate tab
    assert view.close_for("job:1", "succeeded") is AutocloseDecision.KEEP
    assert pres.closed == []  # manual-first ownership retained: never closes


def test_autoclose_eligibility_first_created_retained_for_auto_first() -> None:
    # The converse: a viewer first opened automatically keeps its eligibility
    # when a later manual request reuses the same session surface.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    auto = view.open_for("job:1", autoclose_eligible=True, runtime="pi")
    manual = view.open_for("job:1", autoclose_eligible=False, runtime="pi")
    assert manual.reason == "already open" and manual.handle == auto.handle
    assert view.close_for("job:1", "succeeded") is AutocloseDecision.CLOSE
    assert pres.closed == [auto.handle]  # auto-first ownership retained: closes
