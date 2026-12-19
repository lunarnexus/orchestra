"""Connected regression: an agent runtime vanishes between submit and execution.

A runtime that Orchestra accepted at submission must never degrade into a
shell execution of its prompt when its adapter is gone by the time the
independent worker runs. This journey drives the real Submit and the real
independent ``__run`` worker — the same stdin plan protocol the session
runtime uses — in a clean environment.

The journey:

1. A temporary checkout places two test-only adapter bundles in its trusted
   ``plugins/`` directory (copies of the read-only drop-in fixture under two
   runtime names, selected only through normal config).
2. Real Submit accepts two ordinary agent assignments (no payload), one per
   runtime, because both adapters are registered.
3. One bundle is removed — the adapter is absent before execution.
4. The independent worker runs the already-submitted run.
5. The durable end state is asserted:
   - the affected job reaches a terminal ``failed`` state whose recorded
     failure names the missing runtime;
   - the affected job's prompt was never executed: no fixture answer marker
     and no captured-output artifact for that job — with a positive control
     that the unaffected job runs through the surviving adapter and returns
     the fixture's marked answer;
   - normal queue/report handling continues: the run drains to terminal, the
     real report assembles, and it shows the failed affected job beside the
     succeeded unaffected job.

Expected red on the current routing: the affected job falls through to the
dispatcher's default shell harness, so the recorded failure is a shell
launch error echoing the prompt text (``Errno 2``) instead of naming the
missing runtime.

Isolation: the checkout is a verbatim copy of this worktree's ``src/`` plus
normal config YAML; the only added trees are the two placed bundles copied
from ``tests/fixtures/plugin_drop_in/``. Only harmless sentinel goal text is
submitted. No live host, no model, no external command, nothing in the
production tree, and no monkeypatched registry.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from orchestra.artifacts import Response, recall
from orchestra.config import load_orchestra_config
from orchestra.queue import JobQueue
from orchestra.results import assemble

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_BUNDLE = REPO_ROOT / "tests" / "fixtures" / "plugin_drop_in"
PARENT_SESSION = "missing-runtime:test"

#: Runtime whose bundle is removed after submit and before execution.
RUNTIME_GONE = "phantom_adapter"
#: Runtime whose bundle survives; its job proves normal handling continues.
RUNTIME_PRESENT = "witness_adapter"
ROLE_GONE = "phantom_builder"
ROLE_PRESENT = "witness_builder"
#: The fixture's answer marker; mirrors ``worker.MARKER``, the fixture's
#: contract identity for a connected test to grep for.
MARKER = "PLUGIN-DROP-IN-FIXTURE ANSWER:"

WORKER_TIMEOUT = 60.0

# The same leak list as tests/test_plugin_drop_in.py: a stale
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

# Normal per-checkout config selecting both fixture runtimes. No Pi entry:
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

HARNESSES_YAML = f"""\
{RUNTIME_GONE}:
  harness: {RUNTIME_GONE}
  command:
    - 'true'
{RUNTIME_PRESENT}:
  harness: {RUNTIME_PRESENT}
  command:
    - 'true'
"""

CATALOG_YAML = f"""\
default_role: {ROLE_GONE}
model_limits: {{}}
roles:
  {ROLE_GONE}:
    enabled: manual
    harness_config: {RUNTIME_GONE}
    model: "fixture-model"
    env: {{}}
    skills: []
    dispatch_hint: Summarize the readme.
    auto_verify: false
    parent_context: false
  {ROLE_PRESENT}:
    enabled: manual
    harness_config: {RUNTIME_PRESENT}
    model: "fixture-model"
    env: {{}}
    skills: []
    dispatch_hint: Summarize the readme.
    auto_verify: false
    parent_context: false
"""


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _LEAKED_ENV}
    env.update(overrides)
    return env


def _checkout(tmp_path: Path) -> Path:
    """Build the temporary checkout: verbatim ``src`` copy plus two bundles.

    The only additions to the copied source tree are ``plugins/<runtime>/``
    holding the fixture bundle copied from ``tests/fixtures`` under two names.
    Config files are the normal four; both fixture runtimes are selected
    through them.
    """
    checkout = tmp_path / "checkout"
    shutil.copytree(
        REPO_ROOT / "src",
        checkout / "src",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for runtime in (RUNTIME_GONE, RUNTIME_PRESENT):
        shutil.copytree(
            FIXTURE_BUNDLE,
            checkout / "plugins" / runtime,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    shutil.copy(REPO_ROOT / "prompts.yaml", checkout / "prompts.yaml")
    (checkout / "config.yaml").write_text(CONFIG_YAML, encoding="utf-8")
    (checkout / "harnesses.yaml").write_text(HARNESSES_YAML, encoding="utf-8")
    (checkout / "agent-catalog.yaml").write_text(CATALOG_YAML, encoding="utf-8")
    (checkout / "state").mkdir()
    (checkout / "logs").mkdir()
    return checkout


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _submit_run(
    env: dict[str, str],
    gone_goal: str,
    present_goal: str,
    stderr_path: Path,
) -> tuple[str, dict[str, str], dict[str, list[str]]]:
    """Run the real ``submit()`` in a subprocess pinned to the checkout.

    Returns ``(run_id, {job_id: role}, {job_id: payload argv})``. A Submit
    rejection fails the journey immediately with the real cause.
    """
    script = f"""
import json
from pathlib import Path

from orchestra.config import load_orchestra_config
from orchestra.queue import JobQueue
from orchestra.submit import Assignment, submit

config = load_orchestra_config()
queue = JobQueue(Path(config.runtime.state_dir) / "queue.db")
try:
    result = submit(
        config.runtime.state_dir,
        queue,
        config,
        {PARENT_SESSION!r},
        [
            Assignment(goal={gone_goal!r}, role={ROLE_GONE!r}),
            Assignment(goal={present_goal!r}, role={ROLE_PRESENT!r}),
        ],
    )
    print(json.dumps({{
        "run_id": result.run_id,
        "jobs": [{{"job_id": job.job_id, "role": job.role}} for job in result.jobs],
        "payloads": {{job_id: list(argv) for job_id, argv in result.payloads.items()}},
    }}))
finally:
    queue.close()
"""
    with stderr_path.open("wb") as err_file:
        completed = subprocess.run(
            [sys.executable, "-"],
            input=script.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=err_file,
            env=env,
            timeout=WORKER_TIMEOUT,
            check=False,
        )
    assert completed.returncode == 0, (
        "the real submit must accept both assignments while both adapters are "
        "registered; stderr: "
        + stderr_path.read_text(encoding="utf-8", errors="replace")
    )
    assert completed.stdout is not None
    accepted = json.loads(completed.stdout.decode("utf-8"))
    return (
        str(accepted["run_id"]),
        {str(job["job_id"]): str(job["role"]) for job in accepted["jobs"]},
        {
            str(job_id): [str(token) for token in argv]
            for job_id, argv in accepted["payloads"].items()
        },
    )


def _run_worker(
    env: dict[str, str],
    run_id: str,
    payloads: dict[str, list[str]],
    stderr_path: Path,
) -> None:
    """Launch the independent ``__run`` worker with the real stdin plan.

    Same protocol as ``session._launch_worker``: the prepared execution plan
    ``{run_id, payloads}`` arrives on stdin as JSON data, the worker drives
    the dispatcher path to a durable outcome, and its exit is awaited.
    """
    plan = {"run_id": run_id, "payloads": payloads}
    with stderr_path.open("wb") as err_file:
        proc = subprocess.Popen(
            [sys.executable, "-m", "orchestra", "__run", "--run-id", run_id],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
            env=env,
            start_new_session=True,
        )
    try:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(plan) + "\n").encode("utf-8"))
        proc.stdin.close()
        try:
            returncode = proc.wait(timeout=WORKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            pytest.fail(
                "the independent worker did not finish the run; stderr: "
                + stderr_path.read_text(encoding="utf-8", errors="replace")
            )
        assert returncode == 0, (
            "the independent worker must complete the run; stderr: "
            + stderr_path.read_text(encoding="utf-8", errors="replace")
        )
    finally:
        _terminate(proc)


def _job_statuses(db: Path, run_id: str) -> dict[str, str]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT job_id, status FROM jobs WHERE run_id = ?", (run_id,)
        ).fetchall()
    finally:
        conn.close()
    return {str(job_id): str(status) for job_id, status in rows}


def test_runtime_removed_after_submit_fails_job_naming_missing_runtime(
    tmp_path: Path,
) -> None:
    """A vanished adapter fails its job loudly and never executes the prompt.

    Submit accepted the assignment because the runtime was registered. When
    the adapter is gone by execution time, the affected job must fail with a
    recorded failure naming the missing runtime — never a shell execution of
    the prompt — while the rest of the run drains normally and the report
    still assembles.
    """
    token = uuid.uuid4().hex
    gone_goal = f"PHANTOM-RUNTIME-SENTINEL {token} summarize the readme"
    present_goal = f"WITNESS-RUNTIME-SENTINEL {token} summarize the readme"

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

    # The test-only bundles never enter the production tree, and the
    # checkout's plugins/ holds exactly the two placed bundles.
    assert not (REPO_ROOT / "plugins" / RUNTIME_GONE).exists(), (
        "the test-only fixture must never be added to the production tree"
    )
    assert not (REPO_ROOT / "plugins" / RUNTIME_PRESENT).exists()
    assert sorted(p.name for p in (checkout / "plugins").iterdir()) == sorted(
        [RUNTIME_GONE, RUNTIME_PRESENT]
    )

    # The journey's processes must resolve orchestra from the temporary
    # checkout — the placed bundles are only discoverable through that source.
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

    # 1. Real submit with both adapters registered: ordinary agent
    #    assignments, no payload.
    run_id, roles, payloads = _submit_run(
        env, gone_goal, present_goal, tmp_path / "submit.stderr"
    )
    gone_job = next(job_id for job_id, role in roles.items() if role == ROLE_GONE)
    present_job = next(
        job_id for job_id, role in roles.items() if role == ROLE_PRESENT
    )

    # The failure must name the missing runtime, so the assembled prompt must
    # not already contain the runtime name — a non-vacuity guard.
    assert RUNTIME_GONE not in payloads[gone_job][0]

    # 2. The affected runtime's adapter disappears before execution.
    shutil.rmtree(checkout / "plugins" / RUNTIME_GONE)

    # 3. The independent worker runs the already-submitted run.
    _run_worker(env, run_id, payloads, tmp_path / "worker.stderr")

    # 4. Durable end state: the affected job failed and named the runtime;
    #    its prompt was never executed; the unaffected job ran normally.
    statuses = _job_statuses(checkout / "state" / "queue.db", run_id)
    assert statuses == {gone_job: "failed", present_job: "succeeded"}, (
        f"the run must drain to exactly one named failure and one success: {statuses}"
    )

    config = load_orchestra_config(checkout)
    state_dir = config.runtime.state_dir
    responses = {
        record.job_id: record
        for record in recall(state_dir, run_id)
        if isinstance(record, Response)
    }

    gone_response = responses[gone_job].response
    assert RUNTIME_GONE in gone_response, (
        "the recorded failure must name the missing runtime: " + gone_response
    )
    # Never executed: the fixture never answered this job and nothing
    # captured an output artifact for it.
    assert MARKER not in gone_response, (
        "the missing runtime's adapter must never answer the job: " + gone_response
    )
    assert not (Path(state_dir) / "artifacts" / run_id / f"{gone_job}.output").exists(), (
        "a job whose prompt was never executed must leave no captured output"
    )

    # Positive control: the unaffected job ran through the surviving adapter,
    # so the marker and output checks above are not vacuous.
    present_response = responses[present_job].response
    assert MARKER in present_response, (
        "the surviving adapter must answer the unaffected job: " + present_response
    )
    assert present_goal in present_response

    # 5. Normal queue/report handling continues: the run is terminal and the
    #    real report assembles, showing the failure beside the success.
    queue = JobQueue(Path(state_dir) / "queue.db")
    try:
        assembled = assemble(queue, state_dir, config.prompts, run_id)
    finally:
        queue.close()
    blocks = {block.job_id: block for block in assembled.jobs}
    assert blocks[gone_job].status == "failed"
    assert blocks[present_job].status == "succeeded"
    assert assembled.category != "all_succeeded", (
        "a failed job must not report all_succeeded"
    )