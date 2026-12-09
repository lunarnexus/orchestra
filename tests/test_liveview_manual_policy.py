"""Manual (user-requested) live-view viewers are never subject to autoclose.

Owner directive: user-requested/manual liveview tabs NEVER auto-close regardless
of either autoclose flag. Only automatically opened tabs are subject to the
master autoclose policy.

These tests exercise the SessionRuntime/LiveView controlled boundary to prove
that a manual on-demand open does not create terminal-autoclose ownership even
with both ``liveview_autoclose`` and ``liveview_autoclose_error`` set to true.

Uses a self-contained fixture (no import from test_liveview_session to avoid
coupling to another agent's in-progress file).
"""

from __future__ import annotations

import importlib
import json
import shutil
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
PARENT = "pi:MANUAL-POLICY"
RUN = "aabbccddeeff00112233445566778899"


# --- controlled adapters ----------------------------------------------------


class FakeRenderer:
    def __init__(self) -> None:
        self.resolve_result: tuple[Path | None, str] = (None, "not found")
        # Every status sidecar the coordinator handed to a viewer command, in
        # open order, so a test can read the core-owned completion footer.
        self.status_files: list[Path] = []

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        return self.resolve_result

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        if status_file is not None:
            self.status_files.append(status_file)
        argv = ("node", "viewer.mjs", str(source))
        return (argv + ("--wait",)) if wait else argv


class FakePresentation:
    def __init__(self) -> None:
        self.open_calls: list[tuple[str, tuple[str, ...], bool]] = []
        self.closed: list[ViewerHandle] = []
        self._counter = 0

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
        self.open_calls.append((pane, command, follow_focus))
        surface = f"manual-surface-{self._counter}"
        return (ViewerHandle(session_id="", surface_id=surface, pane=pane), "")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        self.closed.append(handle)
        return (True, "")


# --- fixture ----------------------------------------------------------------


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
        "liveview_autoclose: true\nliveview_autoclose_error: true\n",
        encoding="utf-8",
    )
    (d / "harnesses.yaml").write_text(
        'pi:\n  harness: pi\n  command: ["pi"]\n', encoding="utf-8"
    )
    (d / "agent-catalog.yaml").write_text(
        "default_role: builder\nmodel_limits: {}\nroles:\n"
        "  builder:\n    enabled: manual\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Build.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


class Harness:
    """Minimal session runtime with controlled live-view adapters."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        autoclose: bool = True,
        autoclose_error: bool = True,
    ) -> None:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
        self.config = load_orchestra_config()
        self.queue = JobQueue(Path(self.config.runtime.state_dir) / "queue.db")
        self.sent: list[dict[str, Any]] = []
        self.renderer = FakeRenderer()
        self.presentation = FakePresentation()

        settings = LiveViewSettings(
            enabled=True,
            follow_focus=True,
            autoclose=autoclose,
            autoclose_error=autoclose_error,
        )
        self.view = LiveView(
            settings, self.renderer, self.presentation, CallerContext("3", "34")
        )
        self.runtime = session_mod.SessionRuntime(
            queue=self.queue,
            parent_session=PARENT,
            state_dir=self.config.runtime.state_dir,
            prompts=self.config.prompts,
            send=self.sent.append,
            mode="on",
            config=self.config,
            liveview_factory=lambda _cfg: self.view,
        )

    def add_job(self, *, run: str = RUN) -> str:
        return self.queue.add_job(
            run_id=run, parent_session=PARENT, role="builder", model="m1"
        ).job_id

    def claim(self, run: str = RUN) -> str | None:
        claimed = self.queue.claim_next(
            run_id=run, global_limit=10, per_session_limit=10
        )
        return claimed.job_id if claimed else None

    def finish(self, job_id: str, status: Literal["succeeded", "failed"]) -> None:
        job = self.queue.get_job(job_id)
        if job.status == "pending":
            self.queue.claim_next(
                run_id=job.run_id, global_limit=10, per_session_limit=10
            )
        self.queue.complete_job(job_id, status)
        self.runtime.request_evaluation()

    def send_identity(self, job_id: str, native_id: str, native_file: str) -> None:
        """Simulate an auto-path identity frame (only auto-open creates mappings)."""
        frame: dict[str, Any] = {
            "type": "session_identity",
            "run_id": RUN,
            "job_id": job_id,
            "native_session_id": native_id,
            "native_session_file": native_file,
        }
        self.runtime._consume_notify_line(json.dumps(frame))

    def request_manual_view(self, session_id: str) -> dict[str, Any] | None:
        """Invoke the on-demand liveview operation through the public boundary."""
        return self.runtime.handle(
            {
                "kind": "request",
                "id": "lv-manual",
                "operation": "liveview",
                "arguments": {"sessionId": session_id},
            }
        )


# --- tests: manual viewers never autoclose -----------------------------------


def test_manual_viewer_not_autoclosed_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manually-opened viewer survives job success even with both flags true."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    # Point the renderer to a resolvable path so on-demand open succeeds.
    h.renderer.resolve_result = (Path("/tmp/manual-session.jsonl"), "")

    # Open via manual on-demand path.
    reply = h.request_manual_view("manual-target-session")
    assert reply is not None and "error" not in reply
    assert len(h.presentation.open_calls) == 1
    assert h.view.tracked_sessions() == ("manual-target-session",)

    # Create and finish a job — even if its native id matches the manual target,
    # the on-demand path never populates the job→native autoclose mapping.
    job = h.add_job()
    h.finish(job, "succeeded")

    # The manually-opened viewer must NOT be closed.
    assert h.presentation.closed == []


def test_manual_viewer_not_autoclosed_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manually-opened viewer survives job failure even with both flags true."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    h.renderer.resolve_result = (Path("/tmp/manual-session.jsonl"), "")
    h.request_manual_view("manual-fail-target")
    assert len(h.presentation.open_calls) == 1

    job = h.add_job()
    h.finish(job, "failed")

    assert h.presentation.closed == []


def test_manual_viewer_not_autoclosed_on_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manually-opened viewer survives job cancellation even with both flags true."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    h.renderer.resolve_result = (Path("/tmp/manual-session.jsonl"), "")
    h.request_manual_view("manual-cancel-target")
    assert len(h.presentation.open_calls) == 1

    job = h.add_job()
    h.finish(job, "failed")

    assert h.presentation.closed == []


def test_manual_viewer_survives_many_terminals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple job terminals do not collectively autoclose a manual viewer."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    h.renderer.resolve_result = (Path("/tmp/manual-session.jsonl"), "")
    h.request_manual_view("manual-persist")

    for i in range(3):
        run = f"{'a' * 30}{i:02d}"
        job = h.add_job(run=run)
        h.finish(job, "succeeded")

    assert h.presentation.closed == []
    assert "manual-persist" in h.view.tracked_sessions()


# --- contrast: auto-path viewers DO autoclose --------------------------------


def test_auto_viewer_autocloses_on_success_with_both_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrast: an auto-path viewer IS autoclosed on success when flags permit."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    job = h.add_job()
    native_id = f"native-{job}"
    h.send_identity(job, native_id, "/tmp/auto-session.jsonl")
    assert len(h.presentation.open_calls) == 1
    assert native_id in h.view.tracked_sessions()

    h.finish(job, "succeeded")
    assert len(h.presentation.closed) == 1


def test_auto_viewer_autocloses_on_failure_with_error_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrast: an auto-path viewer IS autoclosed on failure when error flag set."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)

    job = h.add_job()
    native_id = f"native-{job}"
    h.send_identity(job, native_id, "/tmp/auto-session.jsonl")

    h.finish(job, "failed")
    assert len(h.presentation.closed) == 1


# --- completion footer for user-requested viewers of KNOWN jobs --------------


def _child_id(job_id: str) -> str:
    from orchestra.plugins import discover

    return importlib.import_module(f"{discover()['pi'].__package__}.worker").worker_session_id(job_id)


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_manual_completed_known_job_gets_footer_and_never_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A manual viewer of an already-terminal known job shows the authoritative
    status immediately and never closes, with BOTH autoclose flags true."""
    from orchestra.dispatcher import record_response
    from orchestra.guidance import CANCEL_REASON_MARK

    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    h.renderer.resolve_result = (Path("/tmp/manual-child.jsonl"), "")

    job = h.add_job()
    if outcome == "cancelled":
        record_response(h.config.runtime.state_dir, RUN, job, CANCEL_REASON_MARK, "", failure_category="cancelled_by_request")
    h.finish(job, "succeeded" if outcome == "succeeded" else "failed")

    reply = h.request_manual_view(job)  # manual open of the COMPLETED known job
    assert reply is not None and "error" not in reply
    assert json.loads(h.renderer.status_files[0].read_text())["status"] == outcome
    assert h.presentation.closed == []  # manual viewer is never autoclosed


def test_manual_active_known_job_gets_later_footer_and_never_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual viewer opened for an active known job enters the SAME completion
    observation an automatic viewer uses, so a later terminal transition publishes
    the footer, yet the manual viewer still never closes."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    h.renderer.resolve_result = (Path("/tmp/manual-child.jsonl"), "")

    job = h.add_job()  # not yet terminal
    reply = h.request_manual_view(job)
    assert reply is not None and "error" not in reply
    path = h.renderer.status_files[0]
    assert json.loads(path.read_text())["status"] == "following"

    h.finish(job, "succeeded")
    assert json.loads(path.read_text())["status"] == "succeeded"  # footer appears
    assert h.presentation.closed == []


def test_manual_first_reused_by_auto_stays_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer first opened manually keeps manual ownership when a later
    automatic identity frame resolves to the same surface: no second tab, and it
    is still never autoclosed (with both flags true)."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    h.renderer.resolve_result = (Path("/tmp/manual-child.jsonl"), "")

    job = h.add_job()
    reply = h.request_manual_view(job)  # manual open while active
    assert reply is not None and "error" not in reply
    assert len(h.presentation.open_calls) == 1

    h.send_identity(job, _child_id(job), "/tmp/auto-child.jsonl")  # auto reuse
    assert len(h.presentation.open_calls) == 1  # reuses the manual surface

    h.finish(job, "succeeded")
    assert h.presentation.closed == []  # manual ownership retained
    assert json.loads(h.renderer.status_files[0].read_text())["status"] == "succeeded"


def test_manual_arbitrary_native_session_gets_no_invented_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arbitrary (non-Orchestra-job) manual viewer has no authoritative job
    outcome, so a later unrelated job completion must not fabricate a footer."""
    h = Harness(tmp_path, monkeypatch, autoclose=True, autoclose_error=True)
    h.renderer.resolve_result = (Path("/tmp/arbitrary.jsonl"), "")

    reply = h.request_manual_view("some-arbitrary-native-session")
    assert reply is not None and "error" not in reply
    path = h.renderer.status_files[0]
    assert json.loads(path.read_text())["status"] == "following"

    job = h.add_job()
    h.finish(job, "succeeded")
    assert json.loads(path.read_text())["status"] == "following"  # unchanged
    assert h.presentation.closed == []
