"""Connected drop-in proof: a test-only bundle placed into a temporary
checkout's trusted ``plugins/`` directory is discovered by placement alone and
runs a real assignment end to end — no core registration, no Pi involvement.

The journey drives the REAL ``__session`` process (the entry point a host
plugin spawns) in a clean environment. ``__session`` admits the dispatch,
launches the independent ``__run`` worker (``session.py:_launch_worker`` — the
separate process that is the only execution path), and delivers the assembled
report over the same connection. The queue must show the durable success and
the delivered report must carry the fixture's marked answer.

Isolation: the checkout is a verbatim copy of this worktree's ``src/`` plus
normal config YAML; the only added tree is ``plugins/plugin_drop_in/``, copied
from ``tests/fixtures/plugin_drop_in/``. The copy's source is asserted free of
any fixture reference, the repository's own tree gets no fixture, and the
config names no Pi harness — selection happens purely through the standard
role -> harness-config -> runtime -> placed-bundle path. Nothing is
monkeypatched and no registry is forced.

Boundaries:
- Real config loading, Submit gate, JobQueue/SQLite, dispatcher, and report
  assembly from the copied source.
- Real independent worker subprocess (``__run``) in a clean environment.
- The test-only fixture harness: no host, no model, no external command.
- No live Pi, no host extension, no real credentials, no network.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from orchestra import plugins
from orchestra.harness import Budgets, CommandJob, Harness
from orchestra.session import (
    KIND_NATIVE_REQUEST,
    KIND_NATIVE_RESULT,
    KIND_REPLY,
    KIND_REQUEST,
    encode_line,
)
from orchestra.task_status import task_status

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_BUNDLE = REPO_ROOT / "tests" / "fixtures" / "plugin_drop_in"
SESSION = "drop-in:test"
ROLE = "drop_in"
RUNTIME = "plugin_drop_in"
GOAL = "PROVE THE PLUGIN RAN 7731"
#: The fixture's answer marker; mirrors ``worker.MARKER``, the fixture's
#: contract identity for a connected test to grep for.
MARKER = "PLUGIN-DROP-IN-FIXTURE ANSWER:"

ACK_TIMEOUT = 30.0
REPORT_TIMEOUT = 30.0

# The same leak list as tests/test_liveview_install.py: a stale
# PYTHONPATH/ORCHESTRA_CONFIG resolves orchestra to a different checkout, and
# the nested-dispatch marker or live Pi session identity must never reach the
# journey's processes.
_LEAKED_ENV = (
    "ORCHESTRA_DISPATCH_BUDGET",
    "ORCHESTRA_CONFIG",
    "PYTHONPATH",
    "PI_SESSION_ID",
    "PI_SESSION_FILE",
    "CMUX_WORKSPACE_ID",
    "CMUX_SURFACE_ID",
)

# Normal per-checkout config selecting the fixture runtime. No Pi entry:
# the journey must not need Pi registered, configured, or present.
CONFIG_YAML = """\
state_dir: state
log_dir: logs
default_timeout: 60
soft_timeout: 50
turn_limit: 20
concurrency:
  global: 4
  per_session: 2
retention_days: 90
default_mode: 'on'
liveview_enabled: false
"""

HARNESSES_YAML = """\
plugin_drop_in:
  harness: plugin_drop_in
  command:
    - 'true'
"""

CATALOG_YAML = """\
default_role: drop_in
model_limits: {}
roles:
  drop_in:
    enabled: manual
    harness_config: plugin_drop_in
    model: "fixture-model"
    env: {}
    skills: []
    dispatch_hint: Prove the drop-in plugin runs.
    auto_verify: false
    parent_context: false
"""


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _LEAKED_ENV}
    env.update(overrides)
    return env


def _checkout(tmp_path: Path) -> Path:
    """Build the temporary checkout: verbatim ``src`` copy plus the bundle.

    The only addition to the copied source tree is ``plugins/<runtime>/``
    holding the fixture bundle copied from ``tests/fixtures``. Config files
    are the normal four; the fixture runtime is selected through them.
    """
    checkout = tmp_path / "checkout"
    shutil.copytree(
        REPO_ROOT / "src",
        checkout / "src",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree(
        FIXTURE_BUNDLE,
        checkout / "plugins" / RUNTIME,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(REPO_ROOT / "prompts.yaml", checkout / "prompts.yaml")
    (checkout / "config.yaml").write_text(CONFIG_YAML, encoding="utf-8")
    (checkout / "harnesses.yaml").write_text(HARNESSES_YAML, encoding="utf-8")
    (checkout / "agent-catalog.yaml").write_text(CATALOG_YAML, encoding="utf-8")
    (checkout / "state").mkdir()
    (checkout / "logs").mkdir()
    return checkout


def _wait_for(cond: Callable[[], bool], timeout: float, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return bool(cond())


def _queue_status(db: Path, run_id: str) -> str | None:
    if not db.exists():
        return None
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT status FROM jobs WHERE run_id = ? ORDER BY sequence LIMIT 1",
            (run_id,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _send(proc: subprocess.Popen[bytes], frame: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write((encode_line(frame) + "\n").encode("utf-8"))
    proc.stdin.flush()


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _dispatch_journey(
    env: dict[str, str], stderr_path: Path
) -> tuple[str, str]:
    """Launch the real ``__session`` and drive one dispatch to delivery.

    Returns ``(run_id, delivered report text)``. A Submit rejection fails the
    journey immediately with the real cause, so the pre-routing state is
    reported as the rejection it is rather than a timeout.
    """
    with stderr_path.open("wb") as err_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "orchestra",
                "__session",
                "--parent-session",
                SESSION,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err_file,
            env=env,
            start_new_session=True,
        )
    try:
        assert proc.stdout is not None
        _send(
            proc,
            {
                "kind": KIND_REQUEST,
                "id": 1,
                "operation": "dispatch",
                "arguments": {"goal": GOAL, "role": ROLE},
            },
        )
        deadline = time.monotonic() + ACK_TIMEOUT
        run_id: str | None = None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                pytest.fail(
                    "__session closed stdout before the journey completed; "
                    f"stderr: {stderr_path.read_text(encoding='utf-8', errors='replace')}"
                )
            try:
                frame = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            kind = frame.get("kind")
            if kind == KIND_REPLY and frame.get("id") == 1:
                if "error" in frame:
                    pytest.fail(f"dispatch rejected: {frame['error']}")
                run_id = str(frame["result"]["run_id"])
                deadline = time.monotonic() + REPORT_TIMEOUT
            elif kind == KIND_NATIVE_REQUEST:
                operation = frame.get("operation")
                if operation == "get_parent_context":
                    _send(
                        proc,
                        {
                            "kind": KIND_NATIVE_RESULT,
                            "id": frame["id"],
                            "accepted": True,
                            "data": {"text": "ctx"},
                        },
                    )
                elif operation == "deliver_report":
                    text = str(frame["arguments"]["text"])
                    _send(
                        proc,
                        {
                            "kind": KIND_NATIVE_RESULT,
                            "id": frame["id"],
                            "accepted": True,
                        },
                    )
                    assert run_id is not None, (
                        "the report must never precede the dispatch ack"
                    )
                    return run_id, text
                else:
                    pytest.fail(f"unexpected native request during the journey: {operation}")
            # Status frames and anything else are not part of this journey.
        pytest.fail(f"journey timed out waiting for the dispatch; run_id={run_id}")
    finally:
        _terminate(proc)


def test_bundle_entry_exposes_the_fixed_factory() -> None:
    """The fixture entry satisfies the fixed factory contract on its own.

    Discovery finds the bundle by placement alone (the loader's documented
    test seam points discovery at the fixture directory), and ``make_harness``
    returns a ``Harness`` that answers from the prompt with the marker and a
    valid ``Task status``. This pins the fixture wiring independently of the
    production routing that consumes it.
    """
    found = plugins._discover(FIXTURE_BUNDLE.parent)
    assert sorted(found) == [RUNTIME]
    harness = found[RUNTIME].make_harness({}, "")
    assert isinstance(harness, Harness)
    outcome = harness.execute(CommandJob(job_id="fixture-job", argv=(GOAL,)), Budgets())
    assert outcome.success and outcome.exit_status == 0
    assert outcome.output.startswith(MARKER)
    assert task_status(outcome.output) == "succeeded"


def test_drop_in_bundle_dispatches_and_returns(tmp_path: Path) -> None:
    """Placement is the whole registration: dispatch → worker → success → report.

    A verbatim core copy plus the placed bundle, selected only through normal
    config, must run a real ``__session`` dispatch to a durable success whose
    delivered report carries the fixture's marked answer. Before plugin
    routing lands, the Submit gate rejects the fixture runtime and this
    journey fails with that rejection — the honest pre-routing red.
    """
    checkout = _checkout(tmp_path)
    env = _clean_env(
        ORCHESTRA_CONFIG=str(checkout),
        PYTHONPATH=str(checkout / "src"),
    )

    # Clean environment: nothing that could resolve orchestra elsewhere,
    # block dispatch, or carry a live Pi/cmux identity survives.
    for key in _LEAKED_ENV:
        if key not in ("ORCHESTRA_CONFIG", "PYTHONPATH"):
            assert key not in env, f"leaked {key} would contaminate the journey"

    # No special registration for core or Pi: the fixture never enters the
    # production tree, the copied core is free of any fixture reference, and
    # the checkout's plugins/ holds exactly the one placed bundle.
    assert not (REPO_ROOT / "plugins" / RUNTIME).exists(), (
        "the test-only fixture must never be added to the production tree"
    )
    assert sorted(p.name for p in (checkout / "plugins").iterdir()) == [RUNTIME]
    fixture_refs = [
        path
        for path in (checkout / "src").rglob("*.py")
        if RUNTIME in path.read_text(encoding="utf-8")
    ]
    assert fixture_refs == [], f"core source references the fixture: {fixture_refs}"

    # The journey's processes must resolve orchestra from the temporary
    # checkout — the placed bundle is only discoverable through that source.
    probe = subprocess.run(
        [sys.executable, "-c", "import orchestra; print(orchestra.__file__)"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert Path(probe.stdout.strip()).resolve() == (
        checkout / "src" / "orchestra" / "__init__.py"
    ).resolve()

    run_id, report = _dispatch_journey(env, tmp_path / "session.stderr")

    db = checkout / "state" / "queue.db"
    assert _wait_for(lambda: _queue_status(db, run_id) == "succeeded", timeout=10), (
        f"the job must reach durable success; got {_queue_status(db, run_id)}"
    )
    assert MARKER in report, f"the report must carry the fixture's marked answer: {report}"
    assert GOAL in report, f"the report must carry the answered assignment: {report}"
    assert "[succeeded]" in report, f"the report must show terminal success: {report}"
    assert "all_succeeded" in report, f"the report category must be all_succeeded: {report}"
