"""Tests for the Hermes harness plugin: the single owned-worker transport.

The transport under test is the harness command and the interpreter it resolves
to: the command is Hermes's own portable name, the interpreter comes from Hermes's
install record, and the harness appends the absolute path of its sibling
``agent_worker.py``, so the launch is ``[<installed interpreter>, <agent_worker.py>]``.
Nothing prepares, syncs or repairs a Hermes installation on the way: the
interpreter runs the installed runtime exactly as it is, and one that cannot
start or cannot import Hermes fails with its own real cause. Two controlled
boundaries are used, and nothing between them is mocked:

* a recording ``subprocess`` stand-in for the launch decisions (which command a
  plan produces, and what is refused before any child exists), and
* the plain test interpreter plus a fake of the installed ``run_agent`` module
  on the child's ``PYTHONPATH``, implementing only the surface the worker uses
  (``AIAgent`` construction, ``run_conversation``, ``steer``, ``interrupt``), for
  the journeys through config-shaped plans, the harness launch, the pipe
  payload, the real ``agent_worker.py`` framing and the real ``Outcome``.

Hermes's install record is the only source of the worker's interpreter, so the
whole suite runs against a staged record (``hermes_runtime``) in a test home
rather than a machine's real installation: the resolution the shipped
configuration drives is the resolution under test.

Expectations are the transport's contract, not editable wording: the budget
guidance and the stop message are asserted as "the configured guidance reached
the native steer" / "a stop was requested with the hard-cancel ABI", never as
pinned strings. Every native call the child made lands in a receipt file, so
argv-vs-data, the skill text's destination, the selected profile home and
control ordering are read from what the child actually saw.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import pytest

from orchestra.dispatch_guard import ORCHESTRA_DISPATCH_BUDGET_ENV
from orchestra.harness import AgentPlan, Budgets, CommandJob, HarnessError, Outcome
from orchestra.terminate import launch_start_time
from tests.fixtures.hermes_environment import stage_hermes_runtime

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Same loading seam as the entrypoint suite: the bundle is loaded from its
# directory instead of through discovery (bundle registration is a later slice).
_hermes_worker = _load("hermes_worker_under_test", _REPO_ROOT / "plugins" / "hermes" / "worker.py")
HermesHarness = _hermes_worker.HermesHarness
worker_session_id = _hermes_worker.worker_session_id
_worker_argv = _hermes_worker._worker_argv
_runtime_interpreter = _hermes_worker._runtime_interpreter
_worker_payload = _hermes_worker._worker_payload
ENTRYPOINT = _REPO_ROOT / "plugins" / "hermes" / "agent_worker.py"

BUDGET_PROMPT = "BUDGET WRAP-UP GUIDANCE FOR THE HERMES WORKER"
SKILL_A = "SKILL ALPHA FULL TEXT"
SKILL_B = "SKILL BETA FULL TEXT"
# The model a child process would start on by itself, so the planned model in
# the payload is provably the plan's choice and not an inherited default.
CHILD_DEFAULT_MODEL = "child-start-model"
# The command every plan here carries: Hermes's own name, exactly what the shipped
# harnesses.yaml configures, so each plan runs the resolution the shipped entry
# drives (staged by ``hermes_runtime``).
HERMES_COMMAND = ("hermes",)

FAKE_RUN_AGENT = '''"""Fake of the installed Hermes ``run_agent`` — the child-side stub.

Implements only what the worker entrypoint uses: ``AIAgent(model=, session_id=,
ephemeral_system_prompt=, quiet_mode=, step_callback=, persistence=)``,
``run_conversation``, ``steer`` and ``interrupt``. ``HERMES_FAKE_MODE`` picks the
turn shape, and every native call lands in ``HERMES_FAKE_RECEIPT``. It also
prints to stdout the way the native stack does, so a worker that let that
chatter onto the protocol channel is caught.
"""

import json
import os
import sys
import threading

receipt_path = os.environ.get("HERMES_FAKE_RECEIPT", "")
mode = os.environ.get("HERMES_FAKE_MODE", "happy")

# Native import chatter: printed when the worker builds its agent, i.e. inside
# the worker's own stdout-ownership window.
print("NATIVE-CHATTER module-import")


def note(entry):
    if not receipt_path:
        return
    with open(receipt_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


note({"kind": "launch", "argv": sys.argv,
      "profile_model_env": os.environ.get("HERMES_INFERENCE_MODEL"),
      "hermes_home": os.environ.get("HERMES_HOME"),
      "native_turn_cap": os.environ.get("HERMES_TUI_MAX_TURNS"),
      "dispatch_mark": os.environ.get("ORCHESTRA_DISPATCH_BUDGET")})


class AIAgent:
    def __init__(self, *, model="", session_id=None, ephemeral_system_prompt=None,
                 quiet_mode=False, step_callback=None, persistence=None, **extra):
        note({"kind": "agent", "model": model, "requested_session_id": session_id,
              "system_prompt": ephemeral_system_prompt, "quiet_mode": quiet_mode,
              "step_callback": step_callback is not None,
              "persistence": None if persistence is None else {
                  "read_only": persistence.read_only,
                  "closed": persistence.closed},
              "extra": sorted(extra)})
        print("NATIVE-CHATTER agent-constructed")
        if mode == "build_fail":
            raise RuntimeError("stub provider unavailable")
        self.model = model
        # The native layer answers with its OWN id for a requested session, so
        # a worker that reports what it asked for instead would be caught here.
        self.session_id = (session_id or "anonymous") + "/native"
        self._step = step_callback
        self._steered = threading.Event()
        self._stopped = threading.Event()

    def steer(self, text, **kwargs):
        queued = mode != "steer_refused" and bool(text and text.strip())
        note({"kind": "steer", "text": text, "queued": queued})
        # An attempt arrived, whatever the native answer was: the modes that
        # hold their turn open until one does must not hang on a refusal.
        self._steered.set()
        return queued

    def interrupt(self, message=None, *, hard_cancel=False, **kwargs):
        note({"kind": "interrupt", "message": message, "hard_cancel": hard_cancel})
        self._stopped.set()
        return True

    def run_conversation(self, user_message, **kwargs):
        note({"kind": "turn", "prompt": user_message})
        print("NATIVE-CHATTER turn-status")
        if mode == "exit_early":
            sys.stdout.flush()
            os._exit(3)
        if self._step is not None:
            # The native per-iteration hook: one call per provider call.
            for calls in (1, 2, 3, 4):
                self._step(calls, {"tool": "none"})
        if mode == "interrupt_turn":
            self._stopped.wait(timeout=20)
            return {"completed": False, "interrupted": True, "api_calls": 2,
                    "final_response": "partial work preserved"}
        if mode in ("steer_wrap", "usage_steer", "steer_refused"):
            self._steered.wait(timeout=20)
            if mode == "steer_refused":
                # The steer was refused and the turn finished on its own.
                return {"completed": True, "interrupted": False, "api_calls": 2,
                        "final_response": "natural completion"}
            text = "wrapped up handoff" if mode == "steer_wrap" else "wrapped up at the turn limit"
            return {"completed": True, "interrupted": False, "api_calls": 4,
                    "final_response": text}
        if mode == "turn_error":
            return {"completed": False, "interrupted": False, "api_calls": 1,
                    "final_response": "stub turn failed", "error": "stub turn error",
                    "turn_exit_reason": "provider_error"}
        return {"completed": True, "interrupted": False, "api_calls": 2,
                "final_response": "worker ok"}
'''

FAKE_INTERRUPT_COMPAT = '''"""Fake of Hermes's stop-producer helper, preferring the hard-cancel ABI."""


def request_hard_interrupt(agent, message=None, *, tool_reason=None):
    return bool(agent.interrupt(message, hard_cancel=True))
'''

FAKE_PERSISTENCE_ASSEMBLY = '''"""Fake of the installed Hermes store assembly (``persistence_assembly``, v1.0.3).

``profile_scope()`` answers the CURRENT home, and ``open_persistence`` hands out
a WRITABLE handle that records its own open and close. That is all a worker
needs, and it is enough to catch a worker that never opened a writer, opened a
read-only reader, resolved a scope for some other profile or home, handed the
handle over after closing it, or left it open past the turn.
"""

import json
import os

receipt_path = os.environ.get("HERMES_FAKE_RECEIPT", "")
mode = os.environ.get("HERMES_FAKE_MODE", "happy")


def note(entry):
    if not receipt_path:
        return
    with open(receipt_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


class Scope:
    """The scope of the home this process runs as (``profile_dir`` omitted: no
    store file is ever named by the caller)."""

    name = "default"


class Handle:
    """A writer handle: ``read_only`` False, and ``close`` is recorded."""

    read_only = False

    def __init__(self, *, eager):
        self.closed = False
        note({"kind": "store_open", "eager": eager, "read_only": self.read_only})

    def close(self):
        self.closed = True
        note({"kind": "store_close"})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def profile_scope(profile=None, *, home=None):
    note({"kind": "store_scope",
          "profile": profile, "home": None if home is None else str(home)})
    return Scope()


def open_persistence(scope, *, eager=False):
    if mode == "store_unavailable":
        raise RuntimeError("stub store cannot open")
    return Handle(eager=eager)
'''


@dataclass(frozen=True)
class _StagedRuntime:
    """A staged Hermes installation: the user home holding its record, and the
    interpreter that record names."""

    home: Path
    interpreter: Path


@pytest.fixture(autouse=True)
def hermes_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _StagedRuntime:
    """The installed Hermes runtime every launch here resolves to.

    The install record is the transport's only source for the interpreter, so a
    test home is staged with one record naming a runtime environment whose
    ``bin/python3`` is this suite's own Python. Launches therefore go through the
    real resolution, and the child gets the fake installed Hermes from
    ``PYTHONPATH`` exactly as the real launch gets the real runtime from its own
    interpreter.
    """
    home = tmp_path / "hermes-user-home"
    environment = tmp_path / "hermes-runtime-env"
    (environment / "bin").mkdir(parents=True)
    (environment / "bin" / "python3").symlink_to(Path(sys.executable))
    interpreter = stage_hermes_runtime(
        home, install_id="install-one", environment=environment
    )
    monkeypatch.setenv("HOME", str(home))
    return _StagedRuntime(home=home, interpreter=interpreter)


@pytest.fixture()
def fake_hermes(tmp_path: Path) -> Path:
    """Directory holding the fake installed-Hermes modules the worker imports."""
    root = tmp_path / "hermes-install"
    (root / "agent").mkdir(parents=True)
    (root / "run_agent.py").write_text(FAKE_RUN_AGENT, encoding="utf-8")
    (root / "persistence_assembly.py").write_text(
        FAKE_PERSISTENCE_ASSEMBLY, encoding="utf-8"
    )
    (root / "agent" / "__init__.py").write_text("", encoding="utf-8")
    (root / "agent" / "interrupt_compat.py").write_text(
        FAKE_INTERRUPT_COMPAT, encoding="utf-8"
    )
    return root


@pytest.fixture()
def receipt(tmp_path: Path) -> Path:
    return tmp_path / "receipt.jsonl"


@pytest.fixture()
def profile_home(tmp_path: Path) -> Path:
    """A prepared Hermes profile home — the thing that makes a job launchable."""
    home = tmp_path / "hermes-profile"
    home.mkdir()
    return home


class _GuardedSubprocess:
    """A ``subprocess`` stand-in that records launches and reports failure.

    ``Popen`` records what would have been launched, then fails the way an
    unstartable child does (``OSError``), which the harness turns into a launch
    fault naming the real cause. So a test reads the exact launch a plan
    produced, and a refusal that recorded nothing is proof no child existed.
    """

    PIPE = subprocess.PIPE

    def __init__(self) -> None:
        self.attempts: list[tuple[list[str], dict[str, Any]]] = []

    def Popen(self, argv: list[str], **kwargs: Any) -> Any:  # stand-in for subprocess.Popen
        self.attempts.append((list(argv), kwargs))
        raise OSError("guarded launch: this test never starts a child")

    def _one(self) -> tuple[list[str], dict[str, Any]]:
        assert len(self.attempts) == 1, f"want exactly one launch: {self.attempts!r}"
        return self.attempts[0]

    @property
    def argv(self) -> list[str]:
        return self._one()[0]

    @property
    def env(self) -> dict[str, str]:
        return cast(dict[str, str], self._one()[1]["env"])


@pytest.fixture()
def launches(monkeypatch: pytest.MonkeyPatch) -> _GuardedSubprocess:
    """Replace the launch primitive so no test can start a real child."""
    guard = _GuardedSubprocess()
    monkeypatch.setattr(_hermes_worker, "subprocess", guard)
    return guard


def _plan(profile_home: Path, fake_hermes: Path, receipt: Path,
          mode: str = "happy", **env: str) -> AgentPlan:
    """A worker-transport plan: the portable Hermes command and a selected
    profile.

    ``HERMES_HOME`` is named explicitly on every journey plan: the harness
    refuses a job with no profile, so a plan that forgot it would prove nothing
    about the transport it is here to exercise.
    """
    return AgentPlan(
        command=HERMES_COMMAND,
        model="m1",
        env={
            "PYTHONPATH": str(fake_hermes),
            "HERMES_FAKE_RECEIPT": str(receipt),
            "HERMES_FAKE_MODE": mode,
            "HERMES_HOME": str(profile_home),
            **env,
        },
    )


def _harness(profile_home: Path, fake_hermes: Path, receipt: Path,
             mode: str = "happy", **env: str) -> Any:
    return HermesHarness(
        {"j1": _plan(profile_home, fake_hermes, receipt, mode, **env)},
        BUDGET_PROMPT,
    )


def _entries(receipt: Path) -> list[dict[str, Any]]:
    if not receipt.exists():
        return []
    return [json.loads(line) for line in
            receipt.read_text(encoding="utf-8").splitlines() if line.strip()]


def _kinds(receipt: Path) -> list[str]:
    return [e["kind"] for e in _entries(receipt)]


def _wait_for_kind(receipt: Path, kind: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if kind in _kinds(receipt):
            return
        time.sleep(0.05)
    pytest.fail(f"fake hermes never recorded {kind!r}")


# --------------------------------------------------------------------------
# Launch decisions: what a plan becomes, and what is refused before a child.
# --------------------------------------------------------------------------


def _launch_fault(harness: Any, job_plan: AgentPlan | None = None) -> HarnessError:
    """Execute one job against the guarded launch and return the raised fault."""
    with pytest.raises(HarnessError, match="hermes worker for job 'j1'") as raised:
        harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    return raised.value


def test_launch_is_the_resolved_interpreter_with_the_owned_worker_appended(
    launches: _GuardedSubprocess, profile_home: Path, hermes_runtime: _StagedRuntime,
    monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    harness = HermesHarness(
        {"j1": AgentPlan(command=HERMES_COMMAND, model="m1")}, BUDGET_PROMPT
    )
    _launch_fault(harness)
    # The Hermes token became the interpreter Hermes's record names, and exactly
    # one token was appended: this harness's own worker path, absolute so the
    # launch ignores the caller's cwd. Nothing about the job rides along.
    assert launches.argv == [str(hermes_runtime.interpreter), str(ENTRYPOINT)]
    assert Path(launches.argv[-1]).is_absolute()
    assert Path(launches.argv[-1]).name == "agent_worker.py"
    # The child is its own process group leader with framed pipes: the hard-stop
    # cleanup ends the group, and stdout is the frame channel.
    kwargs = launches._one()[1]
    assert kwargs["start_new_session"] is True
    assert kwargs["text"] is True
    assert (kwargs["stdin"], kwargs["stdout"], kwargs["stderr"]) == (
        subprocess.PIPE, subprocess.PIPE, subprocess.PIPE,
    )


def test_child_env_carries_the_selected_profile_and_the_dispatch_mark(
    launches: _GuardedSubprocess, profile_home: Path
) -> None:
    # Hermes resolves the provider, the model default and the session store from
    # HERMES_HOME, so the profile named in the plan's own env must reach the
    # child intact, and the child must carry the subagent mark like every launch.
    plan = AgentPlan(command=HERMES_COMMAND, model="m1",
                     env={"HERMES_HOME": str(profile_home)})
    _launch_fault(HermesHarness({"j1": plan}, BUDGET_PROMPT))
    assert launches.env["HERMES_HOME"] == str(profile_home)
    assert launches.env[ORCHESTRA_DISPATCH_BUDGET_ENV] == "1"


def test_no_profile_home_refuses_the_job_before_any_child(
    launches: _GuardedSubprocess, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The platform default belongs to whoever dispatches, never to this job, so
    # a job with no profile selected is refused here: no argv, no Popen, and the
    # fault says why.
    monkeypatch.delenv("HERMES_HOME", raising=False)
    plan = AgentPlan(command=HERMES_COMMAND, model="m1")
    with pytest.raises(HarnessError, match="without a Hermes profile") as raised:
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert "HERMES_HOME is not set" in str(raised.value)
    assert launches.attempts == []


def test_profile_home_must_be_a_directory(
    launches: _GuardedSubprocess, tmp_path: Path
) -> None:
    # A named-but-unusable home is the same fault: no profile resolves from it,
    # so the job is refused instead of running against a guessed one.
    missing = tmp_path / "absent-profile"
    plan = AgentPlan(command=HERMES_COMMAND, model="m1",
                     env={"HERMES_HOME": str(missing)})
    with pytest.raises(HarnessError, match="is not a directory"):
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert launches.attempts == []


def test_blank_profile_home_is_refused_like_an_absent_one(
    launches: _GuardedSubprocess, profile_home: Path
) -> None:
    # A plan may clear the selection; whitespace is not a profile.
    plan = AgentPlan(command=HERMES_COMMAND, model="m1",
                     env={"HERMES_HOME": "   "})
    with pytest.raises(HarnessError, match="without a Hermes profile"):
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert launches.attempts == []


def test_a_command_that_names_no_interpreter_is_refused(
    launches: _GuardedSubprocess,
) -> None:
    # One token, and that token names the interpreter. A command carrying a program
    # of its own is a routing fault: refused by name, never handed the worker path,
    # and nothing is attempted. Hermes's development runner and its TUI entry
    # module are such entries — each execs a command of its own (and the runner
    # prepares a development environment first), so appending the worker to either
    # would never run the worker on the installed runtime as it is.
    for command in (("hermes", "--run-module", "tui_gateway.entry"),
                    ("/opt/hermes/scripts/run-in-hermes-env", "python3"),
                    ("bash",), ("",), ()):
        with pytest.raises(HarnessError, match="command token"):
            _worker_argv(command)
    assert launches.attempts == []


def test_the_hermes_token_resolves_the_recorded_interpreter(
    hermes_runtime: _StagedRuntime,
) -> None:
    # Hermes's name becomes the interpreter Hermes's install record names, and the
    # worker path appended is absolute so the launch ignores the caller's cwd.
    argv = _worker_argv(HERMES_COMMAND)
    assert argv == [str(hermes_runtime.interpreter), str(ENTRYPOINT)]
    assert Path(argv[-1]).is_absolute()
    assert Path(argv[-1]).name == "agent_worker.py"


def test_an_explicit_interpreter_path_is_used_as_configured(
    tmp_path: Path,
) -> None:
    # Somebody may name an interpreter directly instead of asking for Hermes's
    # recorded runtime; the path is then used exactly as configured, with only the
    # worker entrypoint appended.
    configured = tmp_path / "my-runtime" / "bin" / "python3"
    assert _worker_argv((str(configured),)) == [str(configured), str(ENTRYPOINT)]


def test_a_command_with_anything_beside_the_token_is_refused_before_launch(
    launches: _GuardedSubprocess, fake_hermes: Path, receipt: Path,
    profile_home: Path,
) -> None:
    # The token is the whole command, so an entry that puts anything else beside it
    # (a runner, or interpreter options ahead of the worker) is refused by name,
    # and execute() refuses it before any child exists.
    plan = replace(_plan(profile_home, fake_hermes, receipt),
                   command=(*HERMES_COMMAND, "-u"))
    with pytest.raises(HarnessError, match="command token"):
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert not receipt.exists()
    assert launches.attempts == []


# --------------------------------------------------------------------------
# Interpreter resolution: Hermes's install record behind Hermes's own name.
# --------------------------------------------------------------------------


def test_a_recorded_interpreter_that_is_absent_is_refused_by_name(
    launches: _GuardedSubprocess, hermes_runtime: _StagedRuntime, tmp_path: Path,
    profile_home: Path,
) -> None:
    # The record names the runtime environment, so an environment whose
    # interpreter is not there is reported with its own missing path as the cause:
    # no repair, no second location searched, and no child.
    gone = tmp_path / "removed-runtime-env"
    stage_hermes_runtime(hermes_runtime.home, install_id="install-one", environment=gone)
    plan = _plan(profile_home, tmp_path / "no-hermes", tmp_path / "receipt.jsonl")
    with pytest.raises(HarnessError, match="not a file") as raised:
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert str(gone / "bin" / "python3") in str(raised.value)
    assert launches.attempts == []


def test_no_install_record_refuses_naming_the_base_it_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing is installed for this user: the refusal names the exact install
    # directory it looked in, so the fault is actionable rather than mysterious.
    monkeypatch.setenv("HOME", str(tmp_path / "uninstalled-home"))
    with pytest.raises(HarnessError, match="no install directory exists") as raised:
        _worker_argv(HERMES_COMMAND)
    assert str(tmp_path / "uninstalled-home" / ".hermes" / "installs") in str(raised.value)


def test_an_installs_directory_with_no_record_names_the_record_it_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "empty-installs-home"
    (home / ".hermes" / "installs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(HarnessError, match="holds no") as raised:
        _worker_argv(HERMES_COMMAND)
    assert "facts.json" in str(raised.value)


def test_more_than_one_install_record_is_refused_naming_every_one(
    hermes_runtime: _StagedRuntime, tmp_path: Path
) -> None:
    # Several installs do not become a coin toss: choosing one silently would run
    # the job on a runtime nobody chose, so each record and its interpreter is
    # named. (Hermes keys an install state dir by its own project root, so
    # separate records are separate runtimes.)
    other_bin = tmp_path / "second-runtime-env" / "bin"
    other_bin.mkdir(parents=True)
    interpreter = other_bin / "python3"
    interpreter.symlink_to(Path(sys.executable))
    stage_hermes_runtime(
        hermes_runtime.home,
        install_id="install-two",
        environment=other_bin.parent,
    )
    with pytest.raises(HarnessError, match="2 Hermes install records") as raised:
        _worker_argv(HERMES_COMMAND)
    assert str(hermes_runtime.interpreter) in str(raised.value)
    assert str(interpreter) in str(raised.value)


def test_a_named_home_resolves_from_that_home_alone(
    hermes_runtime: _StagedRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A caller with a different home names it, and only that home's record is read:
    # the real-Hermes journey resolves the machine's runtime this way while its
    # children get a disposable HOME. The ambient home is never consulted beside it.
    monkeypatch.setenv("HOME", str(tmp_path / "ambient-home"))
    assert _runtime_interpreter(hermes_runtime.home) == hermes_runtime.interpreter
    with pytest.raises(HarnessError, match="no install directory exists"):
        _runtime_interpreter(tmp_path / "other-home")


def test_an_unreadable_record_reports_its_own_cause(
    hermes_runtime: _StagedRuntime
) -> None:
    # The record is Hermes's, so a record this harness cannot read is reported with
    # the real fault and the file that carries it, never guessed around.
    record = hermes_runtime.home / ".hermes" / "installs" / "install-one" / "facts.json"
    record.write_text("{ not json", encoding="utf-8")
    with pytest.raises(HarnessError, match="cannot read the Hermes runtime") as raised:
        _worker_argv(HERMES_COMMAND)
    assert str(record) in str(raised.value)


def test_prompt_placeholder_is_rejected_before_launch(
    launches: _GuardedSubprocess, fake_hermes: Path, receipt: Path,
    profile_home: Path,
) -> None:
    # The assignment is payload data, so a command that would put it on the
    # command line fails before launch.
    plan = replace(_plan(profile_home, fake_hermes, receipt),
                   command=(*HERMES_COMMAND, "-p", "{prompt}"))
    with pytest.raises(HarnessError, match=r"\{prompt\}"):
        HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
            CommandJob("j1", ("DO THE THING",)), Budgets()
        )
    assert not receipt.exists()
    assert launches.attempts == []


def test_missing_skills_fail_fast_without_launching(
    launches: _GuardedSubprocess, fake_hermes: Path, receipt: Path,
    profile_home: Path,
) -> None:
    plan = replace(_plan(profile_home, fake_hermes, receipt),
                   missing_skills=("alpha", "beta"))
    outcome = HermesHarness({"j1": plan}, BUDGET_PROMPT).execute(
        CommandJob("j1", ("DO THE THING",)), Budgets()
    )
    assert outcome.success is False
    assert outcome.reason == "missing skills: alpha, beta"
    assert outcome.exit_status == 1
    assert not receipt.exists()  # nothing was launched without its skills
    assert launches.attempts == []


def test_job_without_a_plan_is_not_executed(
    launches: _GuardedSubprocess, profile_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    harness = HermesHarness({}, BUDGET_PROMPT)
    with pytest.raises(HarnessError, match="no agent plan for Hermes job 'j1'"):
        harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    assert launches.attempts == []


def test_unusable_job_payload_is_refused_before_launch(
    launches: _GuardedSubprocess, profile_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The harness sends exactly one assignment; a job shaped any other way has
    # no payload to send and is refused rather than sent empty.
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    harness = HermesHarness(
        {"j1": AgentPlan(command=HERMES_COMMAND, model="m1")}, BUDGET_PROMPT
    )
    with pytest.raises(HarnessError, match="single prompt payload"):
        harness.execute(CommandJob("j1", ("FIRST", "SECOND")), Budgets())
    assert launches.attempts == []


def test_worker_payload_is_the_whole_job(tmp_path: Path) -> None:
    skill = tmp_path / "skill.md"
    skill.write_text(SKILL_A, encoding="utf-8")
    other = tmp_path / "other.md"
    other.write_text(SKILL_B, encoding="utf-8")
    plan = AgentPlan(command=HERMES_COMMAND, model="planned-model",
                     skill_paths=(str(skill), str(other)))
    payload = _worker_payload("run-1:2", plan, "THE ASSIGNMENT")
    # Exactly the transport's payload shape, and the job-derived id is stable
    # and job-scoped the way the Pi convention names a worker session.
    assert set(payload) == {"session_id", "model", "system_prompt", "prompt"}
    assert payload["session_id"] == "orchestra-worker-run-1-2"
    assert payload["session_id"] == worker_session_id("run-1:2")
    assert payload["model"] == "planned-model"
    assert payload["system_prompt"] == f"{SKILL_A}\n\n{SKILL_B}"
    assert payload["prompt"] == "THE ASSIGNMENT"


# --------------------------------------------------------------------------
# Journeys: the real worker entrypoint against the fake installed Hermes.
# --------------------------------------------------------------------------


def test_worker_runs_the_job_as_data_and_reports_the_native_identity(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    """The one connected subprocess run: real harness, real worker, fake Hermes."""
    skill_a = tmp_path / "alpha.md"
    skill_a.write_text(SKILL_A, encoding="utf-8")
    skill_b = tmp_path / "beta.md"
    skill_b.write_text(SKILL_B, encoding="utf-8")
    job_plan = replace(_plan(profile_home, fake_hermes, receipt,
                             HERMES_INFERENCE_MODEL=CHILD_DEFAULT_MODEL),
                       skill_paths=(str(skill_a), str(skill_b)))
    harness = HermesHarness({"j1": job_plan}, BUDGET_PROMPT)
    handle = harness.new_handle()
    reported: list[tuple[int, float | None]] = []
    observed: list[tuple[int, float | None]] = []
    identities: list[tuple[str, str | None]] = []
    kinds_at_identity: list[list[str]] = []

    def on_launch(pgid: int, child_start: float | None) -> None:
        reported.append((pgid, child_start))
        child = handle.process
        assert child is not None, "the harness publishes its child before reporting launch"
        observed.append((os.getpgid(child.pid), launch_start_time(child.pid)))

    def on_identity(native_id: str, native_file: str | None) -> None:
        identities.append((native_id, native_file))
        kinds_at_identity.append(_kinds(receipt))

    handle.on_launch = on_launch
    handle.on_session_identity = on_identity
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(), handle)

    assert outcome.success is True, outcome
    assert outcome.output == "worker ok"
    assert outcome.reason is None
    assert outcome.terminated is False
    assert outcome.exit_status is None
    # Hermes confirms no session-specific readable transcript file, so the
    # transcript stays None.
    assert outcome.transcript is None

    launch = next(e for e in _entries(receipt) if e["kind"] == "launch")
    # The job is not argv: the worker's own argv is the absolute worker path the
    # harness appended and nothing more, so no assignment, skill or model token
    # can leak or be capped.
    assert launch["argv"] == [str(ENTRYPOINT)]
    # The child runs marked as an Orchestra subagent, same guard as every launch,
    # under the profile home the plan selected, and with no native iteration cap
    # handed down (the budgets stay cooperative).
    assert launch["dispatch_mark"] == "1"
    assert launch["hermes_home"] == str(profile_home)
    assert launch["native_turn_cap"] is None

    agent = next(e for e in _entries(receipt) if e["kind"] == "agent")
    assert agent["model"] == "m1"
    # The premise is real: the child started on another model, so the payload
    # value is the plan's choice rather than an inherited default.
    assert launch["profile_model_env"] == CHILD_DEFAULT_MODEL
    # The resolved skills go to the native system-prompt layer whole, in plan
    # order — the point of this transport.
    assert agent["system_prompt"] == f"{SKILL_A}\n\n{SKILL_B}"
    assert agent["quiet_mode"] is True
    assert agent["step_callback"] is True
    assert agent["requested_session_id"] == worker_session_id("j1")
    # The turn persists natively: the worker resolves the CURRENT profile's own
    # scope — no profile and no home named — and opens the assembly's WRITABLE
    # handle, eagerly, before the agent is built.
    scope = next(e for e in _entries(receipt) if e["kind"] == "store_scope")
    assert scope == {"kind": "store_scope", "profile": None, "home": None}
    assert next(e for e in _entries(receipt) if e["kind"] == "store_open") == {
        "kind": "store_open", "eager": True, "read_only": False,
    }
    # The agent is built with that handle, still open, as its persistence: the
    # session row and the turn transcript are then the native loop's to write.
    assert agent["persistence"] == {"read_only": False, "closed": False}
    kinds = _kinds(receipt)
    assert kinds.index("store_open") < kinds.index("agent") < kinds.index("turn")
    turn = next(e for e in _entries(receipt) if e["kind"] == "turn")
    assert turn["prompt"] == "DO THE THING"

    # Identity is what the child's agent CONFIRMED (the fake deliberately
    # answers with a different id than it was asked for), reported exactly once,
    # with no file.
    assert identities == [(worker_session_id("j1") + "/native", None)]
    # The report follows the agent's own confirmation: on this transport the
    # child starts its turn without waiting for a second message, so the
    # harness's report is bounded by "after the worker confirmed", never by the
    # turn's start. What must never happen is an id the worker did not report.
    assert "agent" in kinds_at_identity[0]

    # Launch identity is the running child's own, reported once before work.
    assert len(reported) == 1, f"launch identity reported {reported!r}; want exactly one"
    assert reported == observed
    assert reported[0][1] is not None

    # The store the worker opened is the last thing the child touched: released
    # after the turn it was opened for, once, on the way out.
    assert kinds.count("store_close") == 1
    assert kinds[-1] == "store_close", kinds
    # stdout carried protocol frames only: the stub prints the way the native
    # stack does, and that chatter is the harness's error text — i.e. it arrived
    # on the child's stderr — while the frames above still came through.
    assert "NATIVE-CHATTER turn-status" in outcome.error
    assert "NATIVE-CHATTER" not in str(outcome.output)


def test_turn_without_its_store_reports_the_cause_and_runs_no_turn(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    # Writable native persistence is part of this transport, so a store that
    # cannot be opened is reported with the store's own cause as the reason no
    # turn ran — never a turn whose session will never exist, and never a
    # silent fallback to a history-less agent.
    harness = _harness(profile_home, fake_hermes, receipt, mode="store_unavailable")
    handle = harness.new_handle()
    identities: list[tuple[str, str | None]] = []
    handle.on_session_identity = lambda *call: identities.append(call)
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(), handle)
    assert outcome.success is False
    assert outcome.reason == (
        "hermes turn ended incomplete: hermes agent build failed: "
        "RuntimeError: stub store cannot open"
    )
    assert identities == []
    assert "turn" not in _kinds(receipt)
    # The scope was resolved and the open attempted, and nothing was acquired,
    # so nothing is released: the worker closes only a store it opened.
    assert "store_scope" in _kinds(receipt)
    assert "store_open" not in _kinds(receipt)
    assert "store_close" not in _kinds(receipt)


def test_soft_timeout_steers_once_and_a_queued_ack_reports_the_budget(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="steer_wrap")
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(soft_timeout=1))
    assert outcome.success is False
    assert outcome.terminated is False
    assert outcome.reason == "budget wrap-up (soft timeout)"
    assert outcome.failure_category == "budget_exhausted"
    # The wrap-up text the steered turn ended with is preserved as the output.
    assert outcome.output == "wrapped up handoff"
    steers = [e for e in _entries(receipt) if e["kind"] == "steer"]
    assert len(steers) == 1, steers
    # The configured guidance reached the native steer call itself.
    assert steers[0]["text"] == BUDGET_PROMPT


def test_turn_limit_uses_the_native_usage_tick_and_steers_once(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="usage_steer")
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(turn_limit=2))
    assert outcome.success is False
    assert outcome.terminated is False
    assert outcome.reason == "budget wrap-up (turn limit)"
    assert outcome.failure_category == "budget_exhausted"
    assert outcome.output == "wrapped up at the turn limit"
    # The native tick fires four times, twice at/above the limit: ONE steer
    # covers the threshold, shared with the soft timeout.
    steers = [e for e in _entries(receipt) if e["kind"] == "steer"]
    assert len(steers) == 1, steers
    assert steers[0]["text"] == BUDGET_PROMPT
    # Pi convention: the threshold is NOT transmitted as a numeric native cap.
    # A native iteration cap would end the turn before the steered text could
    # reach its injection point, so the child's own default and the bounded hard
    # stop stay the backstops.
    assert next(e for e in _entries(receipt) if e["kind"] == "launch")["native_turn_cap"] is None


def test_a_refused_steer_ack_stays_a_plain_completion(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="steer_refused")
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(soft_timeout=1))
    # The native steer call refused to queue, so nothing was applied to the
    # turn: its ordinary completion is reported as the success it is, even
    # though the harness sent the wrap-up guidance.
    assert outcome.success is True, outcome
    assert outcome.output == "natural completion"
    assert outcome.reason is None
    assert outcome.failure_category is None
    steers = [e for e in _entries(receipt) if e["kind"] == "steer"]
    assert len(steers) == 1, steers
    assert steers[0]["queued"] is False


def test_stop_keeps_the_native_partial_and_reaps_the_group(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="interrupt_turn")
    handle = harness.new_handle()
    results: list[Outcome] = []

    def run() -> None:
        results.append(harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(), handle))

    thread = threading.Thread(target=run)
    thread.start()
    try:
        _wait_for_kind(receipt, "turn")
    finally:
        harness.terminate(handle, "stop requested")
    thread.join(timeout=15)
    assert not thread.is_alive()
    outcome = results[0]
    assert outcome.terminated is True
    assert outcome.reason == "stop requested"
    assert outcome.success is False
    # Cooperative stop: the native partial survives as the output, and no exit
    # status is invented for a process the harness stopped.
    assert outcome.output == "partial work preserved"
    assert outcome.exit_status is None
    interrupts = [e for e in _entries(receipt) if e["kind"] == "interrupt"]
    assert len(interrupts) == 1, interrupts
    # The native hard-cancel ABI is what a stop asks for, with a cause named.
    assert interrupts[0]["hard_cancel"] is True
    assert isinstance(interrupts[0]["message"], str) and interrupts[0]["message"]
    # The bounded hard-stop cleanup completed: the owned child is reaped.
    assert handle.process is not None
    assert handle.process.returncode is not None
    # The interrupted path releases the store too: released once, and only
    # after the turn it was opened for ended.
    kinds = _kinds(receipt)
    assert kinds.count("store_close") == 1
    assert kinds.index("turn") < kinds.index("store_close")


def test_child_exit_before_terminal_reports_the_exit_code(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="exit_early")
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    assert outcome.success is False
    assert outcome.exit_status == 3
    assert outcome.reason == "hermes exited with code 3 without completing"
    assert outcome.terminated is False


def test_turn_failure_reports_the_native_cause(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    harness = _harness(profile_home, fake_hermes, receipt, mode="turn_error")
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    assert outcome.success is False
    assert outcome.terminated is False
    assert outcome.reason == "hermes turn ended incomplete: stub turn error"
    # The partial text the failed turn did produce is kept, not discarded.
    assert outcome.output == "stub turn failed"


def test_worker_that_cannot_build_reports_its_own_failure(
    tmp_path: Path, receipt: Path, fake_hermes: Path, profile_home: Path
) -> None:
    # A worker that dies before confirming any identity still ends with its
    # terminal frame; that frame's cause is what travels, and no session
    # identity is reported for a turn that never ran.
    harness = _harness(profile_home, fake_hermes, receipt, mode="build_fail")
    handle = harness.new_handle()
    identities: list[tuple[str, str | None]] = []
    handle.on_session_identity = lambda *call: identities.append(call)
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets(), handle)
    assert outcome.success is False
    # The worker's own reported cause travels, not a generic "process exited".
    assert outcome.reason == (
        "hermes turn ended incomplete: hermes agent build failed: "
        "RuntimeError: stub provider unavailable"
    )
    assert identities == []
    assert "turn" not in _kinds(receipt)


def test_an_interpreter_the_platform_cannot_start_fails_with_its_own_cause(
    tmp_path: Path, receipt: Path, fake_hermes: Path, hermes_runtime: _StagedRuntime,
    profile_home: Path
) -> None:
    # A recorded interpreter that exists but cannot be run is a launch fault named
    # by its real cause — no invented outcome, no repair, no fallback, and no
    # worker receipt. (No launch guard here: this test wants the platform's own
    # failure.)
    environment = tmp_path / "unexecutable-runtime-env"
    (environment / "bin").mkdir(parents=True)
    (environment / "bin" / "python3").write_text("not an executable\n", encoding="utf-8")
    stage_hermes_runtime(hermes_runtime.home, install_id="install-one", environment=environment)
    plan = _plan(profile_home, fake_hermes, receipt)
    harness = HermesHarness({"j1": plan}, BUDGET_PROMPT)
    with pytest.raises(HarnessError, match=r"hermes worker for job 'j1'") as raised:
        harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    assert not receipt.exists()
    assert "Permission denied" in str(raised.value)


def test_worker_that_cannot_import_hermes_reports_that_cause(
    tmp_path: Path, receipt: Path, profile_home: Path
) -> None:
    # The interpreter is the harness's responsibility; once the worker runs
    # and cannot import the native module, its own reported cause is what the
    # Outcome carries, and no agent is built.
    empty = tmp_path / "no-hermes"
    empty.mkdir()
    plan = replace(_plan(profile_home, empty, receipt),
                   env={"PYTHONPATH": str(empty), "HERMES_FAKE_RECEIPT": str(receipt),
                        "HERMES_HOME": str(profile_home)})
    harness = HermesHarness({"j1": plan}, BUDGET_PROMPT)
    outcome = harness.execute(CommandJob("j1", ("DO THE THING",)), Budgets())
    assert outcome.success is False
    assert "No module named" in (outcome.reason or "")
    assert "agent" not in _kinds(receipt)
