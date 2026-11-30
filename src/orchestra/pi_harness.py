"""Pi harness plugin for Orchestra 2.

Runs agent jobs through Pi in RPC mode: launch once per job, send the
assembled prompt through the ``prompt`` command, observe events until
``agent_settled``, and read the subagent's final text. This enables live
budget wrap-up: at the soft timeout or when the assistant turn count
reaches the turn limit, the harness sends one ``steer`` message carrying
the configured budget intervention prompt. The subagent's native session
file is located and recorded as the outcome transcript.

Non-agent (external command) jobs are delegated to :class:`ShellHarness`.
Jobs whose configured skills cannot be resolved fail fast with a clear
note instead of silently running without them.

The command template comes from ``harnesses.yaml`` and must select RPC
mode (``--mode rpc``); a ``{prompt}`` placeholder is rejected because RPC
prompts are sent as data, not argv.
"""

from __future__ import annotations

import json
import os
import queue as queue_mod
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from orchestra.dispatch_guard import mark_child_dispatch_env
from orchestra.harness import Budgets, CommandJob, Handle, HarnessError, Outcome
from orchestra.shell import ShellHarness
from orchestra.terminate import launch_start_time, terminate_group

# Recorded outcome reasons carry this mark (see orchestra.guidance) so the
# return category becomes budget_exhausted.
BUDGET_SOFT_REASON = "budget wrap-up (soft timeout)"
BUDGET_TURN_REASON = "budget wrap-up (turn limit)"

_TRANSCRIPT_ATTEMPTS = 10
_TRANSCRIPT_RETRY_SECONDS = 0.2

# Correlated id for the single, after-launch ``get_state`` request that
# confirms the native Pi session identity (id + on-disk file). One bounded,
# opportunistic round-trip: it is issued only when a session-identity consumer
# is wired, sent AFTER the prompt so it never delays prompt submission, and its
# reply is captured inside the existing event-read loop (no separate blocking
# read, no polling, no retry). The reply is a native-identity fact, never a
# readiness signal and never part of the job's returned text.
_SESSION_IDENTITY_REQ_ID = "state-1"

# Public import specifiers the bundled viewer resolves at load (its real Pi
# component/rendering dependencies). ``available()`` verifies these resolve
# through ``node`` rather than trusting that ``node`` and the file alone imply
# the renderer can load. Bare specifiers are extracted from the viewer source;
# this set is only the documented intent of that extraction.
_VIEWER_PROBE_TIMEOUT_SECONDS = 15.0
_SAFE_IMPORT_SPEC = re.compile(r"^[A-Za-z0-9@._/-]+$")

# Pi prints this informational notice to stderr the first time a worker
# session id is used. It is expected startup behavior, never a job failure,
# so it is dropped from the captured stderr to keep it out of the response.
_BENIGN_PI_NOTICE = re.compile(
    r"^Warning: No project session found with id '[^']*'; "
    r"creating a new session with that id\.\s*$"
)


def _filter_stderr(chunks: list[str]) -> str:
    """Drop the benign Pi 'creating a new session' notice line from stderr.

    All other stderr (real warnings/errors) is retained unchanged.
    """
    kept = [
        line
        for line in "".join(chunks).splitlines()
        if not _BENIGN_PI_NOTICE.match(line.strip())
    ]
    return "\n".join(kept).strip()


@dataclass(frozen=True)
class AgentPlan:
    """Per-job execution plan resolved by the caller from configuration."""

    command: tuple[str, ...]
    model: str
    env: Mapping[str, str] = field(default_factory=dict)
    skill_paths: tuple[str, ...] = ()
    missing_skills: tuple[str, ...] = ()


@dataclass
class JobExecutionNote:
    """Post-execution detail the caller records with the job's response."""

    reason: str | None = None
    transcript: str | None = None


class _PiRpcHandle:
    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        self.wrapped_up = False
        # Set only when Orchestra (cancellation or hard timeout) asked this
        # child to end, so an unsolicited child exit is never conflated with a
        # requested termination when the Outcome is reported.
        self.terminated = False
        self.note = JobExecutionNote()
        self.on_launch: Callable[[int, float | None], None] | None = None
        # Set by the dispatcher only when an origin observer opted in; the
        # harness reports the confirmed native session identity once through
        # it. See the Handle contract in orchestra.harness.
        self.on_session_identity: Callable[[str, str | None], None] | None = None


class PiHarness:
    """Harness plugin for Pi agent jobs executed in RPC mode."""

    def __init__(self, plans: Mapping[str, AgentPlan], budget_prompt: str) -> None:
        self._plans = dict(plans)
        self._budget_prompt = budget_prompt
        self._shell = ShellHarness()
        self._notes: dict[str, JobExecutionNote] = {}

    def note_for(self, job_id: str) -> JobExecutionNote:
        return self._notes.setdefault(job_id, JobExecutionNote())

    def execute(
        self, job: CommandJob, budgets: Budgets, handle: Handle | None = None
    ) -> Outcome:
        plan = self._plans.get(job.job_id)
        if plan is None:
            return self._shell.execute(job, budgets, handle)
        assert isinstance(handle, _PiRpcHandle) or handle is None
        rpc_handle = handle if isinstance(handle, _PiRpcHandle) else _PiRpcHandle()
        note = self.note_for(job.job_id)
        rpc_handle.note = note
        if plan.missing_skills:
            note.reason = f"missing skills: {', '.join(plan.missing_skills)}"
            return Outcome(
                success=False,
                exit_status=1,
                output="",
                error=note.reason,
                started_at=time.time(),
                finished_at=time.time(),
                reason=note.reason,
            )
        if not job.argv or len(job.argv) != 1:
            raise HarnessError(
                f"agent job {job.job_id!r} expects a single prompt payload"
            )
        return self._execute_rpc(job.job_id, plan, job.argv[0], budgets, rpc_handle)

    def new_handle(self) -> Handle:
        return _PiRpcHandle()

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        if not isinstance(handle, _PiRpcHandle):
            raise HarnessError("terminate expects a PiHarness handle")
        was_terminated = handle.terminated
        handle.terminated = True
        # A dispatcher-recorded cause (a requested stop) is persisted as the
        # outcome's reason unless the job already carries its own recorded
        # cause (e.g. a budget wrap-up) or was already terminated earlier
        # (e.g. a hard timeout); the stop mark never relabels either.
        if reason is not None and handle.note.reason is None and not was_terminated:
            handle.note.reason = reason
        self._kill(handle)

    def _execute_rpc(
        self,
        job_id: str,
        plan: AgentPlan,
        prompt: str,
        budgets: Budgets,
        rpc_handle: _PiRpcHandle,
    ) -> Outcome:
        if "{prompt}" in plan.command:
            raise HarnessError(
                "pi harness requires an rpc command template without a "
                "'{prompt}' placeholder; prompts are sent as data"
            )
        argv = [token.replace("{model}", plan.model) for token in plan.command]
        session_id = worker_session_id(job_id)
        argv += ["--session-id", session_id]
        for skill_path in plan.skill_paths:
            text = Path(skill_path).read_text(encoding="utf-8")
            argv += ["--append-system-prompt", text]
        started_at = time.time()
        env = mark_child_dispatch_env(os.environ, plan.env)
        try:
            process: subprocess.Popen[str] = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                env=env,
            )
        except OSError as exc:
            raise HarnessError(f"failed to launch pi for job {job_id!r}: {exc}") from exc
        rpc_handle.process = process
        # Register launch identity durably before the first prompt so a
        # dispatcher that dies later can be reconciled against a live group.
        if rpc_handle.on_launch is not None:
            rpc_handle.on_launch(process.pid, launch_start_time(process.pid))

        lines: queue_mod.Queue[tuple[str, str] | None] = queue_mod.Queue()
        threading.Thread(target=_pump, args=(process.stdout, lines), daemon=True).start()
        stderr_chunks: list[str] = []
        threading.Thread(
            target=_drain, args=(process.stderr, stderr_chunks), daemon=True
        ).start()

        self._send(process, {"id": "prompt-1", "type": "prompt", "message": prompt})
        # Confirm the native session identity once, AFTER the prompt is sent so
        # prompt submission is never delayed by the query. Only issued when an
        # origin observer wired the callback (auto live-view on-demand). The
        # reply is correlated by id and captured in the read loop below, so the
        # job never blocks waiting for it; if it never arrives the job is
        # unaffected (a live-view concern, not a job failure).
        if rpc_handle.on_session_identity is not None:
            self._send(process, {"id": _SESSION_IDENTITY_REQ_ID, "type": "get_state"})
        session_identity_reported = False

        turns = 0
        settled = False
        aborted = False
        accepted = False
        child_exited = False
        prompt_error: str | None = None
        last_text: str | None = None
        soft_deadline = (
            time.monotonic() + budgets.soft_timeout
            if budgets.soft_timeout is not None
            else None
        )
        try:
            while True:
                if rpc_handle.terminated:
                    break
                timeout = 0.2
                if soft_deadline is not None:
                    remaining = soft_deadline - time.monotonic()
                    timeout = max(min(timeout, remaining), 0.0)
                try:
                    item = lines.get(timeout=timeout)
                except queue_mod.Empty:
                    if soft_deadline is not None and time.monotonic() >= soft_deadline:
                        self._send_wrap_up(rpc_handle, BUDGET_SOFT_REASON)
                        soft_deadline = None
                    continue
                if item is None:
                    child_exited = True
                    break  # stdout closed: pi exited or crashed
                kind, _payload = item
                event = _parse(kind)
                if event is None:
                    continue
                if event.get("type") == "response":
                    if event.get("id") == "prompt-1":
                        accepted = bool(event.get("success"))
                        if not accepted:
                            prompt_error = str(event.get("error", "prompt rejected"))
                    elif event.get("id") == _SESSION_IDENTITY_REQ_ID:
                        # Correlated native-identity reply; report it once. A
                        # missing/malformed reply or a false ``success`` is
                        # simply no identity (later: a live-view warning), never
                        # a job failure. Never touches the returned text.
                        if not session_identity_reported and event.get("success"):
                            data = event.get("data")
                            if isinstance(data, dict):
                                native_id = data.get("sessionId")
                                native_file = data.get("sessionFile")
                                if isinstance(native_id, str):
                                    session_identity_reported = True
                                    with suppress(Exception):
                                        assert rpc_handle.on_session_identity is not None
                                        rpc_handle.on_session_identity(
                                            native_id,
                                            native_file if isinstance(native_file, str) else None,
                                        )
                    elif event.get("command") == "get_last_assistant_text":
                        data = event.get("data")
                        if isinstance(data, dict):
                            last_text = data.get("text")
                elif event.get("type") == "message":
                    message = event.get("message")
                    if (
                        isinstance(message, dict)
                        and message.get("role") == "assistant"
                    ):
                        turns += 1
                        if (
                            budgets.turn_limit is not None
                            and turns >= budgets.turn_limit
                        ):
                            self._send_wrap_up(rpc_handle, BUDGET_TURN_REASON)
                elif event.get("type") == "agent_settled":
                    settled = True
                    aborted = bool(event.get("aborted"))
                    break
        finally:
            self._send(process, {"id": "text-1", "type": "get_last_assistant_text"})
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and last_text is None:
                try:
                    item = lines.get(timeout=0.2)
                except queue_mod.Empty:
                    continue
                if item is None:
                    break
                event = _parse(item[0])
                if (
                    event is not None
                    and event.get("type") == "response"
                    and event.get("command") == "get_last_assistant_text"
                ):
                    data = event.get("data")
                    if isinstance(data, dict):
                        last_text = data.get("text")
            # Clean up the child. ``terminated`` already reflects whether
            # Orchestra requested termination; a self-exit is left False so the
            # unexpected-exit cause below is reported instead.
            self._kill(rpc_handle)

        finished_at = time.time()
        output = last_text if isinstance(last_text, str) else ""
        error = _filter_stderr(stderr_chunks)
        note = rpc_handle.note
        exit_status: int | None = None
        if prompt_error is not None:
            note.reason = f"prompt rejected: {prompt_error}"
        elif child_exited and not rpc_handle.terminated and note.reason is None:
            # The child left on its own before ever settling and Orchestra
            # never asked for it: an unexpected exit, not a cancellation. Keep
            # the observed code, with no invented cause for an unknown status.
            exit_status = process.returncode
            note.reason = _unexpected_exit_reason(exit_status)
        # Wrap-up reasons are recorded by _send_wrap_up at steer time; do not
        # recompute them here (the turn count is not a reliable discriminator).
        transcript = _find_transcript(session_id)
        if transcript is not None:
            note.transcript = str(transcript)
        success = settled and accepted and not aborted and not rpc_handle.wrapped_up
        return Outcome(
            success=success,
            exit_status=exit_status,
            output=output,
            error=error,
            started_at=started_at,
            finished_at=finished_at,
            terminated=rpc_handle.terminated and not settled,
            transcript=str(transcript) if transcript is not None else None,
            reason=note.reason,
        )

    def _send_wrap_up(self, handle: _PiRpcHandle, reason: str) -> None:
        if handle.wrapped_up or handle.process is None:
            return
        handle.wrapped_up = True
        self._send(handle.process, {"type": "steer", "message": self._budget_prompt})
        if handle.note.reason is None:
            handle.note.reason = reason

    def _send(self, process: subprocess.Popen[str], record: dict[str, object]) -> None:
        if process.stdin is None or process.stdin.closed:
            return
        try:
            process.stdin.write(json.dumps(record) + "\n")
            process.stdin.flush()
        except (OSError, ValueError):
            pass  # process gone; outcome reflects the failure

    def _kill(self, handle: _PiRpcHandle) -> None:
        process = handle.process
        if process is None:
            return
        stdin = process.stdin
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
        # Shared bounded SIGTERM-then-SIGKILL termination of the group (this
        # harness's own child, so identity is inherent).
        terminate_group(process.pid)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _unexpected_exit_reason(code: int | None) -> str:
    """Describe a child that left before settling, without inventing a cause.

    A negative status is the platform convention for a signal-kill; an
    unknown status is reported honestly as unknown rather than guessed.
    """
    if code is None:
        return "pi exited without completing (exit status unknown)"
    if code < 0:
        return f"pi was killed by signal {-code} without completing"
    return f"pi exited with code {code} without completing"


def worker_session_id(job_id: str) -> str:
    """The native Pi session id a job's worker model runs under (shared helper).

    The harness launch (``--session-id``), the dispatcher ack metadata, and the
    core status frame all derive this from ONE function, so the
    ``orchestra-worker-`` prefix is never duplicated as a literal elsewhere.
    """
    return "orchestra-worker-" + job_id.replace(":", "-")


def _session_root() -> Path | None:
    """The native Pi session directory, or None when it does not exist.

    Resolved from the same environment variables the harness launch uses, so
    transcript discovery and live-view source resolution share one definition.
    """
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR", str(Path.home() / ".pi" / "agent"))
    session_root = Path(
        os.environ.get(
            "PI_CODING_AGENT_SESSION_DIR", str(Path(agent_dir) / "sessions")
        )
    )
    return session_root if session_root.is_dir() else None


def _session_source_matches(session_id: str) -> list[Path]:
    """One bounded, single-pass listing of saved sources for ``session_id``.

    Matches the ``*_<session_id>.jsonl`` Pi session-file naming (shared by
    worker and arbitrary sessions). Performs a single glob with no sleep, so it
    is safe for the fail-fast live-view resolver; the transcript finder loops
    over this helper for its own retry budget.
    """
    root = _session_root()
    if root is None:
        return []
    return list(root.rglob(f"*_{session_id}.jsonl"))


def _find_transcript(worker_session_id: str) -> Path | None:
    # An absent session root can never gain a match by waiting: return at once
    # instead of spending the whole retry budget polling a non-existent dir
    # (transcript discovery is best-effort, e.g. when live sessions are disabled).
    if _session_root() is None:
        return None
    for _ in range(_TRANSCRIPT_ATTEMPTS):
        matches = _session_source_matches(worker_session_id)
        if matches:
            return max(matches, key=lambda path: path.stat().st_mtime)
        time.sleep(_TRANSCRIPT_RETRY_SECONDS)
    return None


def _default_viewer_path() -> Path:
    """Absolute path to the bundled Pi LiveView viewer script.

    Derived from this module's location (``src/orchestra/pi_harness.py`` ->
    repo root) so the viewer ships with the checkout without any config.
    """
    return Path(__file__).resolve().parents[2] / "extensions" / "pi" / "liveview" / "viewer.mjs"


def _renderer_public_imports(viewer_path: Path) -> list[str]:
    """Bare public import specifiers the viewer resolves at load.

    Extracts the ``from "<spec>"`` package names the renderer imports to render
    (its real Pi component dependencies), dropping relative (``.``/``/``) and
    Node-builtin (``node:``) specifiers. Used so ``available()`` proves the
    renderer's actual public imports resolve, not merely that ``node`` and the
    file are present. Returns a de-duplicated, order-stable list.
    """
    try:
        source = viewer_path.read_text(encoding="utf-8")
    except OSError:
        return []
    specs: list[str] = []
    for match in re.finditer(r"""from\s+["']([^"']+)["']""", source):
        spec = match.group(1)
        if spec.startswith((".", "/", "node:")):
            continue
        if spec not in specs:
            specs.append(spec)
    return specs


class PiLiveViewRenderer:
    """Pi implementation of the live-view ``RendererAdapter`` contract.

    ``available`` verifies the actual renderer prerequisites: a ``node`` runtime,
    the bundled viewer script, and that the viewer's real public Pi imports
    resolve through ``node`` (a one-shot, bounded, output-free module-resolution
    probe run from the viewer's own directory). ``resolve_source`` reports an
    existing readable saved session immediately and never waits, retries, or
    polls for a source to be created. ``viewer_command`` returns the foreground
    read-only viewer argv as data (never a shell string), so it is passed to the
    presentation adapter safely.
    """

    def __init__(self, *, viewer_path: Path | None = None, node: str = "node") -> None:
        self._viewer = viewer_path or _default_viewer_path()
        self._node = node

    def available(self) -> tuple[bool, str]:
        if shutil.which(self._node) is None:
            return (False, "node runtime is not available for the live-view renderer")
        if not self._viewer.is_file():
            return (False, f"live-view viewer script not found: {self._viewer}")
        return self._public_imports_resolve()

    def _public_imports_resolve(self) -> tuple[bool, str]:
        """Probe that the viewer's public Pi imports resolve via ``node``.

        One bounded, non-blocking, output-discarding resolution check issued
        from the viewer's directory (so Node's module resolution matches how the
        viewer itself loads). A probe failure (missing dependency, timeout, or
        unspawnable runtime) reports unavailable with a reason; the captured
        child output is never surfaced, so it cannot leak into a job response.
        """
        specs = _renderer_public_imports(self._viewer)
        safe = [spec for spec in specs if _SAFE_IMPORT_SPEC.match(spec)]
        if len(safe) != len(specs):
            return (False, "live-view viewer imports cannot be safely resolved")
        if not safe:
            # The viewer imports no bare public packages to resolve; the earlier
            # runtime-and-file checks are the whole precondition.
            return (True, "")
        probe = ";".join(f"import.meta.resolve({spec!r})" for spec in safe)
        try:
            completed = subprocess.run(
                [self._node, "--input-type=module", "-e", probe],
                cwd=self._viewer.parent,
                capture_output=True,
                text=True,
                timeout=_VIEWER_PROBE_TIMEOUT_SECONDS,
                check=False,  # the return code is the verdict; never raise
            )
        except (OSError, subprocess.TimeoutExpired):
            return (False, "live-view renderer dependency probe could not complete")
        if completed.returncode != 0:
            return (
                False,
                "live-view renderer dependencies are not installed for the viewer",
            )
        return (True, "")

    def resolve_source(self, session_id: str) -> tuple[Path | None, str]:
        matches = _session_source_matches(session_id)
        if not matches:
            return (None, f"no saved session source found for {session_id!r}")
        source = max(matches, key=lambda path: path.stat().st_mtime)
        if not source.is_file():
            return (None, f"session source is not a readable file: {source}")
        return (source, "")

    def viewer_command(
        self, source: Path, *, wait: bool = False, status_file: Path | None = None
    ) -> tuple[str, ...]:
        # ``wait`` comes from the coordinator's generic confirmed-not-yet-created
        # intent (the automatic path). The Pi viewer expresses it as ``--wait``:
        # it announces "Waiting for session output" and follows the path until
        # the subagent creates the log. The arbitrary on-demand path never sets
        # it, so a missing source still fails fast (no waiting tab).
        argv: tuple[str, ...] = (self._node, str(self._viewer), str(source))
        if wait:
            argv += ("--wait",)
        if status_file is not None:
            argv += (f"--status-file={status_file}",)
        return argv


def _pump(stream: IO[str] | None, lines: queue_mod.Queue[tuple[str, str] | None]) -> None:
    try:
        if stream is not None:
            for line in stream:
                lines.put((line, ""))
    finally:
        lines.put(None)


def _drain(stream: IO[str] | None, chunks: list[str]) -> None:
    try:
        if stream is not None:
            chunks.extend(stream)
    except (OSError, ValueError):
        pass


def _parse(line: str) -> dict[str, object] | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None
