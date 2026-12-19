"""Connected per-frame isolation in the worker-observer wake loop.

This drives the REAL :class:`SessionRuntime` evaluator and the REAL
:class:`LiveView` coordinator (over controlled renderer/presentation adapters)
through the REAL ``_observe_worker`` loop reading a REAL ``os.pipe()``. No
direct ``on_terminal`` call and no hand-written sidecar substitute: terminal
status is published only by the connected evaluator/settlement the observer
wakes.

Proven defect (live-view source trace + executed causal audit): the entire
``for trigger in channel`` loop originally sat inside a single
``with suppress(Exception)``. A frame whose content handling raised — an
automatic ``open_for`` whose native ``presentation.open`` faults, or a sidecar
write error — propagated into that suppress and ABORTED the loop, so every
later identity/lifecycle frame for that worker was silently dropped. The
symptoms observed live: a later subagent's viewer never opened, an auto viewer's
terminal status never reached its sidecar (no footer), and the evaluator lost
the wakes that drive the consolidated return.

Covered here:
* a frame whose content handling raises is isolated PER FRAME — an actionable
  warning is emitted and the loop keeps consuming every later frame;
* a viewer whose native open FAILED is never tracked as a completion viewer
  (no fabricated handle), while a later valid identity frame DOES open and is
  tracked;
* the run's authoritative terminal transition, delivered on the surviving wake,
  persists the terminal status sidecar (the footer source) for the tracked
  viewer and lets the consolidated return proceed — the failed launch never
  changes any job outcome.

Exact user configuration under test: enabled=true, follow_focus=false,
autoclose=false, autoclose_error=true.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from orchestra import session as session_mod
from orchestra.artifacts import Response, append
from orchestra.config import load_orchestra_config
from orchestra.liveview import (
    CallerContext,
    LiveView,
    LiveViewSettings,
    ViewerHandle,
)
from orchestra.queue import JobQueue

REPO_ROOT = Path(__file__).resolve().parents[1]
PARENT = "pi:LV-OBS"
RUN = "deadbeefcafe1234deadbeefcafe1234"


# --- controlled adapters (no real cmux, no real node) -----------------------


class _FakeRenderer:
    """Renderer double: always available; the automatic path uses a confirmed source.

    ``resolve_source`` is the arbitrary on-demand path (never exercised by the
    automatic identity flow), so it reports nothing readable to preserve the
    fail-fast contract. The automatic open path supplies ``confirmed_source``
    directly, so a viewer can always be opened here; the status file handed to
    ``viewer_command`` is remembered so a test can read what the coordinator
    actually persisted (the viewer's footer source).
    """

    def __init__(self) -> None:
        self.status_files: dict[str, Path] = {}

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        return (None, f"no saved source for {session_id!r}")

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        argv = ("node", "viewer.mjs", str(source))
        if status_file is not None:
            self.status_files[str(source)] = status_file
        return (argv + ("--wait",)) if wait else argv


class _ObserverPresentation:
    """Presentation double that fails the first open and succeeds later opens.

    The first ``open`` (the builder's automatic viewer) raises to simulate a
    native cmux/adapter fault during launch. Every later ``open`` succeeds, so a
    later subagent viewer still opens. ``follow_focus`` is recorded so a test can
    confirm the configured focus policy is honored.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...], bool]] = []
        self.closed: list[ViewerHandle] = []

    def probe(self, caller: CallerContext) -> tuple[bool, str]:
        return (True, "pane-uuid")

    def open(
        self,
        pane: str,
        command: tuple[str, ...],
        follow_focus: bool,
        title: str = "",
    ) -> tuple[ViewerHandle | None, str]:
        self.calls.append((pane, command, follow_focus))
        if len(self.calls) == 1:
            raise RuntimeError("simulated cmux open fault")
        return (ViewerHandle(session_id="", surface_id="surface-ok-uuid", pane=pane), "")

    def close(self, handle: ViewerHandle) -> tuple[bool, str]:
        self.closed.append(handle)
        return (True, "")


class _FakeProc:
    """A finished worker process: ``wait`` reaps immediately with success."""

    def wait(self) -> int:
        return 0


# --- fixtures ---------------------------------------------------------------


def _config_dir(tmp_path: Path) -> Path:
    d = tmp_path / "config"
    d.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", d / "prompts.yaml")
    # EXACT user configuration: auto-open on, focus stays put, never autoclose a
    # success, close on error.
    (d / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"log_dir: {tmp_path / 'logs'}\n"
        "default_timeout: 300\nsoft_timeout: 240\nturn_limit: 60\n"
        "concurrency:\n  global: 4\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n"
        "liveview_enabled: true\nliveview_follow_focus: false\n"
        "liveview_autoclose: false\nliveview_autoclose_error: true\n",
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
        "  verifier:\n    enabled: manual\n    harness_config: pi\n"
        '    model: "m1"\n    env: {}\n    skills: []\n'
        "    dispatch_hint: Verify.\n    auto_verify: false\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir()
    (tmp_path / "logs").mkdir()
    return d


class _Harness:
    """Real runtime + real coordinator + real SQLite queue over a fake adapter pair."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ORCHESTRA_CONFIG", str(_config_dir(tmp_path)))
        self.config = load_orchestra_config()
        self.state_dir = Path(self.config.runtime.state_dir)
        self.queue = JobQueue(self.state_dir / "queue.db")
        self.sent: list[dict[str, Any]] = []
        self.renderer = _FakeRenderer()
        self.presentation = _ObserverPresentation()
        settings = LiveViewSettings(
            enabled=True, follow_focus=False, autoclose=False, autoclose_error=True
        )
        # One renderer per runtime the fixture config can select; its builder
        # and verifier roles both run the pi runtime.
        self.view = LiveView(
            settings, {"pi": self.renderer}, self.presentation, CallerContext("3", "34")
        )
        self.runtime = session_mod.SessionRuntime(
            queue=self.queue,
            parent_session=PARENT,
            state_dir=str(self.state_dir),
            prompts=self.config.prompts,
            send=self.sent.append,
            mode="on",
            config=self.config,
            liveview_factory=lambda _cfg: self.view,
        )

    # -- authoritative queue helpers (never call on_terminal directly) ---------

    def add_job(self, role: str) -> str:
        return self.queue.add_job(
            run_id=RUN, parent_session=PARENT, role=role, model="m1"
        ).job_id

    def claim(self, job_id: str) -> None:
        claimed = self.queue.claim_next(
            global_limit=10, per_session_limit=10, run_id=RUN
        )
        assert claimed is not None and claimed.job_id == job_id

    def finish_run(self) -> None:
        """Move every non-terminal job of the run to succeeded + artifact.

        The artifact lets the REAL Results module assemble the consolidated
        return, so the evaluator is exercised end to end against durable state.
        """
        for job in self.queue.owned_run_jobs(PARENT, RUN):
            if not job.is_terminal:
                append(
                    self.state_dir,
                    RUN,
                    Response(
                        job_id=job.job_id,
                        timestamp=datetime.now(UTC).isoformat(),
                        response=f"answer for {job.job_id}",
                    ),
                )
                self.queue.complete_job(job.job_id, "succeeded")

    # -- frame construction (the exact worker→connection channel shapes) -------

    @staticmethod
    def identity(job_id: str, native_id: str, native_file: str) -> str:
        return json.dumps(
            {
                "type": "session_identity",
                "run_id": RUN,
                "job_id": job_id,
                "native_session_id": native_id,
                "native_session_file": native_file,
            }
        )

    @staticmethod
    def lifecycle(job_id: str, status: str) -> str:
        return json.dumps({"run_id": RUN, "job_id": job_id, "status": status})

    def run_observer(self, frames: list[str]) -> None:
        """Drive the real ``_observe_worker`` over a real ``os.pipe`` to EOF.

        The batch is written then the write end closed, so the loop consumes the
        frames in order and then observes EOF: the SAME single evaluator every
        other event uses runs inline for each wake, then the worker exit is
        reaped and one more wake fires.
        """
        read_fd, write_fd = os.pipe()
        payload = ("\n".join(frames) + "\n").encode("utf-8")
        os.write(write_fd, payload)
        os.close(write_fd)
        self.runtime._observe_worker(_FakeProc(), read_fd)  # type: ignore[arg-type]

    # -- readback helpers -----------------------------------------------------

    def sidecar_status(self, source: str) -> str | None:
        path = self.renderer.status_files.get(source)
        if path is None or not path.exists():
            return None
        data: Any = json.loads(path.read_text(encoding="utf-8"))
        status = data.get("status")
        return status if isinstance(status, str) else None

    def native_enrolled(self) -> dict[str, str]:
        return dict(self.runtime._liveview_native)

    def reports(self) -> list[dict[str, Any]]:
        return [
            m
            for m in self.sent
            if m.get("kind") == "native_request" and m.get("operation") == "deliver_report"
        ]


# --- the proven defect, reproduced then isolated ----------------------------


def test_raising_open_is_isolated_and_later_frames_still_proceed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    h = _Harness(tmp_path, monkeypatch)
    builder = h.add_job("builder")
    verifier = h.add_job("verifier")
    h.claim(builder)
    h.claim(verifier)

    builder_source = f"/tmp/orchestra-worker-{builder}.jsonl"
    verifier_source = f"/tmp/orchestra-worker-{verifier}.jsonl"

    # The builder's automatic open faults; the verifier identity and the two
    # terminal lifecycle frames arrive AFTER it on the same ordered channel.
    frames = [
        h.identity(builder, f"native-{builder}", builder_source),
        h.identity(verifier, f"native-{verifier}", verifier_source),
        h.lifecycle(builder, "succeeded"),
        h.lifecycle(verifier, "succeeded"),
    ]
    h.run_observer(frames)

    # (a) The raising frame produced an ACTIONABLE warning naming the dropped
    #     frame and its real cause — not a silent death of the channel.
    err = capsys.readouterr().err
    assert "live view warning" in err and "notification frame" in err
    assert "simulated cmux open fault" in err

    # (b) A failed launch is NEVER tracked as a completion viewer: no fabricated
    #     handle and nothing enrolled for the builder. (It may leave an unused
    #     'following' sidecar, which alone is not proof of a lost footer, so we
    #     assert only that it never became a tracked viewer.)
    assert f"native-{builder}" not in h.view.tracked_sessions()
    assert builder not in h.native_enrolled()

    # (c) The loop SURVIVED the bad frame: the later verifier identity opened a
    #     real viewer, tracked it, and the loop still consumed its lifecycle
    #     frames. follow_focus=false is honored on the successful open.
    assert f"native-{verifier}" in h.view.tracked_sessions()
    assert verifier in h.native_enrolled()
    assert h.presentation.calls[0][2] is False  # failed-open frame recorded follow=False
    assert h.presentation.calls[1][2] is False  # verifier open recorded follow=False

    # (d) Advancing the run to terminal on the surviving wake persists the
    #     verifier's terminal status to its sidecar (the footer source) and lets
    #     the consolidated return proceed — no job outcome changed by the fault.
    h.finish_run()
    h.runtime.request_evaluation()

    assert h.sidecar_status(verifier_source) == "succeeded"
    assert h.queue.get_job(builder).status == "succeeded"
    assert h.queue.get_job(verifier).status == "succeeded"

    reports = h.reports()
    assert len(reports) == 1, "exactly one consolidated delivery for the ready run"
    report = reports[0]["arguments"]["report"]
    assert report["run_ids"] == [RUN]
    text = reports[0]["arguments"]["text"]
    assert isinstance(text, str) and text.strip()


def test_broken_channel_does_not_spin_after_raising_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raise must be isolated per-frame, and a closed channel must end cleanly.

    The same loop that isolates a bad frame must NOT swallow a channel I/O error
    into a busy loop: once the channel reaches EOF the observer reaps the worker
    and wakes the evaluator exactly once more. With autoclose off, the verified
    viewer is retained while its terminal footer is still published.
    """
    h = _Harness(tmp_path, monkeypatch)
    builder = h.add_job("builder")
    verifier = h.add_job("verifier")
    h.claim(builder)
    h.claim(verifier)
    verifier_source = f"/tmp/w-{verifier}.jsonl"

    frames = [
        h.identity(builder, f"native-{builder}", f"/tmp/w-{builder}.jsonl"),
        h.identity(verifier, f"native-{verifier}", verifier_source),
    ]
    h.run_observer(frames)  # frames then EOF — must return, not hang

    # The later viewer is tracked; no builder handle was fabricated. The run is
    # advanced and the terminal publish + KEEP (autoclose off) runs to completion.
    assert f"native-{verifier}" in h.view.tracked_sessions()
    assert builder not in h.native_enrolled()
    h.finish_run()
    h.runtime.request_evaluation()
    assert h.sidecar_status(verifier_source) == "succeeded"
    # autoclose master switch off → the completed verifier viewer is retained.
    assert h.presentation.closed == []
