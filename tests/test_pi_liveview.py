"""Focused tests for the Pi LiveView renderer/resolver.

These exercise ``PiLiveViewRenderer`` (the Pi ``RendererAdapter``) against the
real environment: the actual ``node`` runtime and the bundled viewer script for
availability, the real Pi session-file discovery for source resolution, and
argv construction for subprocess safety. They avoid the shared Pi JS suites by
living in their own file, and they never dispatch a subagent or run an agent —
the renderer is read-only by contract.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from orchestra import pi_harness
from orchestra.pi_harness import (
    PiLiveViewRenderer,
    _default_viewer_path,
    worker_session_id,
)


@pytest.fixture
def session_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "sessions" / "--cwd--"
    root.mkdir(parents=True)
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "sessions"))
    return root


def _write_source(root: Path, session_id: str, mtime: float) -> Path:
    path = root / f"2026-01-01T00-00-00-000Z_{session_id}.jsonl"
    path.write_text('{"type":"session","version":3}\n', encoding="utf-8")
    import os

    os.utime(path, (mtime, mtime))
    return path


# --- availability: actual renderer prerequisites ---


def test_available_with_real_node_and_bundled_viewer() -> None:
    ok, reason = PiLiveViewRenderer().available()
    assert ok is True
    assert reason == ""


def test_available_reports_missing_viewer_script(tmp_path: Path) -> None:
    renderer = PiLiveViewRenderer(viewer_path=tmp_path / "absent.mjs")
    ok, reason = renderer.available()
    assert ok is False
    assert "viewer script not found" in reason


def test_available_reports_missing_node_runtime() -> None:
    renderer = PiLiveViewRenderer(node="definitely-not-a-real-node-binary-xyz")
    ok, reason = renderer.available()
    assert ok is False
    assert "node runtime" in reason


# --- resolve_source: fail-fast, never waits/retries/polls ---


def test_resolve_source_returns_existing_readable_log(
    session_dir: Path,
) -> None:
    session_id = worker_session_id("run:1")
    path = _write_source(session_dir, session_id, time.time())
    source, reason = PiLiveViewRenderer().resolve_source(session_id)
    assert source == path
    assert reason == ""


def test_resolve_source_picks_newest_matching_log(session_dir: Path) -> None:
    session_id = worker_session_id("run:1")
    older = _write_source(session_dir, session_id, 1_000.0)
    # A second matching source for the same id (different timestamp prefix is
    # irrelevant; newest-by-mtime wins, same rule as transcript discovery).
    newer = older.parent / f"2026-02-02T00-00-00-000Z_{session_id}.jsonl"
    newer.write_text('{"type":"session","version":3}\n', encoding="utf-8")
    import os

    os.utime(newer, (2_000.0, 2_000.0))
    source, _reason = PiLiveViewRenderer().resolve_source(session_id)
    assert source == newer


def test_resolve_source_missing_log_fails_without_waiting(
    session_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_sleep(*_args: object, **_kw: object) -> None:
        raise AssertionError("resolve_source must never sleep or retry")

    monkeypatch.setattr(time, "sleep", _no_sleep)
    source, reason = PiLiveViewRenderer().resolve_source("orchestra-worker-absent")
    assert source is None
    assert "no saved session source" in reason


def test_resolve_source_absent_session_dir_is_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(tmp_path / "nope"))
    started = time.monotonic()
    source, reason = PiLiveViewRenderer().resolve_source("anything")
    assert source is None
    assert "no saved session source" in reason
    assert time.monotonic() - started < 1.0


def test_resolve_source_read_only_does_not_create_or_modify(
    session_dir: Path,
) -> None:
    session_id = worker_session_id("run:1")
    path = _write_source(session_dir, session_id, time.time())
    before = path.read_bytes()
    PiLiveViewRenderer().resolve_source("orchestra-worker-does-not-exist")
    PiLiveViewRenderer().resolve_source(session_id)
    assert path.read_bytes() == before
    assert path.exists()


# --- viewer_command: safe argv, no shell string ---


def test_viewer_command_is_safe_argv_tuple() -> None:
    renderer = PiLiveViewRenderer()
    source = Path("/home/u/.pi/agent/sessions/x_orchestra-worker-run-1.jsonl")
    argv = renderer.viewer_command(source)
    assert isinstance(argv, tuple)
    assert all(isinstance(token, str) for token in argv)
    assert argv[0] == "node"
    assert argv[1] == str(_default_viewer_path())
    assert argv[2] == str(source)


def test_viewer_command_preserves_special_path_as_single_token() -> None:
    renderer = PiLiveViewRenderer(node="node")
    tricky = Path("/tmp/it's a $(rm -rf); test; pipe | source.jsonl")
    argv = renderer.viewer_command(tricky)
    # A tricky path stays exactly ONE argv element — never interpolated into a
    # shell string, so the presentation adapter passes it safely as data.
    assert argv[-1] == str(tricky)
    assert len(argv) == 3


def test_default_viewer_path_matches_bundled_script() -> None:
    # The derived path must point at the actual bundled viewer that ships in
    # this checkout (extensions/pi/liveview/viewer.mjs from repo root).
    derived = _default_viewer_path()
    repo_root = Path(pi_harness.__file__).resolve().parents[2]
    assert derived == repo_root / "extensions" / "pi" / "liveview" / "viewer.mjs"
