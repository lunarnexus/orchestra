"""Core LiveView coordinator for read-only subagent session viewing.

One coordinator owns LiveView policy: configuration, one-shot availability,
the shared open path used by both automatic and user-requested viewing,
created-viewer tracking, and terminal-outcome closure. It contains no harness
imports and no cmux commands; native session discovery/rendering and cmux tab
operations live behind the two small adapter Protocols below, so the same
core policy can drive any harness.

The coordinator never opens a viewer for an unreadable source and never opens
the same session twice. Whether to *attempt* an open is decided by the caller
(the core session): ``automatic_open_enabled`` gates only automatic opening,
while user-requested viewing uses the same :meth:`LiveView.open_for` regardless
of that setting. ``open_for`` enforces the no-empty-viewer rule itself.

One coordinator serves every runtime. Each open names the runtime that produced
the session, and the coordinator renders through that runtime's registered
renderer; policy, tracking, and closure stay shared, so a second runtime needs
no second coordinator and no runtime name is baked into this module.

Completion observation and autoclose ownership are separate. A terminal
outcome observed for any viewer this coordinator created always publishes the
core-owned status (the viewer's completion footer); whether that same outcome
also *closes* the viewer is governed by the per-viewer autoclose-eligibility
flag captured at open time. So a user-requested (manual) viewer records its
job's terminal status exactly like an automatic one yet is never autoclosed,
regardless of the autoclose settings. Closure remains bounded to created-surface
ownership and to the connected originating session that constructed the
coordinator.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

# Display-only title constants. The coordinator composes a human tab title from
# the role and the task display name the core session supplies, so the
# presentation adapter never has to know about roles, goals, or shortening.
#
# The role label used when the native session carries no role (e.g. an
# arbitrary on-demand session). This is a legitimate display label, not an
# error fallback -- an empty role is a normal condition for non-job sessions.
_SESSION_LABEL = "Session"
# Bounded display width for a goal-derived task name: a tab title shows the
# assignment's first line capped so a long or multi-line goal stays readable.
# Fixed budget (no general abbreviation/format framework); a caller-supplied
# task label is preserved verbatim and never passed through this cap.
_TASK_NAME_MAX = 48


def shorten_display(text: str) -> str:
    """Return a bounded, single-line display name for a multi-line goal.

    Takes the first non-empty line and caps it at :data:`_TASK_NAME_MAX` with a
    trailing ellipsis. Used only for the goal-derived fallback title; a
    caller-supplied task label is preserved whole and never shortened here.
    """
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if len(first) <= _TASK_NAME_MAX:
        return first
    return first[:_TASK_NAME_MAX].rstrip() + "\u2026"


def _tab_title(role: str, task_name: str = "") -> str:
    """Compose the human tab title ``role \u00b7 task``, with no session/job id.

    ``role`` is the job's role when known (automatic and known-job manual views)
    and ``task_name`` is the display name the core session resolved for the run:
    the dispatch ``taskLabel`` when supplied, otherwise a shortened assignment
    goal. Either part may be absent -- an arbitrary native session carries
    neither -- and the title degrades to whichever part exists or, when both are
    empty, the legitimate :data:`_SESSION_LABEL` label rather than an error or a
    fabricated id.
    """
    label = role.strip()
    name = task_name.strip()
    if label and name:
        return f"{label} \u00b7 {name}"
    if label or name:
        return label or name
    return _SESSION_LABEL


class AutocloseDecision(Enum):
    """Outcome of an autoclose policy evaluation for one finished job."""

    CLOSE = "close"
    KEEP = "keep"


@dataclass(frozen=True)
class LiveViewSettings:
    """The four LiveView settings as parsed configuration values.

    Supplied by config parsing (a separate module); the coordinator stores them
    verbatim so behavior tests pass explicit values instead of pinning any
    shipped default. ``enabled`` gates automatic opening only; ``follow_focus``
    is applied at open; ``autoclose`` is the master closure switch and
    ``autoclose_error`` narrows which non-success outcomes it also closes (see
    :meth:`LiveView.autoclose_decision` for the full truth table).
    """

    enabled: bool
    follow_focus: bool
    autoclose: bool
    autoclose_error: bool


@dataclass(frozen=True)
class CallerContext:
    """Native caller identity for the requesting session, never prompt text.

    A harness resolves these from runtime context (e.g. cmux workspace and
    surface ids). They are passed to the presentation adapter so it can target
    the caller's exact pane rather than whatever surface happens to be focused.
    """

    workspace: str
    surface: str


@dataclass(frozen=True)
class ViewerHandle:
    """Identity of one viewer surface this coordinator created.

    ``surface_id`` is the created surface's stable identity (its UUID). Closure
    is restricted to this exact identity so an occupied or renumbered surface is
    never closed by mistake.
    """

    session_id: str
    surface_id: str
    pane: str


@dataclass(frozen=True)
class OpenResult:
    """Result of one open attempt through the shared open path."""

    opened: bool
    handle: ViewerHandle | None
    reason: str


class RendererAdapter(Protocol):
    """Harness-side contract: native session discovery and read-only rendering.

    ``resolve_source`` tolerates a session whose saved source is not readable
    yet and returns ``None`` with a reason in that case, so the coordinator can
    refuse to open an empty viewer. ``viewer_command`` returns the argv (data,
    never shell text) that launches a foreground read-only viewer following the
    given saved source.
    """

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        """Return (path, "") when the native session source is readable now,
        else (None, reason) including 'not readable yet'."""
        ...

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        """Return the foreground viewer argv that follows ``source`` read-only.

        ``wait`` is the coordinator's generic intent that the confirmed source
        may not exist yet on disk (the automatic-opening path, where a subagent
        confirms its log before its first message flushes). The renderer decides
        how to express that intent — for example a flag that makes the
        foreground viewer announce a wait and follow the path on creation, or no
        change at all. It carries no harness- or presentation-specific knowledge;
        the coordinator only states whether the path is confirmed-not-yet-created.
        """
        ...


class PresentationAdapter(Protocol):
    """Presentation-side contract (cmux): caller resolution and tab operations.

    ``probe`` performs one bounded, read-only control check that resolves the
    explicit caller to its pane; it never opens a tab, changes focus, classifies
    the transport, retries, or falls back to a focused surface. ``open`` creates
    one fresh surface in that exact pane running ``command`` with the requested
    focus and returns the created surface identity. ``close`` closes only the
    handle's exact surface identity.
    """

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        """Return (True, pane_ref) when control works and the caller's pane is
        resolved, else (False, reason)."""
        ...

    def open(
        self, pane: str, command: tuple[str, ...], follow_focus: bool, title: str = ""
    ) -> tuple[ViewerHandle | None, str]:
        """Create one fresh surface in ``pane`` running ``command``; return
        (handle, "") on success, else (None, reason).

        ``title`` is the core-owned human label for the created tab. The
        adapter applies it to the exact surface it created (never the ambient or
        focused surface) and never fails the open because of the title: a
        successfully created surface is returned even when the later title
        rename is refused, since an openable-but-untitled viewer is far better
        than orphaning a live tab. A title failure is reported as a console
        diagnostic by the adapter, not by returning ``None``.
        """
        ...

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        """Close exactly the handle's surface identity; return (ok, reason)."""
        ...


class LiveView:
    """Single coordinator for LiveView policy over two adapters."""

    def __init__(
        self,
        settings: LiveViewSettings,
        renderers: Mapping[str, RendererAdapter],
        presentation: PresentationAdapter,
        caller: CallerContext,
    ) -> None:
        """Bind policy to one renderer per runtime and one presentation adapter.

        ``renderers`` maps a runtime name to the renderer that renders that
        runtime's saved sessions. Both open paths select from this one mapping by
        the runtime the caller names, so a run mixing runtimes keeps one
        coordinator, one open path, and one set of tracked viewers.
        """
        self._settings = settings
        self._renderers = dict(renderers)
        self._presentation = presentation
        self._caller = caller
        self._availability: tuple[bool, str] | None = None
        self._pane: str | None = None
        self._handles: dict[str, ViewerHandle] = {}
        # Autoclose ownership captured when each viewer was first created.
        # Reusing an existing viewer never changes it, so a manually opened
        # viewer cannot become autoclose-eligible merely because a later
        # automatic open resolves to the same session.
        self._autoclose_eligible: dict[str, bool] = {}
        self._status_dir: TemporaryDirectory[str] | None = None
        self._status_files: dict[str, Path] = {}
        self._states: dict[str, dict[str, str]] = {}

    @property
    def automatic_open_enabled(self) -> bool:
        """Whether automatic opening is allowed; user-requested viewing ignores
        this and always uses :meth:`open_for`."""
        return self._settings.enabled

    def availability(self) -> tuple[bool, str]:
        """Return (available, reason_or_pane) for this attachment.

        Computed once and cached from one bounded presentation ``probe`` (the
        live cmux control check that resolves the caller's pane). Node/viewer
        launch readiness is the installation's responsibility; a viewer that
        fails to launch surfaces as an ordinary open failure, not a preflight.
        A later open failure is reported by :meth:`open_for`, never by mutating
        this cached result.
        """
        if self._availability is not None:
            return self._availability
        probe_ok, probe_detail = self._presentation.probe(self._caller)
        if not probe_ok:
            self._availability = (False, probe_detail)
            return self._availability
        self._pane = probe_detail
        self._availability = (True, "live view available")
        return self._availability

    def open_for(
        self,
        session_id: str,
        *,
        runtime: str,
        confirmed_source: Path | None = None,
        role: str = "",
        task_name: str = "",
        autoclose_eligible: bool = False,
    ) -> OpenResult:
        """Open one viewer for ``session_id`` through the shared open path.

        ``runtime`` names the runtime that produced ``session_id``; the
        coordinator selects that runtime's registered renderer for both source
        resolution and the viewer command. A runtime with no registered renderer
        opens nothing and reports that, rather than borrowing another runtime's
        viewer.

        ``task_name`` is the human display name the core session resolved for
        this session's run -- the dispatch ``taskLabel`` when supplied, otherwise
        a shortened assignment goal -- used only to compose the tab title (see
        :func:`_tab_title`). It is optional and never a session/job id; an empty
        value yields a title from the role alone (or the neutral session label).

        ``autoclose_eligible`` records the viewer's origin/ownership: it is True
        only for a viewer opened automatically as part of dispatch, and False
        (the default) for a user-requested viewer. It is captured once, when the
        viewer is first created; an idempotent reuse of an already-tracked viewer
        never changes it. It controls only closure (see :meth:`close_for`),
        never whether the viewer is opened or follows its source.

        ``confirmed_source`` is a session source path the native runtime has
        already confirmed for this session (supplied only by the trusted
        runtime transport during integration, never selected from prompt text).
        When given, the viewer opens for that exact path even if the file has
        not been created yet: the foreground viewer shows a waiting message and
        follows the path once it appears. This is the automatic-opening path,
        where a subagent may confirm its log before its first message flushes.

        Without ``confirmed_source`` (the arbitrary on-demand path) the native
        source is resolved fail-fast; an unreadable source returns without
        opening so no empty viewer is launched.

        Returns without opening when LiveView is unavailable, when the runtime
        has no registered renderer, or when the session already has a tracked
        viewer (idempotent). On success the created handle is tracked for
        terminal-outcome closure.
        """
        available, detail = self.availability()
        if not available:
            return OpenResult(False, None, detail)
        renderer = self._renderers.get(runtime)
        if renderer is None:
            return OpenResult(False, None, f"no live-view renderer for runtime {runtime!r}")
        existing = self._handles.get(session_id)
        if existing is not None:
            # First-created ownership is retained: a reused viewer keeps the
            # eligibility it was created with, never adopting the caller's.
            return OpenResult(True, existing, "already open")
        if confirmed_source is not None:
            source = confirmed_source
        else:
            resolved, source_reason = renderer.resolve_source(session_id)
            if resolved is None:
                return OpenResult(False, None, f"source not readable: {source_reason}")
            source = resolved
        status_file = self._publish_status(session_id, "following", role=role)
        command = renderer.viewer_command(
            source, wait=confirmed_source is not None, status_file=status_file
        )
        assert self._pane is not None  # set by a successful availability()
        title = _tab_title(role, task_name)
        handle, open_reason = self._presentation.open(
            self._pane, command, self._settings.follow_focus, title=title
        )
        if handle is None:
            return OpenResult(False, None, f"open failed: {open_reason}")
        self._handles[session_id] = handle
        self._autoclose_eligible[session_id] = autoclose_eligible
        return OpenResult(True, handle, "opened")

    def _publish_status(self, session_id: str, status: str, *, role: str = "") -> Path:
        """Publish core-owned display facts separately from the native transcript."""
        if self._status_dir is None:
            self._status_dir = TemporaryDirectory(prefix="orchestra-liveview-")
        if session_id not in self._status_files:
            self._status_files[session_id] = Path(self._status_dir.name) / f"{len(self._status_files)}.json"
            self._states[session_id] = {"session_id": session_id, "role": role}
        state = self._states[session_id]
        state["status"] = status
        path = self._status_files[session_id]
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(state), encoding="utf-8")
        pending.replace(path)
        return path

    def autoclose_decision(self, success: bool) -> AutocloseDecision:
        """Decide whether a finished job's viewer should close.

        ``autoclose`` is the master switch. The full truth table:

        === autoclose === autoclose_error === success === outcome ===
        false             (any)             any         KEEP
        true              (any)             true        CLOSE
        true              false             false       KEEP
        true              true              false       CLOSE

        So with autoclose disabled nothing ever closes, regardless of
        ``autoclose_error``; with it enabled every success closes and
        ``autoclose_error`` selects whether non-success outcomes also close or
        stay open for human inspection.
        """
        if not self._settings.autoclose:
            return AutocloseDecision.KEEP
        if success or self._settings.autoclose_error:
            return AutocloseDecision.CLOSE
        return AutocloseDecision.KEEP

    def publish_terminal(self, session_id: str, status: str) -> None:
        """Publish a finished job's authoritative status to its viewer footer.

        Acts only when a viewer was created for ``session_id`` (created-surface
        ownership): a session with no viewer publishes nothing. Publishing is
        the immediate per-job action, taken the moment that job reaches a
        terminal outcome, independent of whether the viewer is later closed.
        A repeated publish of the same status is a no-op — the in-memory state
        already carries it — so a deferred viewer whose run has not completed
        is not rewritten on every intervening evaluation pass. Closure is never
        performed here; it is the separate :meth:`close_for` decision, which the
        caller applies only once the whole run is terminal.
        """
        if session_id not in self._handles:
            return
        if self._states.get(session_id, {}).get("status") == status:
            return  # already published: skip a redundant status write while deferred
        self._publish_status(session_id, status)

    def close_for(
        self, session_id: str, status: str, *, run_failed: bool | None = None
    ) -> AutocloseDecision | None:
        """Apply autoclose policy to one finished job's viewer and close it.

        The caller invokes this only after the viewer's entire run is terminal
        (so the footer of a sibling still completing is not closed out from
        under an operator); the footer itself was already published by
        :meth:`publish_terminal`. Acts only when a viewer was created for
        ``session_id`` (created-surface ownership). Closure applies only to a
        viewer whose origin is autoclose-eligible (an automatic viewer): a
        user-requested viewer always stays open.

        ``run_failed`` is the caller's single run-level policy input: True when
        the whole run ended with ANY hard non-success OR ANY reported verdict
        failure, so the close policy for every eligible automatic viewer in the
        run is driven by the run's outcome, not each job's own status -- a
        succeeded builder whose verifier failed is therefore retained too (with
        the error flag off). When ``run_failed`` is None (no run grouping
        supplied) the decision falls back to the job's own ``status``, so a
        direct per-job close is unchanged. Either way ``success`` feeds the
        unchanged master-switch truth table.
        """
        if session_id not in self._handles:
            return None
        if not self._autoclose_eligible.get(session_id, False):
            return AutocloseDecision.KEEP
        success = not run_failed if run_failed is not None else status == "succeeded"
        decision = self.autoclose_decision(success)
        if decision is AutocloseDecision.CLOSE:
            handle = self._handles.pop(session_id)
            self._presentation.close(handle)
        return decision

    def close_all(self) -> None:
        """Best-effort close of the viewers this coordinator created."""
        for session_id, handle in list(self._handles.items()):
            try:
                ok, _ = self._presentation.close(handle)
            except Exception:  # noqa: BLE001, S112  # best-effort: close the rest
                continue
            if ok:
                self._handles.pop(session_id, None)

    def tracked_sessions(self) -> tuple[str, ...]:
        """Sessions with a viewer this coordinator created and still tracks."""
        return tuple(self._handles)
