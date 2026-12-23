"""One installed-Hermes host journey: the installed plugin admits Orchestra
reports into the live native session that produced them.

Boundaries:

- Real installed host: interactive ``hermes chat``, the native session path a
  person actually runs, driven through a controlled PTY. Opening that session
  fires ``on_session_open`` in the plugin, and the host's own prompt is what
  receives the command. The plugin under test is the copy the real installer
  placed in the disposable test home, so the installed ``install.json``
  record — not the checkout layout — decides which core the attached host
  launches.
- Real Orchestra core: the core process the installed plugin spawns itself for
  that session, bound to the native session id it was handed. Dispatch is
  native too: each assignment is ``/orch do <goal>`` typed at the live host's
  own prompt, so the acknowledgement comes from that session's attached core
  and the report returns through the same attachment.
- One controlled boundary: the loopback mock model API answers the host
  session's own turns. The Orchestra worker is a deliberate controlled failure (a
  recorded Hermes runtime whose interpreter exits nonzero at once), so this
  journey proves the host's admission path independently of the worker journey's
  success path.
- Every launched child gets an explicit allowlist environment
  (:func:`~tests.fixtures.hermes_environment.child_env`), never the ambient
  one: no inherited Hermes profile, credential, shared state, or cache location.

Assertions read what the system actually recorded: the native session's own
SQLite in the disposable home (one plugin admission aimed at the originating
session, one admitted user message carrying that session's report), the
scratch queue's persisted job statuses, and the core's parent-context capture
artifact for a dispatched run — the real conversation the host's storage
holds, checked against the parent-conversation text unique to this session.
The acknowledgement is what the live host itself printed in answer to the
command, never an invented schema. Everything native is scoped to the one
session this run created: its id comes from the host's own store, recorded by
a completed turn of its own conversation, and every native query is bound to
it, so a session an earlier run left in a reused home cannot answer for this
one. Causal order is witnessed rather than sampled — the first report is
observed admitted before a second run is dispatched, and the second report's
own content can only name the second run because the first acceptance was
recorded, which the host can answer only after the admission it made. The
session then closes the native way: ``/quit``, whose finalize is the signal
the plugin's own cleanup rides on.

The home is caller-prepared and disposable (``hermes_environment``): this test
installs only the plugin, writes only under that home and ``tmp_path``, and
provisions nothing. It leaves the profile gateway the host starts for that
home to its own idle exit. Opt-in — with ``ORCHESTRA_HERMES_INTEGRATION``
unset the fixture skips the test, so the ordinary suite is unaffected, and a
skip is not passing evidence.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pty
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

import pytest

from orchestra.terminate import launch_start_time, terminate_group
from tests.fixtures import hermes_environment as hermes_environment_fixtures
from tests.fixtures.hermes_environment import HermesEnvironment, child_env, stage_hermes_runtime
from tests.fixtures.hermes_mock_model import (
    MOCK_ANSWER,
    MOCK_MODEL,
    MockModelServer,
    write_hermes_model_config,
)

# pytest resolves a fixture by its module attribute name, so the opt-in runtime
# fixture is bound here under the name this module's test requests.
hermes_environment = hermes_environment_fixtures.hermes_environment

REPO_ROOT = Path(__file__).resolve().parents[1]

# The bundle's installer is loaded from its bundle path, the same way core's
# install surface loads each bundle's ``install`` module.
INSTALL_PATH = REPO_ROOT / "plugins" / "hermes" / "install.py"

_spec = importlib.util.spec_from_file_location("hermes_install_installed_host", INSTALL_PATH)
assert _spec is not None and _spec.loader is not None
install = importlib.util.module_from_spec(_spec)
sys.modules["hermes_install_installed_host"] = install
_spec.loader.exec_module(install)

# The report header core renders into every delivered report, naming the parent
# session it was produced for.
REPORT_HEADER = "Orchestra report ("
# The one real turn's user text — parent-conversation text the capture
# assertion checks, shared so the literal exists once.
SMOKE_TURN = "Reply with one short line."
SKILL_MARKER = "HERMES-INSTALLED-ORCHESTRATOR-GUIDANCE"
# The plugin id Hermes enables and lists the installed copy by.
PLUGIN_ID = "orchestra-hermes"
ROLE = "host_probe"
# The native dispatch command the journey types, and the two forms of the
# host's answer to it: the core's acknowledgement, or the readable refusal the
# plugin or the host prints in its place.
DISPATCH_COMMAND = "/orch do"
DISPATCH_ANSWER = r"Run: [0-9a-f]{32}|Orchestra do failed:|No Orchestra core|Unknown command"
# A home that has never answered the native consent offer prints it after
# startup begins; a home that has goes straight to its own prompt. Either way,
# the prompt text is what says the host will read input.
STARTUP_MENU = r"Help improve Hermes\?|Choice \[default"
CHAT_READY = r"Welcome to Hermes Agent|Type your message"
# The host's own composer-live signal: the terminal-state marker the TUI prints
# once its input reader is up. A prompt typed before it lands in the startup
# banner's input burst and is read as a paste, never submitted. This OSC is
# ST-terminated, so CONTROL_SEQUENCE leaves it in the stripped transcript.
COMPOSER_READY = r"state=idle:app=hermes"
# Terminal control sequences, so a match is on what the host printed rather
# than on how it painted it.
CONTROL_SEQUENCE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]")

# Bounds. A cold prepared home can boot in a couple of minutes and a warm one
# in about ten seconds, so the startup and turn bounds cover the cold case
# without pinning a speed; the admission wait only has to outlast delivery and
# the drain. A command typed while a turn runs is queued by the host, so the
# dispatch bound has to outlast that turn, and ``/quit`` is queued the same way.
STARTUP_TIMEOUT_S = 240.0
TURN_TIMEOUT_S = 240.0
DISPATCH_TIMEOUT_S = 240.0
ADMISSION_TIMEOUT_S = 120.0
QUIT_TIMEOUT_S = 60.0
CLEANUP_GRACE_S = 2.0


def _config_dir(tmp_path: Path) -> Path:
    """Scratch Orchestra config: one deliberately failing harness and its role."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", config_dir / "prompts.yaml")
    (config_dir / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nlog_dir: {tmp_path / 'logs'}\n"
        f"default_timeout: {int(DISPATCH_TIMEOUT_S)}\n"
        f"soft_timeout: {int(DISPATCH_TIMEOUT_S) - 60}\n"
        "turn_limit: 20\n"
        "concurrency:\n  global: 2\n  per_session: 1\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    (config_dir / "harnesses.yaml").write_text(
        f"{ROLE}:\n"
        "  harness: hermes\n"
        # Hermes's own name, as shipped. The run stages an install record whose
        # interpreter exits nonzero at once, so the job fails for a real,
        # controlled reason without spending a model turn.
        '  command: ["hermes"]\n',
        encoding="utf-8",
    )
    (config_dir / "agent-catalog.yaml").write_text(
        f"default_role: {ROLE}\nmodel_limits: {{}}\nroles:\n"
        "  orchestrator:\n    skills: [host-probe]\n"
        f"  {ROLE}:\n"
        "    enabled: true\n"
        f"    harness_config: {ROLE}\n"
        f'    model: "{MOCK_MODEL}"\n'
        "    env: {}\n"
        "    skills: []\n"
        "    parent_context: true\n"
        "    auto_verify: false\n"
        "    dispatch_hint: Answer the assignment directly and concisely.\n",
        encoding="utf-8",
    )
    skill = config_dir / "skills" / "host-probe"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"# Host probe\n\n{SKILL_MARKER}\n", encoding="utf-8")
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "logs").mkdir(exist_ok=True)
    return config_dir


def _stage_failing_worker_runtime(env: HermesEnvironment, tmp_path: Path) -> Path:
    """Stage a recorded Hermes runtime whose interpreter fails the moment it runs.

    The Hermes harness resolves the worker's interpreter from Hermes's install
    record, so the controlled failure is the recorded interpreter itself: a child
    that exits nonzero at once fails the job for a real reason, spends no model
    turn, and leaves nobody's real installation involved.
    """
    environment = tmp_path / "controlled-failure-runtime"
    (environment / "bin").mkdir(parents=True)
    interpreter = environment / "bin" / "python3"
    interpreter.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    interpreter.chmod(0o755)
    return stage_hermes_runtime(
        env.home, install_id="orch-controlled-failure", environment=environment
    )


def _write_hermes_home_config(hermes_home: Path) -> None:
    """The host home's own settings: the plugin enabled and its native
    injection opt-in that Hermes refuses by default, plus the quiet-turn
    settings this journey needs. The model selection itself belongs to the
    fixture helper (:func:`write_hermes_model_config`), called beside this."""
    (hermes_home / "config.yaml").write_text(
        "auxiliary:\n"
        "  title_generation:\n"
        "    enabled: false\n"
        "approvals:\n"
        "  mode: false\n"
        "onboarding:\n"
        "  run: false\n"
        "security:\n"
        "  allow_lazy_installs: false\n"
        "plugins:\n"
        "  enabled:\n"
        f"    - {PLUGIN_ID}\n"
        "  entries:\n"
        f"    {PLUGIN_ID}:\n"
        "      allow_gateway_injection: true\n",
        encoding="utf-8",
    )


class _ChatHost:
    """One interactive host session driven through a controlled PTY.

    Nothing here is Hermes-specific: it launches an argv under an explicit
    environment and treats the terminal as the only channel. Input is one
    typed line plus Enter, and everything read back is what the host itself
    printed. The raw stream is kept on disk and a control-stripped transcript
    in memory, so a caller matches on the host's words.

    Every wait pumps the terminal, because a caller that polls only the
    database lets the terminal's buffer fill and blocks the host on its own
    output.
    """

    def __init__(self, proc: subprocess.Popen[bytes], master: int, log: TextIO) -> None:
        self._proc = proc
        self._master = master
        self._log = log
        self._raw = ""

    @classmethod
    def spawn(
        cls, argv: list[str], *, env: dict[str, str], cwd: Path, log_path: Path
    ) -> _ChatHost:
        """Launch the host on its own PTY, in its own process group."""
        master, slave = pty.openpty()
        log = log_path.open("w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=str(cwd),
                env=env,
                start_new_session=True,
            )
        except BaseException:
            os.close(master)
            os.close(slave)
            log.close()
            raise
        os.close(slave)
        return cls(proc, master, log)

    # -- terminal ------------------------------------------------------------

    @property
    def transcript(self) -> str:
        """Everything the host has printed, without its terminal control."""
        return CONTROL_SEQUENCE.sub("", self._raw)

    def mark(self) -> int:
        """A position in the host's output, to read an answer from after it."""
        return len(self._raw)

    def text_since(self, mark: int) -> str:
        """What the host printed after ``mark`` — its answer to one input."""
        return CONTROL_SEQUENCE.sub("", self._raw[mark:])

    def tail(self, limit: int = 2000) -> str:
        """The host's most recent output, for failure messages."""
        return CONTROL_SEQUENCE.sub("", self._raw[-limit:])

    def pump(self, seconds: float) -> None:
        """Read whatever the host prints for up to ``seconds``.

        A closed terminal is the host exiting, not an error: its exit code is
        what the journey reads next.
        """
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self._master], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = os.read(self._master, 65536)
            except OSError:
                return
            if not chunk:
                return
            text = chunk.decode("utf-8", "replace")
            self._raw += text
            self._log.write(text)
            self._log.flush()

    def send(self, line: str = "") -> None:
        """Type one line at the host's prompt and press Enter.

        The text and the Enter are two writes with the host's input-burst
        window between them, because an Enter that lands right behind its text
        is read as a pasted newline, not a submit: a single scripted write can
        otherwise leave the line sitting in the composer forever.
        """
        if line:
            os.write(self._master, line.encode())
            self.pump(0.2)
        os.write(self._master, b"\r")
        self.pump(0.2)

    # -- waits ---------------------------------------------------------------

    def _settles(self, settled: Callable[[], bool], timeout: float) -> bool:
        """Pump the terminal while polling ``settled``, up to ``timeout``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(0.2)
            if settled():
                return True
        return False

    def wait(self, what: str, settled: Callable[[], bool], *, timeout: float) -> None:
        """Wait for ``settled``, failing with the host's own last output.

        A stuck journey then names both what it was waiting for and what the
        host last said, instead of only the first.
        """
        if not self._settles(settled, timeout):
            raise AssertionError(
                f"{what}: not reached within {timeout}s\nlast host output:\n{self.tail()}"
            )

    def expect(self, pattern: str, *, what: str, timeout: float, since: int = 0) -> None:
        """Wait for ``pattern`` in the host's own output after ``since``."""
        self.wait(
            what,
            lambda: bool(re.search(pattern, CONTROL_SEQUENCE.sub("", self._raw[since:]))),
            timeout=timeout,
        )

    def exit_code(self, *, timeout: float) -> int | None:
        """The host's exit code once it leaves, or None while it still runs."""
        deadline = time.monotonic() + timeout
        while True:
            code = self._proc.poll()
            if code is not None:
                return code
            if time.monotonic() >= deadline:
                return None
            self.pump(0.2)

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        """End the host's own process group and release the terminal.

        The profile gateway the host started for the test home is left idle,
        exactly as the host leaves it: it owns its own idle exit, and nothing
        here reaches past this run's own child.
        """
        pid = self._proc.pid
        if pid is not None:
            terminate_group(
                pid,
                launch_start_time(pid),
                grace=CLEANUP_GRACE_S,
                kill_grace=CLEANUP_GRACE_S,
            )
        try:
            self._proc.wait(timeout=CLEANUP_GRACE_S + 1.0)
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.close(self._master)
            except OSError:
                pass
            self._log.close()


def _native_dispatch(chat: _ChatHost, goal: str) -> str:
    """One native dispatch on the live session: ``/orch do <goal>`` typed at the
    host's own prompt, returning the run id it acknowledged.

    The command runs in the session's own scope and dispatches through that
    session's attached core, so the reply the host prints is the core's own
    acknowledgement. The answer is read from after this input, because a
    command typed while a turn is running is queued by the host and answered
    once that turn drains.
    """
    since = chat.mark()
    chat.send(f"{DISPATCH_COMMAND} {goal}")
    chat.expect(
        DISPATCH_ANSWER,
        what="the native command's own acknowledgement",
        timeout=DISPATCH_TIMEOUT_S,
        since=since,
    )
    reply = chat.text_since(since)
    match = re.search(r"Run: ([0-9a-f]{32})", reply)
    assert match, (
        f"the native command did not acknowledge this dispatch; it answered: {reply[-1500:]!r}"
    )
    return match.group(1)


def _job_status(state_dir: Path, run_id: str) -> str:
    """The persisted status of the run's single job, read from the scratch
    queue's own database — the core's durable record of the controlled
    failure, not the command's or the plugin's claim."""
    jobs = _rows(
        state_dir / "queue.db",
        "SELECT status FROM jobs WHERE run_id = ?",
        (run_id,),
    )
    assert len(jobs) == 1, f"one job per dispatch is expected; got {jobs}"
    return str(jobs[0][0])


def _parent_context_capture(state_dir: Path, run_id: str) -> str:
    """The core's captured parent-context artifact for one dispatched run —
    the parent conversation the core asked the host for (the role opts in via
    ``parent_context``) and Submit recorded under the run's artifacts area.
    Read from the core's own durable file, not the plugin's or the command's
    claim."""
    captures = sorted((state_dir / "artifacts" / run_id).glob("*.parent-context"))
    assert len(captures) == 1, (
        f"one parent-context capture per dispatched run is expected; got {captures}"
    )
    return captures[0].read_text(encoding="utf-8")


def _rows(db: Path, sql: str, args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Read-only query against a SQLite database the run owns — the disposable
    home's Hermes store or the scratch queue."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _message_text(cell: Any) -> str:
    """One stored message cell as text, JSON-encoded multimodal parts included."""
    if isinstance(cell, list):
        parsed = cell
    else:
        text = "" if cell is None else str(cell)
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, list):
        return " ".join(str(part.get("text", "")) for part in parsed if isinstance(part, dict))
    return text


def _sessions_with_turn(db: Path, *, since: float, turn: str, answer: str) -> list[str]:
    """The native sessions started at or after ``since`` whose own stored
    transcript holds a completed turn: ``turn`` as user text and ``answer`` as
    the model's saved reply.

    Both the identity and the conversation come from the host's own store, so
    the session is one the host really had and the turn is one it really
    captured. The ``since`` bound is what keeps a session an earlier run left
    in a reused home from answering for this one.
    """
    found = []
    for (candidate,) in _rows(
        db, "SELECT id FROM sessions WHERE started_at >= ? ORDER BY started_at", (since,)
    ):
        transcript = [
            (str(role), _message_text(content))
            for role, content in _rows(
                db,
                "SELECT role, content FROM messages"
                " WHERE session_id = ? AND active = 1 ORDER BY id",
                (str(candidate),),
            )
        ]
        if any(role == "user" and turn in text for role, text in transcript) and any(
            role == "assistant" and answer in text for role, text in transcript
        ):
            found.append(str(candidate))
    return found


def _admissions(db: Path, native_id: str) -> list[tuple[str, str, str]]:
    """The plugin-produced admissions aimed at the native session, oldest first,
    so an index names the dispatch that made it."""
    return [
        (str(request_id), str(principal), str(payload))
        for request_id, principal, payload in _rows(
            db,
            "SELECT request_id, principal_id, payload_json FROM session_admissions"
            " WHERE target_session_id = ? AND request_id LIKE ? ORDER BY rowid",
            (native_id, f"%{PLUGIN_ID}%"),
        )
    ]


def _report_messages(db: Path, native_id: str) -> list[str]:
    """The user messages the native session actually holds that are reports."""
    return [
        str(content)
        for (content,) in _rows(
            db,
            "SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id",
            (native_id,),
        )
        if content and REPORT_HEADER in str(content)
    ]


def test_installed_host_admits_one_report_into_its_originating_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermes_environment: HermesEnvironment,
) -> None:
    """One live native session, two native dispatches, each report admitted into
    the session that produced it."""
    env = hermes_environment
    # The installer resolves the destination from HERMES_HOME.
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    (tmp_path / "tmp").mkdir()
    db = env.hermes_home / "state.db"

    state_dir = tmp_path / "state"
    _stage_failing_worker_runtime(env, tmp_path)
    with MockModelServer() as mock:
        config_dir = _config_dir(tmp_path)
        _write_hermes_home_config(env.hermes_home)
        write_hermes_model_config(env.hermes_home, base_url=mock.base_url)
        target = install.install_hermes(force=True, source_root=REPO_ROOT)
        assert (target / "install.json").is_file(), (
            "the installed copy must carry the checkout record its core launch resolves from"
        )

        started_at = time.time()
        chat = _ChatHost.spawn(
            [str(env.bin), "chat"],
            env=child_env(env, config_dir=config_dir, tmp_path=tmp_path, base_url=mock.base_url),
            cwd=tmp_path,
            log_path=tmp_path / "chat-pty.log",
        )
        try:
            # A home that has never answered the native consent offer prints it
            # after startup begins and drains stdin when it does, so anything
            # typed earlier is discarded and the menu would swallow the first
            # real input. Enter alone takes the offer's default on both of its
            # surfaces; a home that already answered prints no menu at all.
            chat.expect(
                f"{STARTUP_MENU}|{CHAT_READY}",
                what="the chat host to show its startup menu or its prompt",
                timeout=STARTUP_TIMEOUT_S,
            )
            if re.search(STARTUP_MENU, chat.transcript):
                chat.send()
                chat.pump(1.0)
            chat.expect(
                CHAT_READY,
                what="the chat host to draw its prompt",
                timeout=STARTUP_TIMEOUT_S,
            )
            # The prompt alone does not mean the host reads input: only its own
            # idle composer state does. Type the first turn only after that,
            # else it sits unread in the composer and never reaches the model.
            chat.expect(
                COMPOSER_READY,
                what="the chat host to report a live composer",
                timeout=STARTUP_TIMEOUT_S,
            )

            # One real turn first, read back from the host's own store: it makes
            # the session a live conversation, gives the opted-in role a real
            # parent context to capture, and yields the native session id the
            # host itself recorded for this run.
            native_sessions: list[str] = []

            def captured_turn() -> bool:
                native_sessions[:] = _sessions_with_turn(
                    db, since=started_at, turn=SMOKE_TURN, answer=MOCK_ANSWER
                )
                return bool(native_sessions)

            chat.send(SMOKE_TURN)
            chat.wait(
                "the host to record a completed turn of its own conversation",
                captured_turn,
                timeout=TURN_TIMEOUT_S,
            )
            assert len(native_sessions) == 1, (
                f"this run must own exactly one native session; got {native_sessions}"
            )
            native_id = native_sessions[0]

            def assert_guidance(turn: str, count: int) -> None:
                provider_requests = [
                    request for request in mock.requests()
                    if any(message.get("role") == "user" and turn in _message_text(message.get("content"))
                           for message in request.get("messages", []))
                ]
                assert provider_requests, f"No model request carried {turn!r}"
                request = provider_requests[-1]
                names = {tool["function"]["name"] for tool in request.get("tools", [])
                         if tool.get("type") == "function"}
                assert names & {"orch_dispatch", "orch_status"} == (
                    {"orch_dispatch", "orch_status"} if count else set()
                )
                messages = request["messages"]
                system = "\n".join(_message_text(message.get("content")) for message in messages
                                   if message.get("role") in {"system", "developer"})
                assert system.replace(SKILL_MARKER, "").strip(), "Native guidance was lost"
                assert system.count(SKILL_MARKER) == count
                assert not any(SKILL_MARKER in _message_text(message.get("content"))
                               for message in messages
                               if message.get("role") not in {"system", "developer"})

            assert_guidance(SMOKE_TURN, 1)
            for mode, count in (("off", 0), ("on", 1)):
                mark = chat.mark()
                chat.send(f"/orch {mode}")
                chat.expect(f"Orchestra: {mode}", what=f"the core mode to become {mode}",
                            timeout=TURN_TIMEOUT_S, since=mark)
                turn = f"Give a short answer after mode {mode}."
                chat.send(turn)
                def turn_finished(turn: str = turn) -> bool:
                    return native_id in _sessions_with_turn(
                        db, since=started_at, turn=turn, answer=MOCK_ANSWER,
                    )

                chat.wait(
                    f"the same native session to finish the {mode} turn",
                    turn_finished,
                    timeout=TURN_TIMEOUT_S,
                )
                assert_guidance(turn, count)

            # The first deliberately failing run: its report is the one this
            # journey watches enter the native session.
            run_first = _native_dispatch(chat, "Report the host admission path.")

            # Native admission, then the report as a real user message of that
            # same session — the host's own records, not the plugin's claims.
            chat.wait(
                f"the first report admitted into {native_id}; admissions so far "
                f"{_admissions(db, native_id)}",
                lambda: len(_report_messages(db, native_id)) >= 1,
                timeout=ADMISSION_TIMEOUT_S,
            )
            admitted = _report_messages(db, native_id)
            assert len(admitted) == 1, f"exactly one report may be admitted; got {len(admitted)}"
            assert native_id in admitted[0], (
                f"the admitted report must name its originating session; got {admitted[0]!r}"
            )
            assert run_first in admitted[0], (
                f"the admitted report must name the run it reports; got {admitted[0]!r}"
            )
            assert ROLE in admitted[0], (
                f"the admitted report must name the failing role; got {admitted[0]!r}"
            )
            # The controlled failure's durable outcome, from the core's own
            # queue: a report is assembled only from terminal jobs, so by the
            # admission above the job is settled.
            first_status = _job_status(state_dir, run_first)
            assert first_status == "failed", (
                f"the controlled worker failure must fail its job; got {first_status!r}"
            )
            plugin_admissions = _admissions(db, native_id)
            assert len(plugin_admissions) == 1, (
                f"exactly one plugin admission may aim at the session; got {plugin_admissions}"
            )
            assert run_first in plugin_admissions[0][2], (
                f"the admitted payload must carry this run's report; got {plugin_admissions[0][2]!r}"
            )

            # The opted-in role's parent context: the core asked the host for
            # this session's saved conversation and recorded the real capture
            # in the run's artifacts. The smoke turn and the host's own saved
            # model answer are parent-conversation text unique to the session
            # — proof the capture came from the host's storage, not from the
            # prompt, config, or invented filler.
            captured = _parent_context_capture(state_dir, run_first)
            assert SMOKE_TURN in captured, (
                f"the capture must hold the session's saved conversation; got {captured!r}"
            )
            assert MOCK_ANSWER in captured, (
                f"the capture must hold the host's saved model answer; got {captured!r}"
            )

            # Causal order, witnessed: with the first report admitted, a second
            # run's report can name only itself if that admission was accepted
            # and Orchestra recorded the acceptance behind it.
            run_second = _native_dispatch(chat, "Report the second admission.")
            assert run_second != run_first, "each dispatch must be its own run"
            chat.wait(
                f"the second report admitted into {native_id}; reports so far "
                f"{_report_messages(db, native_id)}",
                lambda: len(_report_messages(db, native_id)) >= 2,
                timeout=ADMISSION_TIMEOUT_S,
            )
            admitted = _report_messages(db, native_id)
            assert len(admitted) == 2, f"two reports, no more; got {len(admitted)}"
            assert run_second in admitted[1], (
                f"the second report must name its own run; got {admitted[1]!r}"
            )
            assert run_first not in admitted[1], (
                "the first run left the ready set only through a recorded acceptance; "
                f"the second report still carries it: {admitted[1]!r}"
            )
            second_status = _job_status(state_dir, run_second)
            assert second_status == "failed", (
                f"the second controlled failure must fail its job; got {second_status!r}"
            )
            # The same session-scoped admissions re-read: each report entered by
            # its own admission, and the second payload carries the second run.
            plugin_admissions = _admissions(db, native_id)
            assert len(plugin_admissions) == 2, (
                f"each report may make exactly one admission into the session; "
                f"got {plugin_admissions}"
            )
            assert run_second in plugin_admissions[1][2], (
                f"the second admission payload must carry this run's report; "
                f"got {plugin_admissions[1][2]!r}"
            )

            # The session closes the native way. The host's own finalize is the
            # signal the plugin's cleanup rides on, and the host's own row is
            # where that close is recorded.
            chat.send("/quit")
            exit_code = chat.exit_code(timeout=QUIT_TIMEOUT_S)
            assert exit_code == 0, f"`/quit` must end the session cleanly; got exit {exit_code!r}"
            finalized = _rows(
                db, "SELECT end_reason, ended_at FROM sessions WHERE id = ?", (native_id,)
            )
            assert finalized and finalized[0][0] and finalized[0][1], (
                "the host must finalize its own session row when the session ends; "
                f"got {finalized}"
            )
        finally:
            chat.close()
