"""The shipped harnesses.yaml hermes entry must satisfy the worker contract.

Regression for the entries this file has carried before: a ``{prompt}``
placeholder (the worker rejects it before launch, because the assignment is
payload data), ``{profile}`` (the worker substitutes only ``{model}``, so an
unsupported placeholder would pass through to the child literally), a launcher
placed ahead of the worker — Hermes's development runner execs a command of its
own after preparing a development environment, so appending the worker path to it
never runs the worker on the installed runtime as it is — and a machine-specific
absolute interpreter path, which pins one person's installation into configuration
everybody else has to edit.

The contract is the portable one the worker transport implements: the shipped
entry is Hermes's own name as ONE token, the interpreter it stands for is resolved
from Hermes's install record, and the only thing the launch adds is the absolute
path of the harness's own worker entrypoint. The test reads this repository's
actual ``harnesses.yaml`` through the core config loader and runs the resolved
entry through the real ``HermesHarness``, with the same controlled boundaries the
transport suite uses: a staged Hermes install record (so resolution runs against a
test home, never a machine's installation), a recording ``subprocess`` stand-in for
the launch decision (so no installed Hermes tree is started), and a fake of the
installed ``run_agent`` on the child's ``PYTHONPATH`` for the journey through the
real ``agent_worker.py`` framing to the real ``Outcome``.

Nothing here pins the interpreter's location: the record is staged, and the only
value asserted out of the shipped entry is the portable token itself, so the
editable default may change as long as the behavior it drives holds.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from orchestra.config import HarnessConfig, load_harnesses
from orchestra.harness import AgentPlan, Budgets, CommandJob, HarnessError
from tests import test_hermes_worker as hermes_worker_fixtures
from tests.test_hermes_worker import (
    ENTRYPOINT,
    FAKE_INTERRUPT_COMPAT,
    FAKE_PERSISTENCE_ASSEMBLY,
    FAKE_RUN_AGENT,
    _entries,
    _hermes_worker,
    _StagedRuntime,
    _worker_argv,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
HermesHarness = _hermes_worker.HermesHarness
# pytest resolves a fixture by its module attribute name, so the transport suite's
# staged-install fixture is bound here under the name these tests request.
hermes_runtime = hermes_worker_fixtures.hermes_runtime

# The assignment text the test dispatches: it must arrive as payload data, never
# as a command-line argument.
PROMPT = "SHIP THE THING"
# The job model the test plans with; the payload is what must deliver it.
MODEL = "shipped-entry-model"
SKILL = "SHIPPED ENTRY SKILL TEXT"


def _shipped_hermes_entry() -> HarnessConfig:
    """The hermes harness config, resolved from the shipped harnesses.yaml."""
    harnesses = load_harnesses(_REPO_ROOT / "harnesses.yaml")
    matches = [cfg for cfg in harnesses.values() if cfg.harness == "hermes"]
    assert len(matches) == 1, (
        "the shipped harnesses.yaml must define exactly one hermes harness config"
    )
    return matches[0]


@pytest.fixture()
def fake_hermes(tmp_path: Path) -> Path:
    """The fake installed-Hermes modules the worker entrypoint imports."""
    root = tmp_path / "hermes-install"
    (root / "agent").mkdir(parents=True)
    (root / "run_agent.py").write_text(FAKE_RUN_AGENT, encoding="utf-8")
    (root / "persistence_assembly.py").write_text(
        FAKE_PERSISTENCE_ASSEMBLY, encoding="utf-8"
    )
    (root / "agent" / "__init__.py").write_text("", encoding="utf-8")
    (root / "agent" / "interrupt_compat.py").write_text(FAKE_INTERRUPT_COMPAT, encoding="utf-8")
    return root


@pytest.fixture()
def profile_home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes-profile"
    home.mkdir()
    return home


def test_shipped_entry_is_the_portable_token_the_worker_resolves(
    monkeypatch: pytest.MonkeyPatch, profile_home: Path, hermes_runtime: _StagedRuntime
) -> None:
    entry = _shipped_hermes_entry()
    # Portable configuration: Hermes's own name, so this file names no installation.
    assert list(entry.command) == [_hermes_worker.HERMES_COMMAND_TOKEN], entry.command

    # The shipped entry passes the harness's own command contract unmodified, and
    # the token resolves to the interpreter the staged install record names.
    assert _worker_argv(tuple(entry.command)) == [
        str(hermes_runtime.interpreter),
        str(ENTRYPOINT),
    ]

    attempts: list[list[str]] = []

    class Guard:
        PIPE = subprocess.PIPE

        def Popen(self, argv: list[str], **kwargs: Any) -> Any:  # stand-in for subprocess.Popen
            attempts.append(list(argv))
            raise OSError("guarded launch")

    monkeypatch.setattr(_hermes_worker, "subprocess", Guard())
    monkeypatch.delenv("HERMES_HOME", raising=False)
    plan = AgentPlan(command=tuple(entry.command), model=MODEL,
                     env={"HERMES_HOME": str(profile_home)})
    with pytest.raises(HarnessError, match="hermes worker for job 'j1'"):
        HermesHarness({"j1": plan}, "BUDGET WRAP-UP GUIDANCE").execute(
            CommandJob("j1", (PROMPT,)), Budgets()
        )
    # The launch is the recorded interpreter plus this harness's own worker path,
    # absolute so the launch ignores the caller's cwd.
    assert attempts == [[str(hermes_runtime.interpreter), str(ENTRYPOINT)]]
    # No placeholder survives into the launch: a shipped entry that still
    # carried ``{profile}`` or ``{prompt}`` would appear here verbatim.
    assert not any("{" in token for token in attempts[0]), attempts[0]
    # And the entry carries no model token of its own, because on this transport
    # the planned model is payload data.
    assert not any(MODEL in token for token in attempts[0]), attempts[0]


def test_shipped_entry_completes_with_the_prompt_as_payload(
    fake_hermes: Path, profile_home: Path, hermes_runtime: _StagedRuntime, tmp_path: Path
) -> None:
    entry = _shipped_hermes_entry()
    receipt = tmp_path / "receipt.jsonl"
    skill = tmp_path / "skill.md"
    skill.write_text(SKILL, encoding="utf-8")
    # The shipped entry itself is dispatched: the interpreter it resolves to is the
    # staged record's, running with the fake installed Hermes on its PYTHONPATH, so
    # no ordinary test starts an installed Hermes runtime or asks it for a model
    # call. The resolution, the appended worker entrypoint, the payload, the
    # worker's framing and the Outcome are the real shipped path.
    plan = AgentPlan(
        command=tuple(entry.command),
        model=MODEL,
        env={"PYTHONPATH": str(fake_hermes), "HERMES_FAKE_RECEIPT": str(receipt),
             "HERMES_HOME": str(profile_home)},
        skill_paths=(str(skill),),
    )
    outcome = HermesHarness({"j1": plan}, "BUDGET WRAP-UP GUIDANCE").execute(
        CommandJob("j1", (PROMPT,)), Budgets()
    )
    assert outcome.success is True, outcome

    # The worker's own argv is the appended entrypoint and nothing else: the
    # launch carried the resolved interpreter and the harness's path, never job
    # data.
    notes = _entries(receipt)
    launch = next(e for e in notes if e["kind"] == "launch")
    assert launch["argv"] == [str(ENTRYPOINT)]
    # The profile the plan selected is the profile the child ran under.
    assert launch["hermes_home"] == str(profile_home)

    agent = next(e for e in notes if e["kind"] == "agent")
    # The planned model reached the native agent from the payload: the shipped
    # entry has no model token to carry it.
    assert agent["model"] == MODEL
    # The resolved skill text is the native system prompt, whole.
    assert agent["system_prompt"] == SKILL
    # The assignment reached the native turn as data, and the worker's own argv
    # above proves it was never a command-line argument.
    assert next(e for e in notes if e["kind"] == "turn")["prompt"] == PROMPT
