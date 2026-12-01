"""cmux presentation adapter for the core LiveView coordinator.

Implements the frozen :class:`orchestra.liveview.PresentationAdapter` contract
using the local ``cmux`` CLI: resolve the explicit caller surface to its pane,
open one fresh terminal surface in that exact pane with a safely quoted command
and an explicit focus flag, and close only the surface this adapter created.

Everything here is scoped to the caller's own workspace/surface; it never falls
back to whichever surface happens to be focused, never reuses an occupied
surface, and never closes a surface it did not create. No SSH classification,
retries, installs, focus-changing verbs, or probe tabs are performed.

The adapter is dependency-light (stdlib only) and drives ``cmux`` through a
small injectable runner so tests can exercise the subprocess boundary —
timeout/unavailable control, absent/stale/mismatched caller, malformed replies,
both focus flags, command metacharacters, and stable-UUID close — without
touching a real cmux instance or creating live tabs.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from orchestra.liveview import CallerContext, ViewerHandle

# Default local cmux binary and a bounded per-request timeout. The probe and
# open must fail promptly rather than hang on an unavailable control socket.
CMUX_BINARY = "cmux"
COMMAND_TIMEOUT_SECONDS = 5.0

# Env vars cmux sets inside its own terminals; used to derive the caller and to
# scope open/close when a probe has not run in this process.
_WORKSPACE_ENV = "CMUX_WORKSPACE_ID"
_SURFACE_ENV = "CMUX_SURFACE_ID"

# A created surface must be tracked by a stable identity, not a renumberable
# short ref (``surface:56``). Recognise UUID-shaped values as stable.
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

Runner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run argv as a list (never shell), capturing text, within ``timeout``.

    Raises :class:`FileNotFoundError` when the binary is absent and
    :class:`subprocess.TimeoutExpired` when the control request outlives the
    bound; callers translate these transport failures into actionable reasons.
    """
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


@dataclass(frozen=True)
class ControlUnavailable(Exception):
    """cmux control could not be reached (binary missing or request timed out).

    Carries the human-readable reason so the adapter can report an actionable,
    non-crashing ``False`` result instead of letting the transport error escape.
    """

    reason: str


def caller_from_env(env: Mapping[str, str] | None = None) -> CallerContext | None:
    """Derive the native caller context from cmux's own terminal environment.

    Returns ``None`` when either id is absent, so the caller can fail fast
    instead of guessing a target. This reads only the environment the cmux CLI
    already provides; it is not prompt-derived and never falls back to focus.
    """
    source = os.environ if env is None else env
    workspace = source.get(_WORKSPACE_ENV, "").strip()
    surface = source.get(_SURFACE_ENV, "").strip()
    if not workspace or not surface:
        return None
    return CallerContext(workspace=workspace, surface=surface)


class CmuxPresentationAdapter:
    """Presentation-side LiveView adapter backed by the ``cmux`` CLI.

    Construct one per caller (the coordinator is built once per originating
    session). ``probe`` records the validated caller workspace so later
    ``open``/``close`` calls are scoped to it; the environment is used as a
    fallback when the CLI itself resolves the same context.
    """

    def __init__(
        self,
        binary: str = CMUX_BINARY,
        *,
        timeout: float = COMMAND_TIMEOUT_SECONDS,
        runner: Runner | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._binary = binary
        self._timeout = timeout
        self._runner: Runner = runner if runner is not None else _default_runner
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._workspace: str | None = None

    # ---- transport -------------------------------------------------------

    def _control(
        self,
        subcommand: tuple[str, ...],
        extra: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Run one bounded ``cmux --json`` control request and parse its object.

        Translates a missing binary or a timeout into
        :class:`ControlUnavailable`. A non-zero exit or non-object/undecodable
        body is raised as :class:`ValueError` with an actionable excerpt — never
        swallowed — so callers surface malformed control responses faithfully.
        """
        argv = [self._binary, "--json", "--id-format", "both", *subcommand, *extra]
        try:
            result = self._runner(argv, self._timeout)
        except FileNotFoundError as exc:
            raise ControlUnavailable(f"cmux control unavailable: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ControlUnavailable(
                f"cmux control timed out after {self._timeout}s"
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ValueError(
                f"cmux {subcommand[0]} failed (exit {result.returncode}): "
                f"{detail[-500:] or '<no output>'}"
            )
        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"cmux {subcommand[0]} returned malformed JSON: {exc}; "
                f"stdout[:200]={result.stdout[:200]!r}"
            ) from exc
        if not isinstance(parsed, dict):
            # A non-object control reply is a malformed-response condition to
            # relay, not a programmer type error, so it is a ValueError like the
            # sibling malformed/exit failures this method raises.
            raise ValueError(  # noqa: TRY004 - malformed control response, not a type bug
                f"cmux {subcommand[0]} returned a non-object response: {parsed!r}"
            )
        return parsed

    def _resolve_workspace(self) -> str:
        """The caller workspace to scope a mutation, or ``""`` if unknown."""
        if self._workspace is not None:
            return self._workspace
        return self._env.get(_WORKSPACE_ENV, "").strip()

    # ---- PresentationAdapter contract ------------------------------------

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        """Resolve the explicit caller surface to its pane with one read request.

        Uses ``cmux identify`` scoped to the caller's own workspace and surface
        (never the focused one). Returns ``(True, pane_id)`` where ``pane_id`` is
        the caller's stable pane UUID — chosen over the renumberable ``pane_ref``
        so the later ``open`` targets the same pane even if refs renumber. Returns
        ``(False, reason)`` for an absent surface, a stale/mismatched surface, an
        unreachable control socket, or a malformed reply.
        """
        workspace = caller.workspace.strip()
        surface = caller.surface.strip()
        if not workspace or not surface:
            return False, "cmux caller context is missing a workspace or surface id"

        try:
            data = self._control(
                ("identify",),
                ("--workspace", workspace, "--surface", surface),
            )
        except (ControlUnavailable, ValueError) as exc:
            return False, str(exc)

        resolved = data.get("caller")
        if not isinstance(resolved, dict):
            return False, (
                f"caller surface {surface!r} not found in workspace {workspace!r} "
                "(absent or stale); cmux resolved no caller"
            )
        if resolved.get("surface_id") != surface or resolved.get("workspace_id") != workspace:
            return False, (
                f"caller surface {surface!r} resolved to a different surface/workspace "
                f"(surface_id={resolved.get('surface_id')!r}, "
                f"workspace_id={resolved.get('workspace_id')!r}); refusing to target it"
            )
        pane = resolved.get("pane_id")
        if not isinstance(pane, str) or not pane:
            return False, "cmux control response is missing the caller pane id"

        self._workspace = workspace
        return True, pane

    def open(
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        """Create one fresh terminal surface in ``pane`` running ``command``.

        The argv tuple is joined with :func:`shlex.join` so the terminal's shell
        reconstitutes the exact argv without re-interpreting any metacharacter,
        and the explicit ``--focus`` flag is passed from ``follow_focus`` (never
        assumed). The created surface's stable UUID is captured for later close.

        When ``title`` is supplied, the newly created surface's tab is renamed to
        it with one bounded ``tab-action`` rename targeting the created surface's
        exact UUID (``new-surface`` itself has no title flag). The rename passes
        no focus flag, because renaming a tab is not a focus-changing action and
        the target is the explicit UUID -- never the ambient or focused tab. A
        rename failure never orphans the created surface: the handle is returned
        and the failure is reported as a console diagnostic.
        """
        if not pane:
            return None, "cannot open a cmux surface without a target pane"
        if not command:
            return None, "cannot open a cmux surface with an empty command"

        workspace = self._resolve_workspace()
        argv = [
            "--type",
            "terminal",
            "--pane",
            pane,
            "--command",
            shlex.join(command),
            "--focus",
            "true" if follow_focus else "false",
        ]
        if workspace:
            argv += ["--workspace", workspace]

        try:
            data = self._control(("new-surface",), tuple(argv))
        except (ControlUnavailable, ValueError) as exc:
            return None, str(exc)

        surface_id = _created_surface_id(data)
        if surface_id is None:
            # new-surface exited 0 (it created a surface) but carried no stable
            # UUID to own/close. This is loud and truthful: a tab may remain open
            # untracked. No speculative recovery is attempted — no ref-based
            # cleanup, no extra control call, no ambient close — because closing a
            # surface we cannot identify by UUID would be unsafe. Report the
            # returned short ref (if any) so an operator can locate the tab.
            ref = _surface_ref(data)
            detail = "cmux created a surface but returned no stable identity; tab may remain open"
            if ref:
                detail += f" (returned surface_ref={ref!r})"
            else:
                detail += f" (no surface_ref in keys={sorted(data)!r})"
            return None, detail
        handle = ViewerHandle(session_id="", surface_id=surface_id, pane=pane)
        if title:
            self._rename_tab(handle, title)
        return handle, ""

    def _rename_tab(self, handle: ViewerHandle, title: str) -> None:
        """Rename the created surface's tab to ``title``; never orphan the surface.

        One bounded ``tab-action --action rename`` targeting the created surface's
        exact UUID (``rename-tab`` is its alias). No ``--focus`` flag is passed:
        rename is not a focus-changing action, and passing an inapplicable flag
        would only invite an assumption about focus behavior. On any control
        failure this prints an actionable console diagnostic (the established
        live-view stderr pattern) but does NOT raise: the surface was created
        successfully and must stay tracked/owned, so a title failure is loud but
        non-fatal -- it never turns a live tab into an orphan.
        """
        argv = [
            "--action",
            "rename",
            "--surface",
            handle.surface_id,
            "--title",
            title,
        ]
        workspace = self._resolve_workspace()
        if workspace:
            argv += ["--workspace", workspace]
        try:
            self._control(("tab-action",), tuple(argv))
        except (ControlUnavailable, ValueError) as exc:
            print(
                f"orchestra live view tab title failed for surface {handle.surface_id}: {exc}",
                file=sys.stderr,
                flush=True,
            )

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        """Close exactly the handle's surface identity, scoped to the workspace.

        Refuses a handle with no stable identity so it can never fall back to
        closing the focused/ambient surface. Only the created UUID is passed to
        ``close-surface``; unrelated or renumbered surfaces are left untouched.
        """
        surface_id = handle.surface_id.strip()
        if not surface_id:
            return False, "refusing to close: handle carries no surface identity"

        argv = ["--surface", surface_id]
        workspace = self._resolve_workspace()
        if workspace:
            argv += ["--workspace", workspace]

        try:
            self._control(("close-surface",), tuple(argv))
        except (ControlUnavailable, ValueError) as exc:
            return False, str(exc)
        return True, ""


def _surface_ref(data: Mapping[str, Any]) -> str | None:
    """Extract a created surface's short ref (e.g. ``surface:56``) for reporting.

    Diagnostic-only: a short ref renumbers and is never used to own or close a
    surface. Returns the first ref-bearing value, preferring the documented
    ``surface_ref`` field, else a ``surface:``-shaped value in the identity keys.
    """
    preferred = data.get("surface_ref")
    if isinstance(preferred, str) and preferred.strip():
        return preferred.strip()
    for key in ("surface", "id", "ref"):
        value = data.get(key)
        if (
            isinstance(value, str)
            and value.strip().lower().startswith("surface:")
            and not _UUID_RE.search(value)
        ):
            return value.strip()
    return None


def _created_surface_id(data: Mapping[str, Any]) -> str | None:
    """Extract the created surface's stable UUID from a new-surface reply.

    Prefers ``surface_id`` (the documented field under ``--id-format both``) and
    otherwise scans the identity-bearing keys for a UUID-shaped value. A bare
    short ref (e.g. ``surface:56``) is rejected: it renumbers and is unsafe to
    close later. Returns ``None`` when no stable id is present.
    """
    preferred = data.get("surface_id")
    if isinstance(preferred, str) and _UUID_RE.search(preferred):
        return preferred
    for key in ("surface_uuid", "id", "surface"):
        value = data.get(key)
        if isinstance(value, str) and _UUID_RE.search(value):
            match = _UUID_RE.search(value)
            assert match is not None  # guarded by the search above
            return match.group(0)
    return None
