"""Hermes harness plugin for Orchestra 2.

One Orchestra-owned child process per job, running Hermes's Python agent API.
The command ``harnesses.yaml`` carries is Hermes's own name — one token, no
path: the interpreter it stands for is resolved at launch from Hermes's own
install record (``~/.hermes/installs/<install>/facts.json`` names the installed
runtime environment), and this harness appends the absolute path of its sibling
``agent_worker.py``, so the launch is
``[<installed hermes interpreter>, <agent_worker.py>]``. An explicit interpreter
path may be configured instead, which is used as given. That interpreter IS the
installed runtime, so nothing here prepares, syncs or repairs an installation:
the turn runs on ``run_agent.AIAgent`` inside a child this harness owns, on the
runtime as it stands installed, and no gateway takes part in the job. The
worker's wire contract is documented in ``agent_worker.py``.

The whole job is payload data, never argv: the planned model, the full resolved
skill text (the worker's native system prompt) and the assignment travel as ONE
JSON line on the child's stdin, and that same pipe stays open as the live
control channel. A command carrying a ``{prompt}`` placeholder is therefore
rejected before launch, and a command that is not one interpreter token is
refused by name rather than launched: the only thing this harness appends is its
own worker path, and the only program that runs that path as its script is a
Python interpreter, so a runner ahead of the token or interpreter options beside
it would silently change what the child runs. Such a command is a routing fault,
not runnable work: it fails loudly, and there is no second transport to fall
back to. A child the platform cannot start, and a worker that cannot import
Hermes, both keep their own real cause.

The Hermes profile a job runs under is selected before launch and is never
invented here. ``HERMES_HOME`` is Hermes's own profile selection, and it reaches
this process either from the installed Hermes host — which names the profile
its native session belongs to when it launches core — or from an explicit
``HERMES_HOME`` in the role's own ``env``. With neither, this harness fails
before launching anything rather than letting a job inherit whatever profile the
dispatching process happens to run as: one Hermes process can serve several
profiles, so its ambient home says nothing about which profile asked for the
job, and running a turn under the wrong one sends it to the wrong provider.

Cancellation and cooperative budgets: a requested stop sends the worker's live
``{"event": "interrupt"}`` control frame, whose terminal frame carries the
native partial turn, and the bounded hard-stop cleanup then ends the process
group. The soft timeout and a configured turn limit share ONE cooperative
wrap-up guard: either trigger sends one ``{"event": "steer", "text": ...}``
carrying the configured budget guidance, and the worker's
``{"event": "steer", "queued": true}`` ack is what records a budget cause —
native ``AIAgent.steer()`` acknowledges QUEUEING, never delivery — so a refused
send and a turn that finishes on its own are both reported as the plain
completion they are. The turn limit is a cooperative threshold watched on the
worker's native usage ticks, never a native iteration cap.

Native session identity is reported exactly once, when the worker's own agent
confirms it: the harness asks for the job-derived id and reports what the child
says it actually runs under — never a harness-side guess. Hermes persists
session history in its shared session database and confirms no session-specific
readable transcript file, so the reported file is None, no file is invented, and
the Outcome transcript stays None. Bundle registration is a later slice.
"""

from __future__ import annotations

import json
import os
import queue as queue_mod
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import IO

from orchestra.dispatch_guard import mark_child_dispatch_env
from orchestra.harness import AgentPlan, Budgets, CommandJob, Handle, HarnessError, Outcome
from orchestra.terminate import launch_start_time, terminate_group

# The rule an explicitly configured interpreter's basename must satisfy: a
# Python executable's own name, with or without a version (``python``,
# ``python3``, ``python3.13``). Positive on purpose — it names what the launch
# requires instead of a list of programs to ban, so a runner placed where the
# interpreter belongs is refused rather than handed the worker path.
_PYTHON_NAME = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?\Z")
# The command token that asks for Hermes's own installed runtime: the portable
# configuration, resolved from Hermes's install record at launch, so no
# machine-specific path is configured and no runner stands ahead of the worker.
HERMES_COMMAND_TOKEN = "hermes"
# Hermes's own record of the runtime it installed, which is what the Hermes token
# resolves to. Hermes owns this layout; this harness only reads it.
RUNTIME_RECORD_GLOB = "*/facts.json"
# The runtime environment's location inside a record, and the interpreter inside
# that environment.
RECORD_ENVIRONMENT_KEYS = ("packages", "venv", "environment")
INTERPRETER_RELATIVE_PATH = ("bin", "python3")
# The Orchestra-owned worker this harness launches on that interpreter. Resolved
# beside this file so the launch never depends on the caller's cwd.
_WORKER_ENTRYPOINT = Path(__file__).resolve().parent / "agent_worker.py"

# Hermes's own profile selection. The value is never derived, defaulted or
# validated against a profile name here: the installed host resolves the
# profile its session belongs to, and Hermes resolves everything else from
# this home (provider, model default, session store).
HERMES_HOME_ENV = "HERMES_HOME"

# Recorded outcome reasons carry this mark (see orchestra.guidance) so the
# return category becomes budget_exhausted.
BUDGET_SOFT_REASON = "budget wrap-up (soft timeout)"
BUDGET_TURN_REASON = "budget wrap-up (turn limit)"

# Bounded grace for the worker to deliver its terminal frame after a requested
# stop, before the hard-stop cleanup ends the group.
_INTERRUPT_GRACE_SECONDS = 5.0
_REAP_SECONDS = 5


class _HermesWorkerHandle:
    """Execution state for one Hermes worker job."""

    def __init__(self) -> None:
        self.process: subprocess.Popen[str] | None = None
        # Set only when Orchestra asked this child to end (hard timeout or a
        # requested stop), so an unsolicited child exit is never conflated
        # with a requested termination when the Outcome is reported.
        self.terminated = False
        self.reason: str | None = None
        # The native id the worker confirmed its own agent runs under (the
        # harness only ever asks for the job-derived one). Whether a turn is
        # currently owned (handed over and not yet terminal): terminate()
        # interrupts the turn natively only while one is owned.
        self.session_id: str | None = None
        self.turn_owned = False
        # Set when a cooperative budget wrap-up was confirmed applied: the
        # steer ack reported "queued". A refused ack never sets it.
        self.wrapped_up = False
        self.on_launch: Callable[[int, float | None], None] | None = None
        # Set by the dispatcher only when an origin observer opted in; the
        # harness reports the confirmed native session identity once
        # through it. See the Handle contract in orchestra.harness.
        self.on_session_identity: Callable[[str, str | None], None] | None = None


class HermesHarness:
    """Harness plugin for Hermes agent jobs."""

    def __init__(self, plans: Mapping[str, AgentPlan], budget_prompt: str) -> None:
        self._plans = dict(plans)
        self._budget_prompt = budget_prompt

    def execute(
        self, job: CommandJob, budgets: Budgets, handle: Handle | None = None
    ) -> Outcome:
        plan = self._plans.get(job.job_id)
        if plan is None:
            raise HarnessError(f"no agent plan for Hermes job {job.job_id!r}")
        assert isinstance(handle, _HermesWorkerHandle) or handle is None
        worker_handle = handle if isinstance(handle, _HermesWorkerHandle) else _HermesWorkerHandle()
        if plan.missing_skills:
            reason = f"missing skills: {', '.join(plan.missing_skills)}"
            return Outcome(
                success=False,
                exit_status=1,
                output="",
                error=reason,
                started_at=time.time(),
                finished_at=time.time(),
                reason=reason,
            )
        if not job.argv or len(job.argv) != 1:
            raise HarnessError(
                f"agent job {job.job_id!r} expects a single prompt payload"
            )
        if "{prompt}" in plan.command:
            raise HarnessError(
                "hermes harness requires a command template without a "
                "'{prompt}' placeholder; the assignment is sent as data"
            )
        # The command's own shape is the whole transport contract: a command
        # this harness cannot run is refused before anything is launched.
        argv = _worker_argv(tuple(token.replace("{model}", plan.model) for token in plan.command))
        env = mark_child_dispatch_env(os.environ, plan.env)
        _require_hermes_home(job.job_id, env)
        return self._execute_worker(
            job.job_id, plan, job.argv[0], budgets, worker_handle, argv, env
        )

    def new_handle(self) -> Handle:
        return _HermesWorkerHandle()

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        if not isinstance(handle, _HermesWorkerHandle):
            raise HarnessError("terminate expects a HermesHarness handle")
        was_terminated = handle.terminated
        handle.terminated = True
        # A dispatcher-recorded cause (a requested stop) is persisted as the
        # outcome's reason unless the job already carries its own recorded
        # cause or was already terminated earlier; the stop mark never
        # relabels either.
        if reason is not None and handle.reason is None and not was_terminated:
            handle.reason = reason
        if handle.turn_owned and handle.process is not None:
            # Cooperative cancellation: the worker's interrupt frame asks the
            # native loop to stop (its terminal frame then carries the native
            # partial). The execute loop gives the child a bounded chance to
            # deliver that frame, then the bounded hard-stop cleanup in its
            # finally block ends the process group; every execute wait is
            # bounded, so a requested stop always ends the job.
            self._send(handle.process, {"event": "interrupt"})

    def _execute_worker(
        self, job_id: str, plan: AgentPlan, prompt: str, budgets: Budgets,
        handle: _HermesWorkerHandle, argv: list[str], env: dict[str, str],
    ) -> Outcome:
        """Run one job as an owned worker subprocess.

        The whole job is ONE JSON line on the child's stdin, and that same pipe
        stays open as the live control channel — nothing about the job is ever a
        command-line argument. The frames the worker emits (contract documented
        in ``agent_worker.py``) drive this loop: the native identity is whatever
        the child confirms, exactly once; one steer covers either budget trigger
        and only a ``queued`` ack records its cause; a requested stop keeps the
        native partial.
        """
        started_at = time.time()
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
            raise HarnessError(
                f"failed to launch the hermes worker for job {job_id!r}: {exc}"
            ) from exc
        handle.process = process
        # The process group id is read once, while the child is alive: after a
        # reap the pid is gone (and a recycled pid would answer with some other
        # process's group). ``start_new_session=True`` makes the child its own
        # group leader, so this is the group the cleanup ends.
        child_pgid = os.getpgid(process.pid)
        # Register launch identity durably before any job data is handed over,
        # so a dispatcher that dies later reconciles against a live group.
        if handle.on_launch is not None:
            handle.on_launch(child_pgid, launch_start_time(process.pid))
        lines, stderr_chunks = _start_readers(process)

        output = ""
        settled = False
        reason: str | None = None
        exit_status: int | None = None
        try:
            # The job as data: planned model, full resolved skill text (the
            # worker's native system prompt) and the assignment.
            self._send(process, _worker_payload(job_id, plan, prompt))
            # The worker confirms the native session id its own agent runs
            # under before it starts a turn; that confirmation — never a
            # harness-side guess, and never a file Hermes does not confirm — is
            # what the identity callback reports, exactly once.
            frame = self._await(lines, handle, _is_event("identity", "result"))
            if frame is None:
                exit_status, reason = self._child_gone(process, handle)
            elif _event_name(frame) == "result":
                # The worker reached its terminal frame without ever confirming
                # an identity — a turn that could not start at all. That frame
                # IS the outcome, so its reported cause travels and no identity
                # is claimed for a turn that never ran.
                settled, output, reason = _terminal_frame(frame, handle.terminated)
            else:
                native_id = frame.get("session_id")
                if isinstance(native_id, str) and native_id:
                    handle.session_id = native_id
                    if handle.on_session_identity is not None:
                        with suppress(Exception):
                            handle.on_session_identity(native_id, None)
                handle.turn_owned = True
                # One cooperative wrap-up guard covers both triggers — the soft
                # deadline passing, or the worker's usage tick reaching the
                # configured turn limit — and sends a single steer frame; after
                # a send the wait goes unbounded so the steered text can reach
                # its native injection point.
                soft_deadline = (
                    time.monotonic() + budgets.soft_timeout
                    if budgets.soft_timeout is not None
                    else None
                )
                turn_limit = (
                    budgets.turn_limit
                    if budgets.turn_limit is not None and budgets.turn_limit > 0
                    else None
                )
                terminal: dict | None = None
                # The cause the in-flight steer stands for; set once, which is
                # the one-shot guard across both triggers.
                wrap_reason: str | None = None
                while terminal is None and not handle.terminated:
                    frame = self._await(
                        lines, handle,
                        _is_event("identity", "usage", "steer", "result"),
                        deadline=None if wrap_reason else soft_deadline,
                    )
                    if frame is None:
                        if (
                            soft_deadline is None
                            or wrap_reason is not None
                            or process.poll() is not None
                        ):
                            break  # nothing left to steer, or the child is gone
                        wrap_reason = BUDGET_SOFT_REASON
                        self._send_budget_steer(process)
                    else:
                        event = _event_name(frame)
                        if event == "steer":
                            # The ack decides whether anything was applied: the
                            # native steer call reports QUEUEING, and a refused
                            # send leaves the turn's outcome untouched.
                            if frame.get("queued") is True:
                                handle.wrapped_up = True
                                if handle.reason is None:
                                    handle.reason = wrap_reason or BUDGET_SOFT_REASON
                        elif event == "result":
                            terminal = frame
                        elif event == "usage" and wrap_reason is None and turn_limit is not None:
                            calls = _frame_api_calls(frame)
                            if calls is not None and calls >= turn_limit:
                                wrap_reason = BUDGET_TURN_REASON
                                self._send_budget_steer(process)
                        # a repeat identity frame or any other frame: ignored
                frame = terminal
                if frame is None and handle.terminated:
                    # Cooperative stop: terminate() sent the worker's interrupt
                    # frame; give it a bounded chance to deliver its terminal
                    # frame with the native partial before the hard-stop
                    # cleanup in the finally block ends the group.
                    frame = self._await(
                        lines, handle, _is_event("result"),
                        deadline=time.monotonic() + _INTERRUPT_GRACE_SECONDS,
                        watch_terminated=False,
                    )
                if frame is None:
                    exit_status, reason = self._child_gone(process, handle)
                else:
                    settled, output, reason = _terminal_frame(frame, handle.terminated)
            handle.turn_owned = False
        finally:
            self._kill(handle)
        return self._outcome(
            handle, started_at=started_at, exit_status=exit_status,
            output=output, reason=reason, settled=settled,
            stderr_chunks=stderr_chunks,
        )

    def _send_budget_steer(self, process: subprocess.Popen[str]) -> None:
        """Send the one cooperative wrap-up steer: the configured budget
        guidance, as a live control frame on the job's own stdin. The worker's
        ``queued`` ack — the native ``AIAgent.steer()`` result, which
        acknowledges queueing rather than delivery — decides whether a budget
        cause is recorded, never the send itself."""
        self._send(process, {"event": "steer", "text": self._budget_prompt})

    def _outcome(
        self, handle: _HermesWorkerHandle, *, started_at: float,
        exit_status: int | None, output: str, reason: str | None, settled: bool,
        stderr_chunks: list[str],
    ) -> Outcome:
        """Build the terminal Outcome from the facts one run recorded.

        The run's own cause always wins; a dispatcher-recorded stop cause
        (terminate) stands only when the run recorded none. Hermes confirms no
        session-specific readable transcript file, so the transcript is None."""
        if reason is None:
            reason = handle.reason
        finished_at = time.time()
        return Outcome(
            success=settled and reason is None and not handle.terminated,
            exit_status=exit_status,
            output=output,
            error="".join(stderr_chunks).strip(),
            started_at=started_at,
            finished_at=finished_at,
            terminated=handle.terminated and not settled,
            transcript=None,
            reason=reason,
            failure_category=(
                "budget_exhausted" if handle.wrapped_up else
                "cancelled_by_request" if reason == "cancelled by request" else None
            ),
        )

    def _await(
        self,
        lines: queue_mod.Queue[str | None],
        worker_handle: _HermesWorkerHandle,
        predicate: Callable[[dict], bool],
        deadline: float | None = None,
        watch_terminated: bool = True,
    ) -> dict | None:
        """Read worker frames until *predicate* matches, the child is gone, or
        *deadline* passes. Returns the matching frame or None. With
        ``watch_terminated`` the read also ends as soon as Orchestra requests a
        stop; the interrupt grace read passes False to keep draining while the
        worker delivers its terminal frame."""
        while True:
            if watch_terminated and worker_handle.terminated:
                return None
            timeout = 0.2
            if deadline is not None:
                timeout = max(min(timeout, deadline - time.monotonic()), 0.0)
            try:
                line = lines.get(timeout=timeout)
            except queue_mod.Empty:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                continue
            if line is None:
                return None  # stdout closed: the worker exited or crashed
            frame = _parse(line)
            if frame is not None and predicate(frame):
                return frame

    def _child_gone(
        self, process: subprocess.Popen[str], worker_handle: _HermesWorkerHandle
    ) -> tuple[int | None, str | None]:
        """Outcome facts when a read ended without a matching frame.

        A requested stop is the recorded cause (no invented status); a child
        that left on its own before the terminal frame reports its real exit.
        """
        if worker_handle.terminated:
            return None, None
        code = _reap(process)
        return code, _unexpected_exit_reason(code)

    def _send(self, process: subprocess.Popen[str], record: dict) -> None:
        if process.stdin is None or process.stdin.closed:
            return
        try:
            process.stdin.write(json.dumps(record) + "\n")
            process.stdin.flush()
        except (OSError, ValueError):
            pass  # process gone; outcome reflects the failure

    def _kill(self, handle: _HermesWorkerHandle) -> None:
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
            process.wait(timeout=_REAP_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def _worker_argv(command: tuple[str, ...]) -> list[str]:
    """The launch argv for a rendered command, or a refusal naming it.

    The command's own shape is the whole contract — no extra configuration, no
    public option. It is ONE token, and that token names the interpreter this
    harness hands its worker path to: either Hermes's own name, resolved from
    Hermes's install record, or an interpreter somebody configured by path. The
    only thing appended is this harness's own worker path, so the launch is
    ``[<interpreter>, <agent_worker.py>]``. A command with anything else in it — a
    runner ahead of the token, interpreter options beside it — is a routing fault
    and is refused rather than launched. There is no second transport to fall
    back to.
    """
    if len(command) != 1:
        raise HarnessError(
            "hermes harness expects one command token ("
            f"{HERMES_COMMAND_TOKEN!r} for the installed Hermes runtime, or one "
            "interpreter path); the "
            f"{_WORKER_ENTRYPOINT.name} path is appended by the harness, so "
            f"{list(command)} is not a launch this job can run"
        )
    if command[0] == HERMES_COMMAND_TOKEN:
        return [str(_runtime_interpreter()), str(_WORKER_ENTRYPOINT)]
    if not _PYTHON_NAME.match(Path(command[0]).name):
        raise HarnessError(
            "hermes harness expects its command token to be "
            f"{HERMES_COMMAND_TOKEN!r} or a Python interpreter; {command[0]!r} is "
            f"neither, so {_WORKER_ENTRYPOINT.name} is not appended to it"
        )
    return [*command, str(_WORKER_ENTRYPOINT)]


def _runtime_interpreter(user_home: Path | None = None) -> Path:
    """The installed Hermes runtime's own interpreter, read from Hermes's record.

    Hermes writes ``~/.hermes/installs/<install>/facts.json`` for the environment
    it installed, and ``packages.venv.environment`` inside it is that environment's
    directory, so ``<environment>/bin/python3`` IS the installed runtime: the
    worker imports ``run_agent`` from the installation exactly as it stands, and
    nothing here prepares, syncs or repairs anything. The record is Hermes's and
    is the only source — no other location is searched and nothing is guessed. One
    record is a launch; more than one is refused by name, because choosing between
    them silently would run the job on a runtime nobody chose.
    """
    installs = (user_home if user_home is not None else Path.home()) / ".hermes" / "installs"
    if not installs.is_dir():
        raise HarnessError(
            "hermes harness resolves its interpreter from Hermes's install record, "
            f"and no install directory exists at {installs}: no Hermes runtime is "
            "installed for this user, so this job has no Hermes worker launch"
        )
    records = sorted(installs.glob(RUNTIME_RECORD_GLOB))
    if not records:
        raise HarnessError(
            "hermes harness resolves its interpreter from Hermes's install record, "
            f"and {installs} holds no {RUNTIME_RECORD_GLOB}: no Hermes runtime is "
            "recorded for this user, so this job has no Hermes worker launch"
        )
    if len(records) > 1:
        resolved = [(record, _record_interpreter(record)) for record in records]
        raise HarnessError(
            f"hermes harness found {len(resolved)} Hermes install records under "
            f"{installs}: "
            f"{', '.join(f'{record} -> {interpreter}' for record, interpreter in resolved)}"
            "; exactly one recorded runtime is a launch, so this job has none"
        )
    interpreter = _record_interpreter(records[0])
    if not interpreter.is_file():
        raise HarnessError(
            f"hermes harness resolved the installed Hermes interpreter to "
            f"{interpreter}, which is not a file: the recorded Hermes runtime is "
            "incomplete, so this job has no Hermes worker launch"
        )
    return interpreter


def _record_interpreter(record: Path) -> Path:
    """The interpreter one Hermes install record names, or a refusal naming it."""
    try:
        value: object = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as fault:
        raise HarnessError(
            f"hermes harness cannot read the Hermes runtime from {record}: "
            f"{type(fault).__name__}: {fault}"
        ) from fault
    shape = ".".join(RECORD_ENVIRONMENT_KEYS)
    for key in RECORD_ENVIRONMENT_KEYS:
        if not isinstance(value, dict) or key not in value:
            raise HarnessError(
                f"hermes harness cannot read the Hermes runtime from {record}: "
                f"'{shape}' is not a path"
            )
        value = value[key]
    if not isinstance(value, str) or not value.strip():
        raise HarnessError(
            f"hermes harness cannot read the Hermes runtime from {record}: "
            f"'{shape}' is not a path"
        )
    return Path(value, *INTERPRETER_RELATIVE_PATH)


def _require_hermes_home(job_id: str, env: Mapping[str, str]) -> None:
    """Fail before launch unless a Hermes profile home is actually selected.

    ``HERMES_HOME`` is Hermes's own profile selection, and a job must know which
    profile it runs as: the provider, the model default and the session store
    all come from that home. The value is only ever a selection somebody made —
    the installed Hermes host passes the profile its native session belongs to,
    or a role names one explicitly in its own ``env`` — so a missing one is
    refused here, before the child exists and long before any provider request.
    Nothing is defaulted (the platform's ``~/.hermes`` belongs to whoever runs
    the dispatcher, not to this job) and nothing is derived from the Hermes
    installation location or the command. A home that is named but is not a
    directory is the same fault: no profile can be resolved from it.
    """
    raw = (env.get(HERMES_HOME_ENV) or "").strip()
    if not raw:
        raise HarnessError(
            f"refusing to run hermes job {job_id!r} without a Hermes profile: "
            f"{HERMES_HOME_ENV} is not set, and the platform default is never "
            "assumed for a dispatched job. The installed Hermes host passes the "
            f"profile of the session that asked for the work; set {HERMES_HOME_ENV} "
            "in the dispatching environment or in the role's env to name one."
        )
    if not Path(raw).expanduser().is_dir():
        raise HarnessError(
            f"refusing to run hermes job {job_id!r}: {HERMES_HOME_ENV}={raw!r} is "
            "not a directory, so no Hermes profile can be resolved from it"
        )


def worker_session_id(job_id: str) -> str:
    """The native Hermes session id requested for one job (shared helper).

    Mirrors the Pi bundle's convention so both runtimes name a worker session
    the same way from ONE function. Hermes honors a requested ``session_id``,
    and the worker reports the id its agent actually runs under, so the
    harness never has to assume the request was taken.
    """
    return "orchestra-worker-" + job_id.replace(":", "-")


def _skill_text(plan: AgentPlan) -> str:
    """The resolved skill files as one system-prompt text, in plan order."""
    return "\n\n".join(
        Path(skill_path).read_text(encoding="utf-8") for skill_path in plan.skill_paths
    )


def _worker_payload(job_id: str, plan: AgentPlan, prompt: str) -> dict:
    """The ONE stdin frame that is the whole job.

    Model, skill text and assignment travel as data here and nowhere else —
    never argv, where skill text would be a size-capped, ``ps``-visible
    argument. The session id is the job-derived identity the worker is asked to
    run under.
    """
    return {
        "session_id": worker_session_id(job_id),
        "model": plan.model,
        "system_prompt": _skill_text(plan),
        "prompt": prompt,
    }


def _start_readers(
    process: subprocess.Popen[str],
) -> tuple[queue_mod.Queue[str | None], list[str]]:
    """Start the stdout line pump and stderr drain for the owned child.

    stdout is the framed channel, stderr is collected verbatim for the Outcome's
    error text. Daemon threads, so a child that never writes cannot hold the
    process alive after execute returns."""
    lines: queue_mod.Queue[str | None] = queue_mod.Queue()
    threading.Thread(target=_pump, args=(process.stdout, lines), daemon=True).start()
    stderr_chunks: list[str] = []
    threading.Thread(
        target=_drain, args=(process.stderr, stderr_chunks), daemon=True
    ).start()
    return lines, stderr_chunks


def _event_name(frame: dict) -> str | None:
    """The worker frame's event name, or None for a non-frame line.

    The transport's framing is one flat object per line — there is no RPC
    envelope to correlate against, so the event name alone routes a frame."""
    event = frame.get("event")
    return event if isinstance(event, str) else None


def _is_event(*names: str) -> Callable[[dict], bool]:
    """A predicate matching worker frames by event name."""
    wanted = set(names)
    def predicate(frame: dict) -> bool:
        return _event_name(frame) in wanted
    return predicate


def _frame_api_calls(frame: dict) -> int | None:
    """The native provider-call count from a ``usage`` frame, if it carries one."""
    calls = frame.get("api_calls")
    return calls if isinstance(calls, int) and not isinstance(calls, bool) else None


def _terminal_frame(frame: dict, terminated: bool) -> tuple[bool, str, str | None]:
    """What a worker's terminal frame says: completed, its text, and a cause.

    A turn Orchestra asked to stop keeps the cause already recorded on the
    handle — the interruption is that stop's consequence, not an independent
    failure. Anything else that did not complete reports the native cause the
    worker carried, telling an interruption nobody asked for apart from a plain
    incomplete turn.
    """
    text = frame.get("output")
    output = "" if text is None else (text if isinstance(text, str) else str(text))
    settled = frame.get("completed") is True
    if settled or terminated:
        return settled, output, None
    cause = "interrupted" if frame.get("interrupted") is True else "incomplete"
    reason = f"hermes turn ended {cause}"
    detail = frame.get("error")
    if isinstance(detail, str) and detail:
        reason = f"{reason}: {detail}"
    return settled, output, reason


def _unexpected_exit_reason(code: int | None) -> str:
    """Describe a child that left before its terminal frame, without inventing
    a cause. A negative status is the platform convention for a signal-kill;
    an unknown status is reported honestly as unknown rather than guessed."""
    if code is None:
        return "hermes exited without completing (exit status unknown)"
    if code < 0:
        return f"hermes was killed by signal {-code} without completing"
    return f"hermes exited with code {code} without completing"


def _reap(process: subprocess.Popen[str]) -> int | None:
    try:
        process.wait(timeout=_REAP_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    return process.returncode


def _pump(stream: IO[str] | None, lines: queue_mod.Queue[str | None]) -> None:
    try:
        if stream is not None:
            for line in stream:
                lines.put(line)
    finally:
        lines.put(None)


def _drain(stream: IO[str] | None, chunks: list[str]) -> None:
    try:
        if stream is not None:
            chunks.extend(stream)
    except (OSError, ValueError):
        pass


def _parse(line: str) -> dict | None:
    try:
        frame = json.loads(line)
    except ValueError:
        return None
    return frame if isinstance(frame, dict) else None
