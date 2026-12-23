"""One installed-Pi host journey: the installer-placed extension serves a real
native Pi RPC session end to end.

Boundaries:

- Real installer: this bundle's ``plugins/pi/install.py`` places the extension
  into a disposable ``PI_CODING_AGENT_DIR``, and the ``install.json`` record it
  writes — pinning this checkout's root and dedicated interpreter — is what
  decides which core the installed extension may launch. The installed copy,
  never the checkout layout, is what runs.
- Real native Pi parent session: the installed ``pi --mode rpc`` binary, driven
  over its documented RPC stdin/stdout protocol (``get_commands``,
  ``get_state``, ``prompt``, ``get_messages``). No TUI driver here — the
  interactive Tab/footer evidence belongs to its own suite.
- One controlled boundary: the loopback mock model API answers every turn this
  run has, the parent's and the dispatched subagent's alike. Nothing reaches a
  live provider.
- Explicit allowlist launch environments, never the ambient one: no inherited
  user profile, credential, ``PYTHONPATH``, or ``ORCHESTRA_CONFIG`` can reach
  the host, and the host gets a disposable ``HOME`` and agent directory.

Assertions read what the system actually recorded: the host's own discovery
answer (the ``orch`` command is served from the installed copy), the model
request the host actually sent (the mode's tool surface and the configured
orchestrator skill, observed on the wire in both modes), the core's persisted
job rows in the scratch queue, and the report as a real user message of that
same native session — admitted exactly once across a full core backstop cycle.
One dispatch is additionally driven model-natively: a standard streamed
``tool_calls`` reply calls the registered tool, and the core's acknowledgement
returns to the model as a tool result.

Opt-in — with ``ORCHESTRA_PI_INTEGRATION`` unset the fixture skips the test, so
the ordinary suite neither launches Pi nor contacts any network, and a skip is
not passing evidence.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures import pi_environment as pi_environment_fixture
from tests.fixtures.pi_environment import PiEnvironment
from tests.fixtures.pi_mock_model import MOCK_MODEL, MockModelServer

# pytest resolves a fixture by its module attribute name, so the opt-in runtime
# fixture is bound here under the name this module's test requests.
pi_environment = pi_environment_fixture.pi_environment

REPO_ROOT = Path(__file__).resolve().parents[1]

# The bundle's installer is loaded from its bundle path, the same way core's
# install surface loads each bundle's ``install`` module.
INSTALL_PATH = REPO_ROOT / "plugins" / "pi" / "install.py"
_spec = importlib.util.spec_from_file_location("pi_install_installed_host", INSTALL_PATH)
assert _spec is not None and _spec.loader is not None
install = importlib.util.module_from_spec(_spec)
sys.modules["pi_install_installed_host"] = install
_spec.loader.exec_module(install)

# The report header core renders into every delivered report, naming the parent
# session it was produced for.
REPORT_HEADER = "Orchestra report ("
# The roles the journey dispatches, and the configured orchestrator skill whose
# SKILL.md text must show up in the system prompt of the model request.
ROLE = "builder"
VERIFIER_ROLE = "verifier"
PLAIN_ROLE = "plain"
SKILL_NAME = "pi-installed-orchestrator"
SKILL_MARKER = "ORCH-PI-INSTALLED-ORCHESTRATOR-SKILL-MARKER"
BUILDER_CHILD_MARKER = "PI-INSTALLED-BUILDER-CHILD"
VERIFIER_CHILD_MARKER = "PI-INSTALLED-VERIFIER-CHILD"
MARKED_CHILD_TURN = "PI-INSTALLED-MARKED-CHILD-TURN"
NESTED_GOAL = "PI-INSTALLED-NESTED-DISPATCH-MUST-BE-REJECTED"
# Distinctive text per parent turn, so each assertion binds to the request the
# host actually sent for that turn.
TURN_ON = "Reply with one short line. PI-INSTALLED-TURN-MODE-ON"
TURN_OFF = "Reply with one short line again. PI-INSTALLED-TURN-MODE-OFF"
NATIVE_MARKER = "PI-INSTALLED-NATIVE-TOOL-CALL"
# The model tools the installed extension registers; their presence in the
# request is the mode observed at the model boundary.
ORCHESTRA_TOOLS = ("orch_dispatch", "orch_status")

RUN_ID = re.compile(r"Run: ([0-9a-f]{32})")
# The assignment text the native command dispatch carries; distinctive so the
# durable queue row can be read back as this journey's own dispatch.
DISPATCH_GOAL = "Prove the installed Pi return path."

# Bounds. The host starts in seconds once the model is loopback; a dispatched
# subagent boots its own Pi and takes one turn, so the job bound covers a cold
# child; the admission wait only has to outlast delivery plus the drain, and
# the backstop window is one full core active-work cycle (10 s) plus margin.
RPC_TIMEOUT_S = 30.0
ATTACH_TIMEOUT_S = 60.0
TURN_TIMEOUT_S = 180.0
JOB_TIMEOUT_S = 300.0
ADMISSION_TIMEOUT_S = 180.0
BACKSTOP_WINDOW_S = 12.0
EXIT_TIMEOUT_S = 30.0
CLEANUP_GRACE_S = 2.0

TERMINAL = ("succeeded", "failed", "skipped")


# -- scratch Orchestra config --------------------------------------------------


def _config_dir(tmp_path: Path) -> Path:
    """Scratch Orchestra config: the real Pi harness, one role, one orchestrator skill."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", config_dir / "prompts.yaml")
    (config_dir / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nlog_dir: {tmp_path / 'logs'}\n"
        f"default_timeout: {int(JOB_TIMEOUT_S)}\nsoft_timeout: {int(JOB_TIMEOUT_S) - 60}\n"
        "turn_limit: 20\n"
        "concurrency:\n  global: 2\n  per_session: 2\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    # The real Pi harness against the loopback model: the dispatched subagent is
    # a second real Pi session served by the same mock. Nothing is stubbed.
    (config_dir / "harnesses.yaml").write_text(
        "pi:\n"
        "  harness: pi\n"
        "  command:\n"
        "    - pi\n"
        "    - --model\n"
        "    - '{model}'\n"
        "    - --mode\n"
        "    - rpc\n",
        encoding="utf-8",
    )
    (config_dir / "agent-catalog.yaml").write_text(
        f"default_role: {ROLE}\n"
        "model_limits: {}\n"
        "roles:\n"
        "  orchestrator:\n"
        f"    skills: [{SKILL_NAME}]\n"
        f"  {ROLE}:\n"
        "    enabled: true\n"
        "    harness_config: pi\n"
        f'    model: "loop/{MOCK_MODEL}"\n'
        "    env: {}\n"
        "    skills: []\n"
        "    auto_verify: true\n"
        f"    dispatch_hint: Build the assignment. {BUILDER_CHILD_MARKER}\n"
        f"  {VERIFIER_ROLE}:\n"
        "    enabled: internal\n"
        "    harness_config: pi\n"
        f'    model: "loop/{MOCK_MODEL}"\n'
        "    env: {}\n"
        "    skills: []\n"
        "    auto_verify: false\n"
        f"    dispatch_hint: Verify the upstream work. {VERIFIER_CHILD_MARKER}\n"
        f"  {PLAIN_ROLE}:\n"
        "    enabled: true\n"
        "    harness_config: pi\n"
        f'    model: "loop/{MOCK_MODEL}"\n'
        "    env: {}\n"
        "    skills: []\n"
        "    auto_verify: false\n"
        "    dispatch_hint: Answer the assignment directly and concisely.\n",
        encoding="utf-8",
    )
    skill_dir = config_dir / "skills" / SKILL_NAME
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"# Installed Pi orchestrator skill\n\n{SKILL_MARKER}\n", encoding="utf-8"
    )
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "logs").mkdir(exist_ok=True)
    return config_dir


# -- observation helpers -------------------------------------------------------


def _wait(what: str, settled: Callable[[], Any], *, timeout: float) -> Any:
    """Poll ``settled`` until truthy or the bound expires, then fail naming ``what``."""
    deadline = time.monotonic() + timeout
    while True:
        value = settled()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"{what}: not reached within {timeout}s")
        time.sleep(0.25)


def _core_children(parent_session: str) -> list[tuple[int, str]]:
    """The live core processes attached to one native session, (pid, argv) each.

    Matched from ``ps`` in Python rather than through ``pgrep -f --…``: the
    needle begins with a dash, which a getopt-style ``pgrep`` consumes as its own
    option, so a broken needle silently reports "no core" for both attach and
    orphan checks.
    """
    out = subprocess.run(
        ["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True, check=False
    )
    needle = f"--parent-session {parent_session}"
    found: list[tuple[int, str]] = []
    for line in out.stdout.splitlines():
        if needle not in line:
            continue
        pid_text, _, args = line.strip().partition(" ")
        found.append((int(pid_text), args))
    return found


def _rows(db: Path, sql: str, args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Read-only query against the scratch queue the run owns."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _job_rows(state_dir: Path, parent_session: str) -> list[tuple[str, str, str, str]]:
    """Durable (run_id, job_id, role, status) rows this session dispatched."""
    db = state_dir / "queue.db"
    if not db.is_file():
        return []
    return [
        (str(run_id), str(job_id), str(role), str(status))
        for run_id, job_id, role, status in _rows(
            db,
            "SELECT run_id, job_id, role, status FROM jobs WHERE parent_session = ?"
            " ORDER BY created_at",
            (parent_session,),
        )
    ]


def _artifact_entries(state_dir: Path) -> list[str]:
    """Every persisted artifact entry, so a rejected dispatch must add none."""
    root = state_dir / "artifacts"
    if not root.exists():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def _worker_session_ids(sessions_dir: Path) -> set[str]:
    """Native session ids of the real Pi workers launched by this journey."""
    return {
        session_id
        for path in sessions_dir.rglob("*.jsonl")
        if (session_id := path.stem.rsplit("_", 1)[-1]).startswith("orchestra-worker-")
    }


def _job_artifact_tail(state_dir: Path, run_id: str) -> str:
    """The tail of a run's persisted job artifact — the core's own record of the
    outcome and its cause, so a failed assertion names the real reason."""
    directory = state_dir / "artifacts" / run_id
    files = sorted(directory.glob("*.jsonl")) if directory.is_dir() else []
    if not files:
        return f"(no job artifact under {directory})"
    return files[-1].read_text(encoding="utf-8", errors="replace")[-1500:]


def _recorded_core_source(python: Path, home: Path) -> str:
    """Where the interpreter the install record pins resolves ``orchestra``.

    Run with no ambient ``PYTHONPATH`` or ``ORCHESTRA_CONFIG``: this is the
    resolution the installed extension starts from, before its own recorded
    ``PYTHONPATH=<root>/src`` (which names the same tree) is applied.
    """
    out = subprocess.run(
        [str(python), "-c", "import orchestra; print(orchestra.__file__)"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return (out.stdout or out.stderr).strip()


def _profile_fingerprint() -> dict[str, Any]:
    """The user's real Pi agent directory, fingerprinted for the untouched claim."""
    base = Path.home() / ".pi" / "agent"
    fingerprint: dict[str, Any] = {}
    for name in ("settings.json", "models.json", "auth.json"):
        path = base / name
        fingerprint[name] = (
            (path.stat().st_mtime_ns, path.read_bytes().__hash__()) if path.exists() else None
        )
    extensions = base / "extensions"
    fingerprint["extensions"] = (
        sorted((entry.name, entry.stat().st_mtime_ns) for entry in extensions.iterdir())
        if extensions.exists()
        else []
    )
    return fingerprint


def _git_status() -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout


class _Rpc:
    """One Pi RPC host session: line-delimited commands out, correlated replies in.

    Only the documented protocol is used. Every stdout line is kept, so a caller
    can wait on streamed events (``agent_end``) as well as on a reply.
    """

    def __init__(self, proc: subprocess.Popen[str], log: Any) -> None:
        self._proc = proc
        self._log = log
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        stdout = self._proc.stdout
        assert stdout is not None
        for line in stdout:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            with self._lock:
                self._records.append(record)
            self._log.write(json.dumps({"t": time.time(), "rec": record}) + "\n")
            self._log.flush()

    def _since(self, mark: int) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._records[mark:])

    def command(self, name: str, *, timeout: float = RPC_TIMEOUT_S, **extra: Any) -> dict[str, Any]:
        """Send one documented command and return its correlated reply, asserting success."""
        cid = f"{name}-{time.monotonic():.6f}"
        with self._lock:
            mark = len(self._records)
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"id": cid, "type": name, **extra}) + "\n")
        self._proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for record in self._since(mark):
                if (
                    record.get("type") == "response"
                    and record.get("id") == cid
                    and record.get("command") == name
                ):
                    assert record.get("success") is True, f"{name} failed: {record!r}"
                    return record
            time.sleep(0.05)
        raise AssertionError(f"no reply to {name!r} within {timeout}s")

    def prompt(self, message: str, *, command_family: bool = False) -> dict[str, Any]:
        """One host prompt. A ``/orch`` command must come back ``handled`` — the
        extension answered it — while a plain prompt only has to be accepted."""
        reply = self.command("prompt", message=message)
        if command_family:
            disposition = (reply.get("data") or {}).get("disposition")
            assert disposition == "handled", f"the host did not handle the command: {reply!r}"
        return reply

    def event_count(self, event_type: str) -> int:
        with self._lock:
            return sum(1 for record in self._records if record.get("type") == event_type)

    def messages(self) -> list[dict[str, Any]]:
        return (self.command("get_messages").get("data") or {}).get("messages") or []

    def report_messages(self, *, names: tuple[str, ...] = ()) -> list[str]:
        """The report texts this session actually holds as user messages."""
        reports = [
            json.dumps(message)
            for message in self.messages()
            if message.get("role") == "user" and REPORT_HEADER in json.dumps(message)
        ]
        return [text for text in reports if all(name in text for name in names)]


# -- journey -------------------------------------------------------------------


def test_installed_pi_host_dispatches_and_admits_one_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pi_environment: PiEnvironment,
) -> None:
    """The installed extension discovers, serves both modes on the real model
    request, dispatches through the native command and model-native tool call,
    persists durable job outcomes, and admits each report once."""
    env = pi_environment
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    state_dir = tmp_path / "state"
    profile_before = _profile_fingerprint()
    repo_before = _git_status()

    with MockModelServer() as mock:
        # 1) The real installer, into the disposable agent dir. The record it
        #    writes must pin this checkout and its dedicated interpreter: that
        #    is what the installed extension is allowed to launch afterwards.
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
        target = install.install_pi(force=True, source_root=REPO_ROOT)
        record = json.loads((target / "install.json").read_text(encoding="utf-8"))
        assert record["root"] == str(REPO_ROOT), (
            f"the install record must pin this checkout; got {record!r}"
        )
        assert record["python"] == str(env.python), (
            f"the install record must pin this checkout's interpreter; got {record!r}"
        )
        assert (target / "index.ts").is_file(), "the extension itself must be installed"

        # 2) The one controlled model, selected inside the disposable agent dir.
        (agent_dir / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "loop": {
                            "baseUrl": mock.base_url,
                            "api": "openai-completions",
                            "apiKey": "mock-key",
                            "models": [{"id": MOCK_MODEL}],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        # 3) The real Pi RPC host on an allowlist environment: a disposable HOME
        #    and agent dir, this run's scratch config and session dir, and
        #    nothing inherited — no ambient profile, credential, PYTHONPATH, or
        #    ORCHESTRA_CONFIG reaches it.
        config_dir = _config_dir(tmp_path)
        pi_env = {
            "PATH": os.pathsep.join([str(env.pi_bin.parent), str(env.node_bin.parent), "/usr/bin", "/bin"]),
            "HOME": str(env.home),
            "TERM": "xterm",
            "PYTHONDONTWRITEBYTECODE": "1",
            "ORCHESTRA_CONFIG": str(config_dir),
            "PI_CODING_AGENT_DIR": str(agent_dir),
            "PI_CODING_AGENT_SESSION_DIR": str(sessions_dir),
        }
        stderr_log = (tmp_path / "pi-stderr.log").open("w", encoding="utf-8")
        rpc_log = (tmp_path / "rpc.jsonl").open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [str(env.pi_bin), "--agent-dir", str(agent_dir), "--model", f"loop/{MOCK_MODEL}",
             "--mode", "rpc"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_log,
            text=True,
            env=pi_env,
            cwd=str(workdir),
            start_new_session=True,
        )
        rpc = _Rpc(proc, rpc_log)
        try:
            # -- discovery: the host serves /orch from the installed copy ------
            commands = (rpc.command("get_commands", timeout=ATTACH_TIMEOUT_S).get("data") or {}).get(
                "commands"
            ) or []
            served = [command for command in commands if command.get("name") == "orch"]
            assert len(served) == 1, f"the installed extension must serve /orch; got {commands!r}"
            served_path = str((served[0].get("sourceInfo") or {}).get("path", ""))
            assert served_path.startswith(str(target)), (
                f"/orch must be served by the installer-placed copy under {target}; got {served_path}"
            )

            native_id = str((rpc.command("get_state").get("data") or {}).get("sessionId"))
            assert native_id, "the host must report its native session id"
            parent_session = f"pi:{native_id}"

            # -- the installed copy launches a real core for this session -------
            # The launch is observed as the core's own module invocation bound to
            # this native session. Which checkout that core imports is pinned by
            # the record assertion above plus the interpreter resolution below:
            # ``ps`` reports the resolved interpreter binary, not the recorded
            # ``argv[0]`` the extension exec'd, so the path itself is not the proof.
            children = _wait(
                "the installed extension to launch its core for the session",
                lambda: _core_children(parent_session),
                timeout=ATTACH_TIMEOUT_S,
            )
            assert any("-m orchestra __session" in args for _, args in children), (
                f"the attachment must be a real core ``__session`` process; got {children!r}"
            )
            resolved = _recorded_core_source(env.python, env.home)
            assert resolved.startswith(str(REPO_ROOT / "src")), (
                f"the interpreter the record pins must resolve this checkout's core; "
                f"it resolves {resolved!r}"
            )

            # -- mode + skill, observed on the model request the host sent -----
            rpc.prompt(TURN_ON)
            turn_on = _wait(
                "the host to send the mode-on turn to the model",
                lambda: _request_containing(mock, TURN_ON),
                timeout=TURN_TIMEOUT_S,
            )
            assert all(tool in turn_on["tools"] for tool in ORCHESTRA_TOOLS), (
                f"mode on must expose the Orchestra tools to the model; got {turn_on['tools']}"
            )
            assert SKILL_MARKER in _system_text(turn_on), (
                "the configured orchestrator skill must ride in the system prompt of the "
                "actual model request"
            )

            rpc.prompt("/orch off", command_family=True)
            rpc.prompt(TURN_OFF)
            turn_off = _wait(
                "the host to send the mode-off turn to the model",
                lambda: _request_containing(mock, TURN_OFF),
                timeout=TURN_TIMEOUT_S,
            )
            assert not any(tool in turn_off["tools"] for tool in ORCHESTRA_TOOLS), (
                f"mode off must withdraw the Orchestra tools from the model request; "
                f"got {turn_off['tools']}"
            )
            assert SKILL_MARKER not in _system_text(turn_off), (
                "mode off must inject no orchestrator instructions into the model request"
            )

            rpc.prompt("/orch on", command_family=True)
            _wait(
                "the core to re-attach to the session after `/orch on`",
                lambda: _core_children(parent_session),
                timeout=ATTACH_TIMEOUT_S,
            )

            # -- native dispatch through the command family, durable outcome ----
            rpc.prompt(
                f"/orch do --role {ROLE} --task-label installed-pi {DISPATCH_GOAL}",
                command_family=True,
            )
            rows = _wait(
                "the dispatched builder job to be persisted in the core's queue",
                lambda: [row for row in _job_rows(state_dir, parent_session) if row[2] == ROLE],
                timeout=JOB_TIMEOUT_S,
            )
            run_first = rows[0][0]

            def first_run_terminal() -> list[tuple[str, str, str, str]] | None:
                current = [row for row in _job_rows(state_dir, parent_session) if row[0] == run_first]
                if len(current) == 2 and all(row[3] in TERMINAL for row in current):
                    return current
                return None

            terminal_first = _wait(
                f"builder and automatic verifier of run {run_first} to reach terminal statuses; "
                f"artifact: {_job_artifact_tail(state_dir, run_first)}",
                first_run_terminal,
                timeout=JOB_TIMEOUT_S,
            )
            assert {row[2]: row[3] for row in terminal_first} == {
                ROLE: "succeeded",
                VERIFIER_ROLE: "succeeded",
            }, (
                f"builder and verifier must both persist 'succeeded'; got {terminal_first!r}; "
                f"persisted artifact: {_job_artifact_tail(state_dir, run_first)}"
            )

            # Both real children must have the marked-child model surface. The
            # role-specific hints identify their requests without inspecting Pi internals.
            for marker in (BUILDER_CHILD_MARKER, VERIFIER_CHILD_MARKER):
                child_request = _wait(
                    f"the real child request carrying {marker}",
                    lambda marker=marker: _request_containing(mock, marker),  # type: ignore[misc]
                    timeout=TURN_TIMEOUT_S,
                )
                assert not any(tool in child_request["tools"] for tool in ORCHESTRA_TOOLS), (
                    f"marked child must not expose Orchestra tools; got {child_request['tools']}"
                )

            def child_sessions() -> set[str] | None:
                ids = _worker_session_ids(sessions_dir)
                return ids if len(ids) >= 2 else None

            child_ids = _wait(
                "builder and verifier native child sessions",
                child_sessions,
                timeout=TURN_TIMEOUT_S,
            )
            for child_id in child_ids:
                assert not _core_children(f"pi:{child_id}"), (
                    f"marked child {child_id} must not start a parent core connection"
                )

            # -- the automatic return: admitted once into the originating session
            admitted = _wait(
                f"the first report admitted into {parent_session}",
                rpc.report_messages,
                timeout=ADMISSION_TIMEOUT_S,
            )
            assert len(admitted) == 1, f"exactly one report may be admitted; got {admitted!r}"
            assert parent_session in admitted[0] and run_first in admitted[0], (
                f"the report must name its originating session and run; got {admitted[0]!r}"
            )
            assert f"#1 {ROLE} [succeeded]" in admitted[0], admitted[0]
            assert f"#2 {VERIFIER_ROLE} [succeeded]" in admitted[0], admitted[0]
            time.sleep(BACKSTOP_WINDOW_S)
            assert len(rpc.report_messages()) == 1, (
                "the report must be admitted once: a repeat inside one backstop cycle means "
                f"the receipt was not settled; reports: {rpc.report_messages()!r}"
            )

            # -- model-native dispatch through a streamed tool call ------------
            mock.arm_tool_call(
                marker=NATIVE_MARKER,
                tool="orch_dispatch",
                arguments={"goal": f"{NATIVE_MARKER} native dispatch proof", "role": PLAIN_ROLE},
            )
            rpc.prompt(f"Dispatch this assignment with your orch_dispatch tool. {NATIVE_MARKER}")
            ack = _wait(
                "the core's dispatch acknowledgement to return to the model as a tool result",
                lambda: _tool_result_ack(mock),
                timeout=TURN_TIMEOUT_S,
            )
            ack_match = RUN_ID.search(ack)
            assert ack_match, f"the tool result must carry the core ack; got {ack!r}"
            run_second = ack_match.group(1)
            assert run_second != run_first, "the model-native dispatch must be its own run"
            status_second = _wait(
                f"the model-native job of run {run_second} to reach a terminal status; "
                f"artifact: {_job_artifact_tail(state_dir, run_second)}",
                lambda: next(
                    (
                        row[3]
                        for row in _job_rows(state_dir, parent_session)
                        if row[0] == run_second and row[3] in TERMINAL
                    ),
                    None,
                ),
                timeout=JOB_TIMEOUT_S,
            )
            assert status_second == "succeeded", (
                f"the model-native job must persist 'succeeded'; got {status_second!r}; "
                f"persisted artifact: {_job_artifact_tail(state_dir, run_second)}"
            )
            admitted_second = _wait(
                f"the second report admitted into {parent_session}",
                lambda: rpc.report_messages(names=(run_second,)),
                timeout=ADMISSION_TIMEOUT_S,
            )
            assert len(rpc.report_messages()) == 2, (
                f"two dispatched runs, two reports; got {rpc.report_messages()!r}"
            )
            assert len(rpc.report_messages(names=(run_first,))) == 1, (
                "the first run keeps exactly one admitted report"
            )
            assert len(admitted_second) == 1 and run_first not in admitted_second[0], (
                "the second report may name only its own run — the first left the ready set "
                f"through its recorded admission; got {admitted_second!r}"
            )
            time.sleep(BACKSTOP_WINDOW_S)
            assert len(rpc.report_messages()) == 2, (
                "no report may be admitted twice inside a backstop cycle; got "
                f"{rpc.report_messages()!r}"
            )

            # -- orderly exit: no core child may outlive the native session ----
            assert proc.stdin is not None
            proc.stdin.close()
            exit_deadline = time.monotonic() + EXIT_TIMEOUT_S
            while proc.poll() is None and time.monotonic() < exit_deadline:
                time.sleep(0.25)
            assert proc.poll() == 0, (
                f"the host must exit cleanly after its stdin closes; got {proc.poll()!r}"
            )
            time.sleep(CLEANUP_GRACE_S)
            assert not _core_children(parent_session), (
                f"no core process may outlive the session; still live: "
                f"{_core_children(parent_session)}"
            )

            # The worker applies this same marker to every dispatched child.
            # Drive a marked native host as well so its command surface and the
            # independent core rejection are directly observable.
            _exercise_marked_child(
                env,
                pi_env,
                agent_dir=agent_dir,
                workdir=workdir,
                state_dir=state_dir,
                mock=mock,
            )
        finally:
            # What the host actually sent to the model is the evidence for the
            # mode/skill and model-native-dispatch claims; keep it on disk so a
            # green run can be re-read without launching Pi again.
            (tmp_path / "model-requests.json").write_text(
                json.dumps(mock.requests(), indent=1), encoding="utf-8"
            )
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=CLEANUP_GRACE_S + 1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            stderr_log.close()
            rpc_log.close()

    # Isolation: the user's real Pi agent directory and this checkout are exactly
    # as found.
    assert _profile_fingerprint() == profile_before, (
        "the run must not touch the user's Pi profile at ~/.pi/agent"
    )
    assert _git_status() == repo_before, "the run must not modify this checkout"


# -- request evidence helpers --------------------------------------------------


def _request_containing(mock: MockModelServer, marker: str) -> dict[str, Any] | None:
    """The recorded model request that carries ``marker`` in a message."""
    for entry in mock.requests():
        if entry.get("method") != "POST":
            continue
        if any(marker in str(message.get("text", "")) for message in entry.get("messages", [])):
            return entry
    return None


def _system_text(entry: dict[str, Any]) -> str:
    """The system-prompt text of one recorded request."""
    return "\n".join(
        str(message.get("text", ""))
        for message in entry.get("messages", [])
        if message.get("role") == "system"
    )


def _tool_result_ack(mock: MockModelServer) -> str | None:
    """The dispatch acknowledgement the model received back as a tool result.

    Only a non-user message can carry it: the automatic return is a user
    message, and its header reads ``Runs:``, which this pattern does not match.
    """
    for entry in mock.requests():
        for message in entry.get("messages", []):
            text = str(message.get("text", ""))
            if RUN_ID.search(text) and message.get("role") != "user":
                return text
    return None


# -- marked-child isolation and independent core rejection -------------------


def _exercise_marked_child(
    env: PiEnvironment,
    pi_env: dict[str, str],
    *,
    agent_dir: Path,
    workdir: Path,
    state_dir: Path,
    mock: MockModelServer,
) -> None:
    """Exercise the installed extension with the worker's reserved child marker.

    The real dispatched children above prove marker propagation at the model
    and process boundaries. This native host makes the command surface directly
    observable, then invokes the real core dispatch entry with the same marker
    to prove that nested submission fails closed without persistent work.
    """
    marked_env = dict(pi_env)
    marked_env["ORCHESTRA_DISPATCH_BUDGET"] = "1"
    stderr_log = (workdir / "marked-pi-stderr.log").open("w", encoding="utf-8")
    rpc_log = (workdir / "marked-rpc.jsonl").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            str(env.pi_bin),
            "--agent-dir",
            str(agent_dir),
            "--model",
            f"loop/{MOCK_MODEL}",
            "--mode",
            "rpc",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_log,
        text=True,
        env=marked_env,
        cwd=str(workdir),
        start_new_session=True,
    )
    marked_rpc = _Rpc(proc, rpc_log)
    try:
        native_id = str(
            (marked_rpc.command("get_state").get("data") or {}).get("sessionId")
        )
        assert native_id, "the marked host must report its native session id"
        marked_parent = f"pi:{native_id}"

        # An unregistered /orch is model input, not a handled Orchestra command.
        reply = marked_rpc.prompt(
            f"/orch do --role {ROLE} --task-label nested {NESTED_GOAL} {MARKED_CHILD_TURN}"
        )
        assert (reply.get("data") or {}).get("disposition") != "handled", (
            f"the marked child must not handle /orch: {reply!r}"
        )
        child_request = _wait(
            "the marked child model request",
            lambda: _request_containing(mock, MARKED_CHILD_TURN),
            timeout=TURN_TIMEOUT_S,
        )
        assert not any(tool in child_request["tools"] for tool in ORCHESTRA_TOOLS), (
            f"the marked child must not expose Orchestra tools; got {child_request['tools']}"
        )
        commands = (
            (marked_rpc.command("get_commands").get("data") or {}).get("commands")
        ) or []
        assert not any(command.get("name") == "orch" for command in commands), (
            f"the marked child must not expose /orch; got {commands!r}"
        )
        time.sleep(CLEANUP_GRACE_S)
        assert not _core_children(marked_parent), (
            f"the marked child must not start a parent core connection: "
            f"{_core_children(marked_parent)!r}"
        )

        before_artifacts = _artifact_entries(state_dir)
        core_env = dict(marked_env)
        core_env["PYTHONPATH"] = str(REPO_ROOT / "src")
        rejected = subprocess.run(
            [
                str(env.python),
                "-m",
                "orchestra",
                "dispatch",
                "--session-id",
                marked_parent,
                "--goal",
                NESTED_GOAL,
                "--role",
                ROLE,
            ],
            input="",
            capture_output=True,
            text=True,
            env=core_env,
            cwd=str(workdir),
            timeout=RPC_TIMEOUT_S,
            check=False,
        )
        assert rejected.returncode != 0, rejected
        assert "ORCHESTRA_DISPATCH_BUDGET" in rejected.stderr, rejected.stderr
        assert "nested dispatch is disabled" in rejected.stderr, rejected.stderr
        assert "run_id" not in rejected.stdout, rejected.stdout
        assert _job_rows(state_dir, marked_parent) == [], (
            "the rejected nested dispatch persisted a job"
        )
        assert _artifact_entries(state_dir) == before_artifacts, (
            "the rejected nested dispatch persisted an artifact"
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=CLEANUP_GRACE_S + 1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=CLEANUP_GRACE_S + 1.0)
        stderr_log.close()
        rpc_log.close()
