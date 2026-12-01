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
    AutocloseDecision,
    CallerContext,
    LiveView,
    LiveViewSettings,
    ViewerHandle,
)


class FakeRenderer:
    def __init__(
        self,
        *,
        ok: bool = True,
        reason: str = "",
        source: Path | None = Path("/tmp/session.jsonl"),
        source_reason: str = "",
    ) -> None:
        self._ok = ok
        self._reason = reason
        self._source = source
        self._source_reason = source_reason
        self.available_calls = 0
        self.command_for: list[Path] = []
        self.wait_for: list[bool] = []
        self.status_files: list[Path] = []

    def available(self) -> tuple[bool, str]:
        self.available_calls += 1
        return (self._ok, self._reason)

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
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        self.probe_calls += 1
        return (self._probe_ok, self._probe_detail)

    def open(
        self, pane: str, command: tuple[str, ...], follow_focus: bool
    ) -> tuple[ViewerHandle | None, str]:
        self.open_calls.append((pane, command, follow_focus))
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
) -> LiveView:
    return LiveView(
        settings or _settings(),
        renderer or FakeRenderer(),
        presentation or FakePresentation(),
        CallerContext(workspace="3", surface="34"),
    )


# --- availability -----------------------------------------------------------


def test_renderer_unavailable_reports_reason_and_skips_probe() -> None:
    pres = FakePresentation()
    view = _view(renderer=FakeRenderer(ok=False, reason="no renderer"), presentation=pres)
    ok, reason = view.availability()
    assert ok is False and reason == "no renderer"
    assert pres.probe_calls == 0  # short-circuits before touching cmux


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
    view.open_for("job:1")
    view.open_for("job:2")
    assert pres.probe_calls == 1  # rechecked only on a new attachment, not per open


def test_automatic_open_enabled_reflects_enabled_only() -> None:
    assert _view(settings=_settings(enabled=True)).automatic_open_enabled is True
    assert _view(settings=_settings(enabled=False)).automatic_open_enabled is False


# --- open path --------------------------------------------------------------


def test_open_for_unavailable_does_not_open_tab() -> None:
    pres = FakePresentation()
    view = _view(renderer=FakeRenderer(ok=False, reason="no renderer"), presentation=pres)
    result = view.open_for("job:1")
    assert result.opened is False and result.handle is None
    assert pres.open_calls == []  # never launches a viewer when unavailable


def test_open_for_unreadable_source_never_opens_empty_viewer() -> None:
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1")
    assert result.opened is False and "not readable" in result.reason
    assert pres.open_calls == []  # no empty viewer launched
    assert view.tracked_sessions() == ()


def test_open_for_success_uses_source_path_and_follow_focus() -> None:
    src = Path("/tmp/orchestra-worker-job1.jsonl")
    renderer = FakeRenderer(source=src)
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres, settings=_settings(follow_focus=True))
    result = view.open_for("job:1")
    assert result.opened is True and result.handle is not None
    assert renderer.command_for == [src]  # viewer renders the resolved source
    pane, command, follow = pres.open_calls[0]
    assert pane == "pane:12" and command == ("viewer", str(src)) and follow is True
    assert view.tracked_sessions() == ("job:1",)


def test_open_for_respects_follow_focus_false() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(follow_focus=False))
    view.open_for("job:1")
    assert pres.open_calls[0][2] is False


def test_open_for_confirmed_source_opens_while_file_absent() -> None:
    # Automatic path: a native-runtime-confirmed path opens even when
    # resolve_source would report nothing readable yet, so the foreground viewer
    # can show a waiting message and follow the file on creation.
    confirmed = Path("/tmp/orchestra-worker-job1.jsonl")
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1", confirmed_source=confirmed)
    assert result.opened is True and result.handle is not None
    assert renderer.command_for == [confirmed]  # viewer renders the confirmed path
    assert pres.open_calls[0][1] == ("viewer", str(confirmed))
    assert view.tracked_sessions() == ("job:1",)


def test_open_for_confirmed_source_is_idempotent() -> None:
    confirmed = Path("/tmp/orchestra-worker-job1.jsonl")
    pres = FakePresentation()
    view = _view(presentation=pres)
    first = view.open_for("job:1", confirmed_source=confirmed)
    second = view.open_for("job:1", confirmed_source=confirmed)
    assert first.opened and second.reason == "already open"
    assert second.handle == first.handle
    assert len(pres.open_calls) == 1


def test_open_for_without_confirmed_source_still_fails_fast_on_missing() -> None:
    # Arbitrary on-demand resolve stays fail-fast: a missing/unreadable source
    # opens nothing when no confirmed path is supplied.
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    pres = FakePresentation()
    view = _view(renderer=renderer, presentation=pres)
    result = view.open_for("job:1")
    assert result.opened is False and "not readable" in result.reason
    assert pres.open_calls == []


def test_open_for_confirmed_source_unavailable_does_not_open() -> None:
    # A confirmed path cannot bypass an unavailable LiveView (no cmux/renderer).
    pres = FakePresentation()
    view = _view(renderer=FakeRenderer(ok=False, reason="no renderer"), presentation=pres)
    result = view.open_for("job:1", confirmed_source=Path("/tmp/x.jsonl"))
    assert result.opened is False
    assert pres.open_calls == []


def test_open_for_open_failure_reports_reason_and_does_not_track() -> None:
    pres = FakePresentation(open_ok=False)
    view = _view(presentation=pres)
    result = view.open_for("job:1")
    assert result.opened is False and "open failed" in result.reason
    assert view.tracked_sessions() == ()


def test_open_for_is_idempotent_per_session() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres)
    first = view.open_for("job:1")
    second = view.open_for("job:1")
    assert first.opened and second.opened and second.reason == "already open"
    assert second.handle == first.handle
    assert len(pres.open_calls) == 1  # a viewer is created once per session


def test_tracks_independent_viewers_per_session() -> None:
    view = _view()
    view.open_for("job:1")
    view.open_for("job:2")
    assert set(view.tracked_sessions()) == {"job:1", "job:2"}


# --- autoclose policy -------------------------------------------------------


def test_open_for_confirmed_source_requests_wait_intent() -> None:
    # The automatic (confirmed) path tells the renderer the source may not exist
    # yet, so the foreground viewer can announce a wait and follow on creation.
    renderer = FakeRenderer(source=None, source_reason="no saved messages yet")
    view = _view(renderer=renderer)
    view.open_for("job:1", confirmed_source=Path("/tmp/orchestra-worker-job1.jsonl"))
    assert renderer.wait_for == [True]


def test_open_for_on_demand_does_not_request_wait() -> None:
    # The arbitrary on-demand path resolves an existing readable source first,
    # so it never asks the renderer to wait.
    renderer = FakeRenderer(source=Path("/tmp/orchestra-worker-job1.jsonl"))
    view = _view(renderer=renderer)
    view.open_for("job:1")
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


# --- terminal closure -------------------------------------------------------


def test_on_terminal_closes_only_tracked_created_surface() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    opened = view.open_for("job:1", autoclose_eligible=True)
    assert opened.handle is not None
    decision = view.on_terminal("job:1", "succeeded")
    assert decision is AutocloseDecision.CLOSE
    assert pres.closed == [opened.handle]  # closed the exact created handle
    assert view.tracked_sessions() == ()


def test_on_terminal_keep_leaves_viewer_open_and_tracked() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=False, autoclose_error=False))
    view.open_for("job:1")
    decision = view.on_terminal("job:1", "failed")
    assert decision is AutocloseDecision.KEEP
    assert pres.closed == []  # never closed
    assert view.tracked_sessions() == ("job:1",)  # still readable


def test_on_terminal_non_success_status_is_error_outcome() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    view.open_for("job:1")
    assert view.on_terminal("job:1", "cancelled") is AutocloseDecision.KEEP  # non-success
    assert pres.closed == []


def test_on_terminal_untracked_session_closes_nothing() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    # Never opened (e.g. automatic opening disabled): nothing tracked, no policy, no close.
    assert view.on_terminal("job:1", "failed") is None
    assert pres.closed == []


def test_on_terminal_closes_only_the_finished_session() -> None:
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    b = view.open_for("builder:1", autoclose_eligible=True).handle
    view.open_for("verifier:1", autoclose_eligible=True)
    view.on_terminal("builder:1", "succeeded")
    assert pres.closed == [b]  # only the finished builder closes
    assert view.tracked_sessions() == ("verifier:1",)  # verifier viewer untouched


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
def test_core_publishes_viewer_identity_and_terminal_outcome(status: str) -> None:
    renderer = FakeRenderer()
    view = _view(renderer=renderer)
    view.open_for("native-session-1", role="intern")
    path = renderer.status_files[0]
    assert json.loads(path.read_text()) == {
        "session_id": "native-session-1", "role": "intern", "status": "following"
    }
    assert view.on_terminal("native-session-1", status) is AutocloseDecision.KEEP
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
    view.open_for("job:1", autoclose_eligible=False)
    path = renderer.status_files[0]
    assert json.loads(path.read_text())["status"] == "following"
    assert view.on_terminal("job:1", "succeeded") is AutocloseDecision.KEEP
    assert json.loads(path.read_text())["status"] == "succeeded"  # footer published
    assert pres.closed == []  # never closed
    assert view.tracked_sessions() == ("job:1",)  # still open/readable


def test_eligibility_first_created_retained_on_reuse() -> None:
    # A viewer first opened manually stays manual: a later automatic open that
    # resolves to the same session must NOT make it autoclose-eligible.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=True))
    first = view.open_for("job:1", autoclose_eligible=False)
    second = view.open_for("job:1", confirmed_source=Path("/tmp/x.jsonl"), autoclose_eligible=True)
    assert second.reason == "already open" and second.handle == first.handle
    assert len(pres.open_calls) == 1  # no duplicate tab
    assert view.on_terminal("job:1", "succeeded") is AutocloseDecision.KEEP
    assert pres.closed == []  # manual-first ownership retained: never closes


def test_autoclose_eligibility_first_created_retained_for_auto_first() -> None:
    # The converse: a viewer first opened automatically keeps its eligibility
    # when a later manual request reuses the same session surface.
    pres = FakePresentation()
    view = _view(presentation=pres, settings=_settings(autoclose=True, autoclose_error=False))
    auto = view.open_for("job:1", autoclose_eligible=True)
    manual = view.open_for("job:1", autoclose_eligible=False)
    assert manual.reason == "already open" and manual.handle == auto.handle
    assert view.on_terminal("job:1", "succeeded") is AutocloseDecision.CLOSE
    assert pres.closed == [auto.handle]  # auto-first ownership retained: closes
