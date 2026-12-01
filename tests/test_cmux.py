"""Controlled-subprocess tests for the cmux presentation adapter.

No real cmux instance, focus change, or live tab is touched: every test drives
CmuxPresentationAdapter through a fake runner that returns canned control
replies or raises transport errors, and asserts on the argv the adapter built.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Sequence

import pytest

from orchestra.cmux import (
    CmuxPresentationAdapter,
    caller_from_env,
)
from orchestra.liveview import CallerContext, PresentationAdapter, ViewerHandle

CALLER = CallerContext(
    workspace="8B876AE1-4EE7-4482-A28C-353F3FF98247",
    surface="E3BEE19E-5BB8-4AC0-94D0-4BA001578308",
)
PANE_UUID = "BDDD802D-08A2-49AC-B638-F0843B6E920F"
CREATED_UUID = "11111111-2222-3333-4444-555555555555"


class FakeRunner:
    """Records every argv and returns/raises a scripted outcome per call."""

    def __init__(
        self,
        outcomes: Sequence[
            tuple[int, object, str] | type[Exception]
        ],
    ) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        assert self._outcomes, f"unexpected extra cmux call: {argv!r}"
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, type) and issubclass(outcome, BaseException):
            raise outcome(argv, 5.0)
        returncode, payload, stderr = outcome
        stdout = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    @property
    def last(self) -> list[str]:
        return self.calls[-1]


def identify_payload(
    *, caller: object = "auto", workspace_id: str | None = None, surface_id: str | None = None,
    pane_id: str | None = None,
) -> dict[str, object]:
    """A realistic identify --id-format both reply, with overridable caller."""
    resolved: object
    if caller == "auto":
        resolved = {
            "surface_id": CALLER.surface if surface_id is None else surface_id,
            "workspace_id": CALLER.workspace if workspace_id is None else workspace_id,
            "pane_id": PANE_UUID if pane_id is None else pane_id,
            "pane_ref": "pane:12",
        }
    else:
        resolved = caller
    return {"caller": resolved, "focused": {"surface_id": "OTHER"}}


def flag_value(argv: Sequence[str], flag: str) -> str:
    idx = argv.index(flag)
    return argv[idx + 1]


# ---- probe ------------------------------------------------------------------


def test_probe_resolves_explicit_caller_to_stable_pane_uuid() -> None:
    runner = FakeRunner([(0, identify_payload(), "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is True
    assert detail == PANE_UUID  # stable UUID, not the renumberable pane:12 ref
    assert flag_value(runner.last, "--id-format") == "both"
    assert flag_value(runner.last, "--workspace") == CALLER.workspace
    assert flag_value(runner.last, "--surface") == CALLER.surface
    # read-only request: identify is the only subcommand, nothing focus-changing
    assert "identify" in runner.last
    assert not any(
        verb in runner.last for verb in ("focus-pane", "focus-panel", "select-workspace")
    )


def test_probe_is_idempotent_and_caches_nothing_across_calls() -> None:
    runner = FakeRunner([(0, identify_payload(), ""), (0, identify_payload(), "")])
    adapter = CmuxPresentationAdapter(runner=runner)
    assert adapter.probe(CALLER)[0] is True
    assert adapter.probe(CALLER)[0] is True


def test_probe_absent_caller_surface_reports_actionable_failure() -> None:
    # cmux identify returns caller: null for a stale/bogus surface, exit 0.
    runner = FakeRunner([(0, identify_payload(caller=None), "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "absent or stale" in detail


def test_probe_mismatched_surface_is_refused() -> None:
    runner = FakeRunner([(0, identify_payload(surface_id="DIFFERENT"), "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "different surface/workspace" in detail


def test_probe_mismatched_workspace_is_refused() -> None:
    runner = FakeRunner([(0, identify_payload(workspace_id="OTHER-WS"), "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "different surface/workspace" in detail


def test_probe_control_timeout_is_actionable_false() -> None:
    runner = FakeRunner([subprocess.TimeoutExpired])
    adapter = CmuxPresentationAdapter(runner=runner, timeout=0.01)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "timed out" in detail


def test_probe_control_unavailable_binary_is_actionable_false() -> None:
    runner = FakeRunner([FileNotFoundError])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "unavailable" in detail


def test_probe_malformed_json_is_surfaced_not_swallowed() -> None:
    runner = FakeRunner([(0, "{not valid json", "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "malformed JSON" in detail


def test_probe_non_object_reply_is_rejected() -> None:
    runner = FakeRunner([(0, "[1, 2, 3]", "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "non-object" in detail


def test_probe_missing_pane_id_is_actionable() -> None:
    runner = FakeRunner([(0, identify_payload(pane_id=""), "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "missing the caller pane id" in detail


def test_probe_nonzero_exit_is_actionable() -> None:
    runner = FakeRunner([(2, {}, "socket refused")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CALLER)

    assert ok is False
    assert "exit 2" in detail and "socket refused" in detail


def test_probe_missing_caller_context_is_refused_without_calling_cmux() -> None:
    runner = FakeRunner([])  # any cmux call would trip the assert
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, detail = adapter.probe(CallerContext(workspace="", surface="x"))

    assert ok is False
    assert "missing a workspace or surface id" in detail
    assert runner.calls == []


# ---- open -------------------------------------------------------------------


def test_open_focus_true_passes_explicit_focus_flag() -> None:
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"surface_id": CREATED_UUID, "surface_ref": "surface:99"}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    assert adapter.probe(CALLER)[0] is True

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=True)

    assert reason == "" and handle is not None
    assert flag_value(runner.last, "--focus") == "true"
    assert flag_value(runner.last, "--pane") == PANE_UUID
    assert flag_value(runner.last, "--type") == "terminal"
    assert flag_value(runner.last, "--workspace") == CALLER.workspace


def test_open_focus_false_preserves_attention() -> None:
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"surface_id": CREATED_UUID}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert reason == "" and handle is not None
    assert flag_value(runner.last, "--focus") == "false"


def test_open_requests_id_format_both_globally_in_new_surface_argv() -> None:
    """Regression: new-surface argv must include --id-format both as a global
    option so cmux returns a stable surface_id UUID, not only refs."""
    runner = FakeRunner(
        [(0, {"surface_id": CREATED_UUID, "surface_ref": "surface:99"}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    argv = runner.last
    # --id-format both must appear before the subcommand (global position)
    subcmd_idx = argv.index("new-surface")
    id_fmt_idx = argv.index("--id-format")
    assert id_fmt_idx < subcmd_idx, "--id-format must be a global option before subcommand"
    assert argv[id_fmt_idx + 1] == "both"
    # response follows the --id-format both contract: UUID in surface_id
    assert handle is not None and handle.surface_id == CREATED_UUID
    assert reason == ""


def test_open_captures_stable_uuid_not_renumberable_ref() -> None:
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"surface_id": CREATED_UUID, "surface_ref": "surface:7"}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, _ = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert handle is not None
    assert handle.surface_id == CREATED_UUID
    assert handle.pane == PANE_UUID


def test_open_ref_only_reply_flags_untracked_tab_without_recovery() -> None:
    # A new-surface reply with only a renumberable ref (no stable UUID) must not
    # yield a closeable handle. The adapter reports truthfully that cmux created a
    # surface it cannot track (the tab may remain open) and includes the returned
    # ref, while attempting NO speculative recovery: no retry, no ambient close.
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"surface_ref": "surface:7"}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert handle is None
    assert "created a surface but returned no stable identity" in reason
    assert "tab may remain open" in reason
    assert "surface:7" in reason  # returned ref reported for manual cleanup
    # exactly identify + one new-surface: zero retries.
    assert len(runner.calls) == 2
    # no speculative cleanup of an ambient/focused surface.
    assert not any("close-surface" in argv for argv in runner.calls)


def test_open_reply_with_no_ref_still_flags_untracked_tab() -> None:
    # A success reply with neither a UUID nor a ref is still reported as a
    # possibly-created, untracked tab (never masked as a normal no-tab result).
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"ok": True}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert handle is None
    assert "created a surface but returned no stable identity" in reason
    assert "tab may remain open" in reason
    assert len(runner.calls) == 2
    assert not any("close-surface" in argv for argv in runner.calls)


def test_open_quotes_argv_so_metacharacters_stay_data() -> None:
    command = (
        "pi",
        "--flag",
        "text with $VAR `id` $(whoami) ; pipe | and 'quote' \"dq\" \\back tab\there",
    )
    runner = FakeRunner(
        [(0, identify_payload(), ""), (0, {"surface_id": CREATED_UUID}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(PANE_UUID, command, follow_focus=False)

    assert reason == "" and handle is not None
    # The whole command is ONE argv element handed to cmux (no local shell),
    # and it re-tokenizes back to the exact original argv.
    command_token = flag_value(runner.last, "--command")
    assert shlex.split(command_token) == list(command)


def test_open_transport_failure_is_actionable_none() -> None:
    runner = FakeRunner([(0, identify_payload(), ""), FileNotFoundError])
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert handle is None
    assert "unavailable" in reason


def test_open_without_pane_or_command_is_refused() -> None:
    runner = FakeRunner([])
    adapter = CmuxPresentationAdapter(runner=runner)

    assert adapter.open("", ("pi",), follow_focus=False)[1] == "cannot open a cmux surface without a target pane"
    assert adapter.open(PANE_UUID, (), follow_focus=False)[1] == "cannot open a cmux surface with an empty command"
    assert runner.calls == []


# ---- open: descriptive tab title -------------------------------------------


def test_open_with_title_renames_created_surface_by_exact_uuid() -> None:
    # new-surface has no title flag, so the adapter renames the just-created
    # surface's tab with one bounded tab-action rename targeting its exact UUID.
    runner = FakeRunner(
        [
            (0, identify_payload(), ""),
            (0, {"surface_id": CREATED_UUID, "surface_ref": "surface:99"}, ""),
            (0, {"ok": True}, ""),
        ]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)

    handle, reason = adapter.open(
        PANE_UUID, ("pi", "view"), follow_focus=False, title="builder \u00b7 abcde\u2026f123-1"
    )

    assert reason == "" and handle is not None
    # exactly one create + one rename (no retry).
    assert len(runner.calls) == 3
    rename = runner.last
    assert "tab-action" in rename
    assert flag_value(rename, "--action") == "rename"
    # targets the created surface's stable UUID, never the caller/ambient surface.
    assert flag_value(rename, "--surface") == CREATED_UUID
    assert CALLER.surface not in rename
    assert flag_value(rename, "--title") == "builder \u00b7 abcde\u2026f123-1"


def test_open_title_rename_passes_no_focus_flag() -> None:
    # Renaming a tab is not a focus-changing action; the rename must not assume
    # or pass a focus flag, so it never steals ambient focus.
    runner = FakeRunner(
        [(0, {"surface_id": CREATED_UUID}, ""), (0, {"ok": True}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)

    adapter.open(PANE_UUID, ("pi", "view"), follow_focus=True, title="verifier \u00b7 x")

    rename = runner.last
    assert "tab-action" in rename
    assert "--focus" not in rename


def test_open_title_metacharacters_stay_data_in_rename_argv() -> None:
    # The title is ONE argv element handed straight to cmux (no local shell), so
    # shell metacharacters in it remain literal data, never re-interpreted.
    title = 'a"b\'c$d;e|f&g(h) `id` \\back; "quote"'
    runner = FakeRunner(
        [(0, {"surface_id": CREATED_UUID}, ""), (0, {"ok": True}, "")]
    )
    adapter = CmuxPresentationAdapter(runner=runner)

    adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False, title=title)

    rename = runner.last
    assert flag_value(rename, "--title") == title


def test_open_title_omitted_when_empty_makes_no_rename_call() -> None:
    # Default (no title) keeps the original single-call open path: no rename.
    runner = FakeRunner([(0, {"surface_id": CREATED_UUID}, "")])
    adapter = CmuxPresentationAdapter(runner=runner)

    handle, reason = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)

    assert reason == "" and handle is not None
    assert len(runner.calls) == 1  # only new-surface, no tab-action rename
    assert not any("tab-action" in argv for argv in runner.calls)


def test_open_rename_failure_keeps_handle_and_warns_loudly(capsys: pytest.CaptureFixture[str]) -> None:
    # A failed rename must NOT orphan the successfully created surface: the
    # handle is still returned (so completion/autoclose still own it) and the
    # actual operation error is reported on stderr, never silently swallowed.
    runner = FakeRunner(
        [
            (0, {"surface_id": CREATED_UUID}, ""),
            (1, {}, "rename refused"),
        ]
    )
    adapter = CmuxPresentationAdapter(runner=runner, env={"CMUX_WORKSPACE_ID": "ENVWS"})

    handle, reason = adapter.open(
        PANE_UUID, ("pi", "view"), follow_focus=False, title="builder \u00b7 x-1"
    )

    # Created surface is preserved as a successful, owned handle.
    assert handle is not None and handle.surface_id == CREATED_UUID
    assert reason == ""
    # The real failure is surfaced to stderr, not hidden.
    err = capsys.readouterr().err
    assert "tab title failed" in err
    assert CREATED_UUID in err
    assert "rename refused" in err


def test_open_rename_transport_failure_keeps_handle_and_warns(capsys: pytest.CaptureFixture[str]) -> None:
    # A transport-level rename failure (timeout) likewise keeps the handle and
    # reports the actual reason, never turning a live tab into an orphan.
    runner = FakeRunner(
        [(0, {"surface_id": CREATED_UUID}, ""), subprocess.TimeoutExpired]
    )
    adapter = CmuxPresentationAdapter(runner=runner, timeout=0.01)

    handle, reason = adapter.open(
        PANE_UUID, ("pi", "view"), follow_focus=False, title="builder \u00b7 x-1"
    )

    assert handle is not None and reason == ""
    err = capsys.readouterr().err
    assert "tab title failed" in err and "timed out" in err


# ---- close ------------------------------------------------------------------


def test_close_only_closes_owned_uuid_with_workspace_scoping() -> None:
    runner = FakeRunner(
        [
            (0, identify_payload(), ""),
            (0, {"surface_id": CREATED_UUID}, ""),
            (0, {"ok": True}, ""),
        ]
    )
    adapter = CmuxPresentationAdapter(runner=runner)
    adapter.probe(CALLER)
    handle, _ = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)
    assert handle is not None

    ok, reason = adapter.close(handle)

    assert ok is True and reason == ""
    assert flag_value(runner.last, "--surface") == CREATED_UUID
    assert flag_value(runner.last, "--workspace") == CALLER.workspace
    # never targets the focused/ambient surface
    assert CALLER.surface not in runner.last


def test_close_refuses_handle_without_identity() -> None:
    runner = FakeRunner([])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, reason = adapter.close(ViewerHandle(session_id="s", surface_id="", pane=PANE_UUID))

    assert ok is False
    assert "no surface identity" in reason
    assert runner.calls == []


def test_close_failure_reports_actionable_reason() -> None:
    runner = FakeRunner([(1, {}, "surface not found")])
    adapter = CmuxPresentationAdapter(runner=runner)

    ok, reason = adapter.close(ViewerHandle(session_id="s", surface_id=CREATED_UUID, pane=PANE_UUID))

    assert ok is False
    assert "surface not found" in reason


def test_close_transport_failure_is_actionable_false() -> None:
    runner = FakeRunner([subprocess.TimeoutExpired])
    adapter = CmuxPresentationAdapter(runner=runner, timeout=0.01)

    ok, reason = adapter.close(ViewerHandle(session_id="s", surface_id=CREATED_UUID, pane=PANE_UUID))

    assert ok is False
    assert "timed out" in reason


# ---- contract + env derivation ---------------------------------------------


def test_adapter_satisfies_presentation_adapter_protocol() -> None:
    adapter: PresentationAdapter = CmuxPresentationAdapter(runner=FakeRunner([]))
    for name in ("probe", "open", "close"):
        assert callable(getattr(adapter, name))


def test_caller_from_env_requires_both_ids() -> None:
    assert caller_from_env({"CMUX_WORKSPACE_ID": "w", "CMUX_SURFACE_ID": "s"}) == CallerContext("w", "s")
    assert caller_from_env({"CMUX_WORKSPACE_ID": "w"}) is None
    assert caller_from_env({"CMUX_SURFACE_ID": "s"}) is None
    assert caller_from_env({}) is None


def test_open_and_close_scope_to_env_workspace_without_probe() -> None:
    # When probe has not run, open/close fall back to CMUX_WORKSPACE_ID scope.
    runner = FakeRunner(
        [(0, {"surface_id": CREATED_UUID}, ""), (0, {"ok": True}, "")]
    )
    adapter: CmuxPresentationAdapter = CmuxPresentationAdapter(
        runner=runner, env={"CMUX_WORKSPACE_ID": "ENVWS"}
    )

    handle, _ = adapter.open(PANE_UUID, ("pi", "view"), follow_focus=False)
    assert handle is not None
    assert flag_value(runner.calls[0], "--workspace") == "ENVWS"
    adapter.close(handle)
    assert flag_value(runner.calls[1], "--workspace") == "ENVWS"
