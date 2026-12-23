"""Connected capability-gated tool-metadata over the real session runtime.

The host asks the core for its initial mode over the existing ``initial-mode``
request; the core now also answers with the capability-filtered management-tool
metadata so the live-view action is advertised only when the SHARED availability
check succeeds. These tests drive that operation end to end through the real
:class:`SessionRuntime` over a real SQLite queue and the REAL :class:`LiveView`
coordinator (controlled renderer/presentation fakes), so the gating, the
single-probe reuse, and the fail-safe behaviour are proven against the real
policy path rather than a mocked reply.

Covered behaviours:
* unavailable cmux -> the management-tool metadata omits the liveview action,
  its description guidance, and its ``sessionId`` target help; the ``/orch``
  manual surface is untouched;
* available cmux -> the liveview action and target help are advertised;
* the capability is evaluated ONCE per attachment and reused (a single
  presentation probe is shared by the initialization answer and later opens);
* automatic-opening being disabled never hides an otherwise-available manual
  live-view capability;
* a coordinator that raises on availability fails safe (advertis nothing)
  without aborting the initialization reply.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from orchestra import session as session_mod
from orchestra.config import load_orchestra_config
from orchestra.liveview import CallerContext, LiveView, LiveViewSettings, ViewerHandle
from orchestra.queue import JobQueue

REPO_ROOT = Path(__file__).resolve().parents[1]
PARENT = "pi:META1"


def _config_dir(tmp_path: Path, *, liveview_enabled: bool = True) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 300\nsoft_timeout: 240\nturn_limit: 60\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n"
        f"liveview_enabled: {'true' if liveview_enabled else 'false'}\n"
        "liveview_follow_focus: true\n"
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
        "    dispatch_hint: Build.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


class FakeRenderer:
    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        return (None, f"no saved source for {session_id!r}")

    def viewer_command(self, source: Path, *, wait: bool = False, status_file: Path | None = None) -> tuple[str, ...]:
        argv = ("node", "viewer.mjs", str(source))
        return argv + ("--wait",) if wait else argv


class CountingPresentation:
    """Presentation fake counting how many times availability probes cmux."""

    def __init__(self, *, probe_ok: bool) -> None:
        self.probe_ok = probe_ok
        self.probe_calls = 0

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        self.probe_calls += 1
        return (self.probe_ok, "pane-uuid" if self.probe_ok else "cmux control unavailable")

    def open(self, pane: str, command: tuple[str, ...], follow_focus: bool, title: str = "") -> tuple[ViewerHandle | None, str]:  # pragma: no cover - not opened here
        return (None, "not exercised")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:  # pragma: no cover - not exercised
        return (True, "")


class RaisingAvailability:
    """Coordinator double whose availability() raises (must fail safe)."""

    def automatic_open_enabled(self) -> bool:  # pragma: no cover - unused here
        return True

    def availability(self) -> tuple[bool, str]:
        raise RuntimeError("probe exploded")


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, view: Any, liveview_enabled: bool = True) -> session_mod.SessionRuntime:
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path, liveview_enabled=liveview_enabled)))
    config = load_orchestra_config()
    queue = JobQueue(Path(config.runtime.state_dir) / "queue.db")
    sent: list[dict[str, Any]] = []
    runtime = session_mod.SessionRuntime(
        queue=queue,
        parent_session=PARENT,
        state_dir=config.runtime.state_dir,
        prompts=config.prompts,
        send=sent.append,
        mode="on",
        config=config,
        liveview_factory=(lambda _cfg: view),
    )
    return runtime


def _real_view(*, probe_ok: bool, enabled: bool = True) -> tuple[LiveView, CountingPresentation]:
    pres = CountingPresentation(probe_ok=probe_ok)
    settings = LiveViewSettings(enabled=enabled, follow_focus=True, autoclose=False, autoclose_error=False)
    # One renderer per runtime the fixture config can select; its builder role
    # runs the pi runtime, so pi is the only registered runtime.
    view = LiveView(settings, {"pi": FakeRenderer()}, pres, CallerContext("3", "34"))
    return view, pres


def _initial_mode(runtime: session_mod.SessionRuntime) -> dict[str, Any]:
    reply = runtime._handle_control("r1", "initial-mode", {})
    assert reply is not None and reply["kind"] == "reply"
    return cast(dict[str, Any], reply["result"])


# --- availability drives the agent-facing projection ------------------------


def test_initial_mode_unavailable_hides_liveview_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    view, _pres = _real_view(probe_ok=False)
    runtime = _runtime(tmp_path, monkeypatch, view=view)
    result = _initial_mode(runtime)
    assert result["mode"] == "on"  # initialization still answers normally
    tools = result["tools"]
    assert "liveview" not in tools["actions"]
    assert sorted(tools["actions"]) == sorted(
        ["status", "history", "stop", "roles", "help", "doctor"]
    )
    assert "sessionId" not in tools["status"]["params"]
    desc = tools["status"]["description"].lower()
    assert "live view" not in desc and "liveview" not in desc


def test_initial_mode_available_advertises_liveview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    view, _pres = _real_view(probe_ok=True)
    runtime = _runtime(tmp_path, monkeypatch, view=view)
    tools = _initial_mode(runtime)["tools"]
    assert "liveview" in tools["actions"]
    assert "sessionId" in tools["status"]["params"]


def test_initial_mode_disabled_automatic_still_advertises_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # liveview_enabled=False gates only automatic opening; the manual capability
    # (and therefore the agent-facing action) stays advertised while cmux works.
    view, _pres = _real_view(probe_ok=True, enabled=False)
    runtime = _runtime(tmp_path, monkeypatch, view=view, liveview_enabled=False)
    tools = _initial_mode(runtime)["tools"]
    assert view.automatic_open_enabled is False  # automatic opening disabled
    assert "liveview" in tools["actions"]  # manual capability still advertised


# --- single probe reused across initialization and later use ----------------


def test_capability_probed_once_and_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    view, pres = _real_view(probe_ok=True)
    runtime = _runtime(tmp_path, monkeypatch, view=view)
    _initial_mode(runtime)
    assert pres.probe_calls == 1  # initialization evaluated the capability once
    # The automatic and manual open paths later reuse the cached result: the
    # real coordinator must not re-probe cmux for the same attachment.
    assert view.availability()[0] is True
    assert view.availability()[0] is True
    assert pres.probe_calls == 1  # no duplicate probe per request


# --- fail-safe capability on initialization ---------------------------------


def test_availability_failure_fails_safe_without_aborting_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path, monkeypatch, view=RaisingAvailability())
    result = _initial_mode(runtime)  # must not raise: capability is advisory
    assert result["mode"] == "on"
    assert "liveview" not in result["tools"]["actions"]
