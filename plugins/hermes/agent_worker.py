"""Orchestra-owned Hermes worker entrypoint — the candidate transport child.

Launched by the Hermes harness as ``<hermes python executable> <this file>``,
one subprocess per job. The configured executable is the installed Hermes
runtime's own Python, so this file imports the installed runtime exactly as it
is: no setup or environment preparation runs on the way, and no gateway starts,
so a job's worker is an ordinary Orchestra-owned child process whose turn runs
on Hermes's Python agent API (``run_agent.AIAgent``) instead of the stdio
JSON-RPC gateway. That is the point of the candidate route: the resolved skill
text goes to ``AIAgent(ephemeral_system_prompt=...)`` — the native system
prompt — where the gateway route could only seed it as a session message.

Nothing about the job is a command-line argument. The whole job arrives as ONE
JSON object on stdin, and the same stdin stream stays open afterwards as the
live control channel, so steering and stopping need no second transport:

    stdin, first line   {"session_id","model","system_prompt","prompt"}
    stdin, live         {"event":"steer","text":...}   {"event":"interrupt"}
    stdout, identity    {"event":"identity","session_id":...}
    stdout, usage       {"event":"usage","api_calls":...}
    stdout, steer ack   {"event":"steer","queued":true|false}
    stdout, terminal    {"event":"result","completed":...,"interrupted":...,
                         "output":...,"error":...}

stdout carries ONLY those frames, and this process owns it as the protocol
channel: everything the native stack prints (status and warning lines, retry
chatter, tool or provider noise) is sent to the child's stderr for the whole
lifetime of the job, so the reader above never has to tell model text apart
from protocol. The native turn's own text is reported in the single terminal
``result`` frame; the agent runs with ``quiet_mode=True`` on top of that.

The turn is persisted natively: the worker takes a WRITABLE handle on the
profile's own session store through Hermes's shipped assembly and hands it to
``AIAgent(persistence=...)``, which is what makes the agent write its session
row and its turn messages to the same store every other Hermes surface reads.
The worker opened the handle, so the worker releases it once the turn is over.

The profile this worker runs as is selected before launch, never here: the
harness requires a Hermes profile home and passes it as ``HERMES_HOME``, which
is what Hermes itself resolves a profile's provider, model default and session
store from, so the turn is served by the profile that asked for it. A job with
no profile selected never reaches this process at all.

Hermes semantics are reported as they are, never upgraded. ``AIAgent.steer()``
acknowledges QUEUEING (the text is delivered as its own user row once the
running tool batch ends), so the ``steer`` ack says ``queued`` and nothing more
— delivery to a later model request is the native loop's, not a claim this file
can make. A requested stop asks the native loop to interrupt (``hard_cancel``
through Hermes's own stop producer when available), and the turn's own partial
text is preserved in the terminal frame. The identity frame reports the agent's
confirmed ``session_id``; Hermes keeps session history in its shared store and
confirms no session-specific readable transcript file, so no path is invented
here or above it.

The Hermes import is lazy (inside ``build_agent``) so this module loads, and its
framing is testable, without a Hermes install on the path.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout, suppress
from typing import IO, Any

# The stop cause handed to the native interrupt, so a cooperative partial says
# who asked for it.
STOP_MESSAGE = "orchestra requested a stop"

# The job payload's required string fields. ``system_prompt`` may be empty
# (a job with no resolved skills runs without a native system prompt).
_REQUIRED_FIELDS = ("session_id", "model", "prompt")


class FrameWriter:
    """Thread-safe JSON-lines writer for the single stdout channel.

    The turn thread (usage ticks, terminal frame) and the live control thread
    (steer acks) both emit, so one lock keeps every frame whole.
    """

    def __init__(self, stream: IO[str]) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def emit(self, frame: dict) -> None:
        line = json.dumps(frame, default=str)
        with self._lock:
            try:
                self._stream.write(line + "\n")
                self._stream.flush()
            except (OSError, ValueError):
                pass  # channel closed: the parent reaps the child and reports it


def _parse(line: str) -> dict | None:
    """One control/payload frame, or None for anything that is not an object."""
    try:
        frame = json.loads(line)
    except ValueError:
        return None
    return frame if isinstance(frame, dict) else None


def read_payload(stdin: IO[str]) -> dict | None:
    """The job payload: the first stdin line that parses as a JSON object.

    Returns None when stdin ends first, or when the frame is missing a required
    string field — an unusable payload is a hard launch fault, reported as a
    terminal frame rather than a silent no-op turn.
    """
    for line in stdin:
        frame = _parse(line)
        if frame is None:
            continue
        if not all(isinstance(frame.get(key), str) for key in _REQUIRED_FIELDS):
            return None
        if not isinstance(frame.get("system_prompt"), str):
            return None
        return frame
    return None


def open_store() -> Any:
    """Take a WRITABLE handle on the profile's own session store.

    ``persistence_assembly.open_persistence(profile_scope(), eager=True)`` is
    the installed assembly's own entry (v1.0.3): ``profile_scope()`` resolves
    the home this process already runs as, so the session row lands in the
    store the rest of the profile reads, and ``eager=True`` opens it here — an
    unopenable store fails at acquisition, where the worker can report the
    cause, instead of at the turn's first write. The handle is a writer
    (``read_only`` False), and a writer handle handed to ``AIAgent`` alone
    becomes the agent's store as well as its storage interface, which is what
    persists the session row and the turn's messages. Whoever opened the handle
    releases it: ``run_job`` closes it after the turn, and the agent never owns
    a caller-supplied handle.
    """
    from persistence_assembly import open_persistence, profile_scope

    return open_persistence(profile_scope(), eager=True)


def build_agent(payload: dict, on_step: Callable[[int], None], store: Any) -> Any:
    """Build the native Hermes agent for one job payload and the worker's store.

    ``model`` is the job's planned model on the agent itself (the candidate
    transport has no gateway default to override), ``session_id`` is the job
    identity requested from the caller — Hermes honors a requested id — and the
    full resolved skill text goes to ``ephemeral_system_prompt``, the native
    system prompt layer, never conversation history. ``step_callback`` is the
    native per-iteration hook, the source of the live usage frames.

    No endpoint, key or provider is passed: provider resolution stays exactly
    what the profile says, the same config every other Hermes surface reads.
    ``persistence`` is the worker's writable handle — the native route to the
    session row and the turn transcript.
    """
    from run_agent import AIAgent

    return AIAgent(
        model=payload["model"],
        session_id=payload["session_id"],
        ephemeral_system_prompt=payload["system_prompt"] or None,
        quiet_mode=True,
        step_callback=lambda calls, *_args: on_step(calls),
        persistence=store,
    )


def request_interrupt(agent: Any, message: str) -> bool:
    """Ask the native loop to stop, through Hermes's own stop producer.

    ``agent.interrupt_compat.request_hard_interrupt`` is the shipped helper for
    explicit stop producers: it prefers the native ``hard_interrupt`` ABI and
    falls back to ``interrupt``. An agent without either is reported honestly
    instead of raising into a shutdown.
    """
    try:
        from agent.interrupt_compat import request_hard_interrupt
    except ImportError:
        request_hard_interrupt = None  # type: ignore[assignment]
    # Every stop path here is best-effort and bounded by what the caller does
    # next (the harness ends the process group regardless), so a failing native
    # call is never allowed to raise into a shutdown.
    if request_hard_interrupt is not None:
        with suppress(Exception):
            if request_hard_interrupt(agent, message):
                return True
    interrupt = getattr(agent, "interrupt", None)
    if not callable(interrupt):
        return False
    with suppress(Exception):
        interrupt(message, hard_cancel=True)
        return True
    with suppress(Exception):  # an agent without the hard_cancel keyword
        interrupt(message)
        return True
    return False


def result_frame(result: Any) -> dict:
    """The terminal ``result`` frame from the native turn envelope.

    The native loop reports ``completed``/``interrupted``/``api_calls`` and the
    final text; a failed turn also carries ``error``. Absent or non-string error
    detail falls back to the native ``turn_exit_reason`` so the cause the loop
    actually recorded is what travels, and an envelope that is not a dict at all
    says so instead of reporting an empty success.
    """
    if not isinstance(result, dict):
        return {
            "event": "result", "completed": False, "interrupted": False,
            "output": "", "error": "hermes turn returned no result envelope",
        }
    completed = bool(result.get("completed"))
    interrupted = bool(result.get("interrupted"))
    error = result.get("error")
    error = error if isinstance(error, str) and error else None
    if error is None and not completed and not interrupted:
        reason = result.get("turn_exit_reason")
        error = reason if isinstance(reason, str) and reason else None
    output = result.get("final_response")
    if output is None:
        output = ""
    elif not isinstance(output, str):
        output = str(output)
    return {
        "event": "result", "completed": completed, "interrupted": interrupted,
        "output": output, "error": error,
    }


def _serve_controls(stdin: IO[str], agent: Any, emit: Callable[[dict, ], None]) -> None:
    """Live control reader: the job stdin, after the payload line.

    ``{"event":"steer","text":...}`` hands the text to the native
    ``AIAgent.steer()`` and acks what the native call actually said — queueing,
    never delivery. ``{"event":"interrupt"}`` requests the native stop. Every
    other frame is ignored, and stdin EOF (the parent closing the pipe) ends the
    reader without touching the turn: the parent's hard stop owns the group.
    """
    for line in stdin:
        frame = _parse(line)
        if frame is None:
            continue
        event = frame.get("event")
        if event == "steer":
            text = frame.get("text")
            queued = False
            if isinstance(text, str) and text:
                # A native steer failure is reported as "not queued" — it is
                # never allowed to end the control thread, which must stay
                # reading so a later stop frame still reaches the turn.
                with suppress(Exception):
                    queued = bool(agent.steer(text))
            emit({"event": "steer", "queued": queued})
        elif event == "interrupt":
            request_interrupt(agent, STOP_MESSAGE)


def _usage_ticker(emit: Callable[[dict], None]) -> Callable[[int], None]:
    """The step hook: one usage frame per native provider-call tick."""
    def on_step(calls: int) -> None:
        emit({"event": "usage", "api_calls": calls})
    return on_step


def run_job(
    payload: dict,
    stdin: IO[str],
    emit: Callable[[dict], None],
    *,
    agent_factory: Callable[[dict, Callable[[int], None], Any], Any] = build_agent,
) -> bool:
    """Run one job turn, emitting identity, usage and exactly one terminal frame.

    Returns whether a terminal frame was emitted. A construction or turn failure
    still ends in a terminal frame carrying the cause: the reader above reports
    what happened instead of inventing an outcome, and the process never hangs
    waiting for a turn that cannot run. A store that cannot be opened is a
    construction failure reported the same way, so a turn never runs with no
    native session behind it.

    The store handle this function opened is released after the turn, on every
    path — completed, interrupted, failed, or a turn that raised — because a
    dedicated writer left open pins its store for the life of the process.
    """
    store = None
    try:
        try:
            store = open_store()
            agent = agent_factory(payload, _usage_ticker(emit), store)
        except BaseException as exc:  # noqa: BLE001 — reported, never swallowed
            emit(result_frame({
                "completed": False, "interrupted": False,
                "error": f"hermes agent build failed: {type(exc).__name__}: {exc}",
            }))
            return False
        native_id = getattr(agent, "session_id", None)
        emit({
            "event": "identity",
            "session_id": native_id if isinstance(native_id, str) and native_id
            else payload["session_id"],
        })
        threading.Thread(
            target=_serve_controls, args=(stdin, agent, emit), daemon=True
        ).start()
        try:
            result = agent.run_conversation(payload["prompt"])
        except BaseException as exc:  # noqa: BLE001 — the turn's failure IS the outcome
            result = {
                "completed": False, "interrupted": False,
                "error": f"hermes turn failed: {type(exc).__name__}: {exc}",
            }
        emit(result_frame(result))
        return True
    finally:
        if store is not None:
            # Released after the terminal frame: the turn's writes are the
            # native loop's, and a close that cannot land must not replace the
            # outcome the turn already reported.
            with suppress(Exception):
                store.close()


def main(argv: list[str] | None = None, *,
         stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> int:
    """Entry point: payload in, frames out. Returns the process exit code.

    The terminal frame is authoritative for the caller, so the exit code only
    distinguishes "ran a turn and reported it" (0) from "never got a usable job"
    (1); a failed or interrupted turn still reports 0 because it reported.
    """
    job_stdin: IO[str] = sys.stdin if stdin is None else stdin
    out: IO[str] = sys.stdout if stdout is None else stdout
    emit = FrameWriter(out).emit
    # stdout is the protocol channel for the whole job. ``FrameWriter`` holds
    # the stream it was given, so redirecting the interpreter's stdout to stderr
    # here sends every native print — the agent's status and warning lines,
    # retry chatter, anything a tool or provider writes — to the child's stderr,
    # where the harness reports it as the run's error text, while the frames
    # below still land whole on the protocol channel. ``sys.stderr`` is only
    # absent for an interpreter with no error stream at all, in which case
    # nothing is redirected rather than pointing the channel at nothing.
    chatter = redirect_stdout(sys.stderr) if sys.stderr is not None else nullcontext()
    with chatter:
        payload = read_payload(job_stdin)
        if payload is None:
            emit({
                "event": "result", "completed": False, "interrupted": False,
                "output": "", "error": "no usable job payload on stdin",
            })
            return 1
        return 0 if run_job(payload, job_stdin, emit) else 1


if __name__ == "__main__":
    sys.exit(main())
