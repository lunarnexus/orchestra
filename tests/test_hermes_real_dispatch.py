"""One real-Hermes worker journey: dispatch → owned worker turn → persisted outcome
→ exactly one report, acknowledged only after its text is captured.

Boundaries:

- Real Orchestra core in-process: real ``JobQueue``/SQLite and the detached
  ``__run`` worker the runtime launches itself.
- Real Hermes as the harness child — the command this checkout's shipped
  ``harnesses.yaml`` configures (Hermes's own name, with the harness resolving the
  installed runtime's interpreter from Hermes's install record and appending its
  own ``agent_worker.py``), not a stub.
- One controlled boundary: the loopback mock model API, so no live model,
  credential, or external endpoint takes part.
- Every launched child receives an explicit allowlist environment
  (:func:`~tests.fixtures.hermes_environment.child_env`), never the ambient one.
  It names the disposable ``HERMES_HOME`` explicitly, because the Hermes harness
  refuses a job with no profile selected rather than inheriting one.

The Hermes home is caller-prepared and disposable (``hermes_environment``):
this test provisions and installs nothing. It writes the Orchestra config
under ``tmp_path`` and the Hermes ``model:`` selection — the loopback provider
and the chat-completions API mode the mock serves
(:func:`~tests.fixtures.hermes_mock_model.write_hermes_model_config`) — into
the disposable test home. Opt-in — with ``ORCHESTRA_HERMES_INTEGRATION`` unset
the fixture skips the test, so the ordinary suite is unaffected.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from orchestra.artifacts import Response, recall
from orchestra.config import load_harnesses, load_orchestra_config
from orchestra.harness import HarnessError
from orchestra.queue import JobQueue
from orchestra.session import (
    KIND_NATIVE_REQUEST,
    KIND_NATIVE_RESULT,
    KIND_REPLY,
    KIND_REQUEST,
    SessionRuntime,
)
from orchestra.terminate import terminate_group
from tests.fixtures import hermes_environment as hermes_environment_fixtures
from tests.fixtures.hermes_environment import (
    INTEGRATION_ENV,
    HermesEnvironment,
    child_env,
    stage_hermes_runtime,
)
from tests.fixtures.hermes_mock_model import (
    MOCK_ANSWER,
    MOCK_MODEL,
    MockModelServer,
    write_hermes_model_config,
)
from tests.test_hermes_worker import _hermes_worker
from tests.test_session_execution import _queue_status, _RecordingSend, _wait_for

# pytest resolves a fixture by its module attribute name, so the opt-in runtime
# fixture is bound here under the name this module's test requests.
hermes_environment = hermes_environment_fixtures.hermes_environment

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "hermes:REAL1"
GOAL = "Reply with exactly one line: ORCH HERMES SMOKE MOCK 42"
# The mock's distinctive reply line: the evidence that a persisted outcome and
# a report describe a real turn rather than some placeholder text.
MOCK_TOKEN = MOCK_ANSWER.splitlines()[0]

# The profile and child-env model default diverge from the role model, so the
# per-session override is the only channel that can make the actual loopback
# request name the role model. This keeps the served-model assertion
# non-vacuous: a matching default would mask it.
DECOY_DEFAULT = "decoy-profile-model"
assert DECOY_DEFAULT != MOCK_MODEL

# Bounds. A cold Hermes home boots in a couple of minutes and a warm one in
# about ten seconds, so the job bound covers the cold case without pinning a
# speed; the report wait only has to outlast evaluation, not the turn.
JOB_TIMEOUT_S = 300.0
REPORT_TIMEOUT_S = 60.0
ACK_TIMEOUT_S = 30.0
BACKSTOP_INTERVAL_S = 1.0
CLEANUP_GRACE_S = 2.0


def _configured_worker_command() -> list[str]:
    """The hermes command this checkout configures, from the shipped catalog.

    The opt-in journey dispatches the command shipped configuration actually
    carries — no test-local copy — and the Hermes harness accepts it by resolving
    the installed runtime it names, so this also proves a worker launch exists
    before any child starts. The entry's interpreter is resolved again at launch
    under the run's own ``HOME``, where the run stages Hermes's record.
    """
    harnesses = load_harnesses(REPO_ROOT / "harnesses.yaml")
    entries = [cfg for cfg in harnesses.values() if cfg.harness == "hermes"]
    assert len(entries) == 1, (
        f"the shipped harnesses.yaml must define exactly one hermes config; got {entries!r}"
    )
    try:
        _hermes_worker._worker_argv(tuple(entries[0].command))
    except HarnessError as fault:
        pytest.fail(
            f"{INTEGRATION_ENV} is set but the shipped Hermes command cannot launch "
            f"a worker: {fault}"
        )
    return list(entries[0].command)


def _stage_hermes_record(env: HermesEnvironment) -> None:
    """Stage Hermes's own install record in the run's disposable ``HOME``.

    Children get the test home, so no live profile, credential or shared cache is
    reachable, while the record still names the real installed runtime: the
    harness resolves it from the real install base and the record carries the same
    environment onward. A missing or ambiguous real record is the harness's own
    refusal, which is the honest prerequisite failure here.
    """
    interpreter = _hermes_worker._runtime_interpreter(Path.home())
    stage_hermes_runtime(
        env.home,
        install_id="orch-real-run",
        # The resolver appends bin/python3, so this is the environment it read.
        environment=interpreter.parent.parent,
    )


def _config_dir(tmp_path: Path, command: list[str]) -> Path:
    """Scratch Orchestra config: the configured runner command and one role."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    shutil.copy(REPO_ROOT / "prompts.yaml", config_dir / "prompts.yaml")
    (config_dir / "config.yaml").write_text(
        f"state_dir: {tmp_path / 'state'}\nlog_dir: {tmp_path / 'logs'}\n"
        f"default_timeout: {int(JOB_TIMEOUT_S)}\n"
        f"soft_timeout: {int(JOB_TIMEOUT_S) - 60}\n"
        "turn_limit: 20\n"
        "concurrency:\n  global: 2\n  per_session: 1\n"
        "retention_days: 90\ndefault_mode: 'on'\n",
        encoding="utf-8",
    )
    (config_dir / "harnesses.yaml").write_text(
        "hermes:\n"
        "  harness: hermes\n"
        # The configured command, verbatim: Hermes's own name. The harness
        # resolves the installed runtime's interpreter from Hermes's install
        # record and appends its own worker entrypoint, and the assignment
        # travels as payload data on that child's stdin, so the command carries no
        # '{prompt}' placeholder.
        f'  command: {json.dumps(command)}\n',
        encoding="utf-8",
    )
    (config_dir / "agent-catalog.yaml").write_text(
        "default_role: hermes_worker\nmodel_limits: {}\nroles:\n"
        "  hermes_worker:\n"
        "    enabled: manual\n"
        "    harness_config: hermes\n"
        f'    model: "{MOCK_MODEL}"\n'
        "    env: {}\n"
        "    skills: []\n"
        "    auto_verify: false\n"
        "    dispatch_hint: Answer the assignment directly and concisely.\n",
        encoding="utf-8",
    )
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "logs").mkdir(exist_ok=True)
    return config_dir


def _install_allowlist(monkeypatch: pytest.MonkeyPatch, allowlist: dict[str, str]) -> None:
    """Replace the ambient environment with the allowlist for this run.

    The worker inherits this process's environment and the harness merges the
    role env over it, so the allowlist has to be the process environment for
    the child launch to be an allowlist rather than an overlay.
    """
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in allowlist.items():
        monkeypatch.setenv(key, value)


def _last_response(state_dir: Path, run_id: str) -> str:
    """The run's last persisted response text — the real cause when a job fails."""
    responses = [r for r in recall(state_dir, run_id) if isinstance(r, Response)]
    return responses[-1].response if responses else "<none persisted>"


def test_real_hermes_dispatch_records_one_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hermes_environment: HermesEnvironment,
) -> None:
    """One normal dispatch: succeeded, the expected reply, one report, one ack."""
    with MockModelServer() as mock:
        (tmp_path / "tmp").mkdir()
        # Explicit provider/API-mode selection for the real Hermes child: the
        # loopback mock serving chat completions, not Hermes' ambient default.
        write_hermes_model_config(
            hermes_environment.hermes_home, base_url=mock.base_url, model=DECOY_DEFAULT
        )
        config_dir = _config_dir(tmp_path, _configured_worker_command())
        _stage_hermes_record(hermes_environment)
        _install_allowlist(
            monkeypatch,
            child_env(
                hermes_environment,
                config_dir=config_dir,
                tmp_path=tmp_path,
                base_url=mock.base_url,
                model=DECOY_DEFAULT,
            ),
        )

        config = load_orchestra_config()
        db = tmp_path / "state" / "queue.db"
        queue = JobQueue(db)
        recorder = _RecordingSend()
        runtime = SessionRuntime(
            queue=queue,
            parent_session=SESSION,
            state_dir=config.runtime.state_dir,
            prompts=config.prompts,
            send=recorder,
            mode="on",
            interval=BACKSTOP_INTERVAL_S,
            config=config,
        )
        # Everything the mock records from here on belongs to this journey.
        baseline = len(mock.evidence())
        try:
            assert (
                runtime.handle(
                    {
                        "kind": KIND_REQUEST,
                        "id": 1,
                        "operation": "dispatch",
                        "arguments": {"goal": GOAL},
                    }
                )
                is None
            ), "dispatch is answered out of band, not by its return value"

            def acked() -> bool:
                return any(
                    m.get("kind") == KIND_REPLY and m.get("id") == 1 and "result" in m
                    for m in recorder.sent
                )

            assert _wait_for(acked, timeout=ACK_TIMEOUT_S), (
                f"the dispatch acknowledgement must arrive; sent: {recorder.sent}"
            )
            ack = next(
                m
                for m in recorder.sent
                if m.get("kind") == KIND_REPLY and m.get("id") == 1 and "result" in m
            )
            run_id = str(ack["result"]["run_id"])

            # The real gateway turn completes against the loopback model.
            assert _wait_for(
                lambda: _queue_status(db, run_id) == "succeeded", timeout=JOB_TIMEOUT_S
            ), (
                f"the job must reach a persisted 'succeeded'; got {_queue_status(db, run_id)!r}; "
                f"persisted response: {_last_response(config.runtime.state_dir, run_id)!r}"
            )

            # The run persisted a job. Launch identity is proven where the
            # child is still observable: a terminal transition clears the job's
            # child_pgid/child_start bookkeeping.
            jobs = queue.list_jobs(run_id)
            assert jobs, f"the run must persist a job; got none for run {run_id!r}"

            served = mock.evidence()[baseline:]
            requested = sorted(
                {
                    tok.split("=", 1)[1]
                    for line in served
                    if "POST" in line and "chat/completions" in line
                    for tok in line.split()
                    if tok.startswith("model=")
                }
            )
            assert MOCK_MODEL in requested, (
                f"the per-session override must make the actual request name the role "
                f"model {MOCK_MODEL!r} (profile/env default is the decoy "
                f"{DECOY_DEFAULT!r}); requested={requested}; lines={served}"
            )
            assert any("sent complete" in line for line in served), (
                f"the model reply must be served in full; saw {served}"
            )

            # The outcome is persisted with the reply the turn actually produced.
            responses = [
                r for r in recall(config.runtime.state_dir, run_id) if isinstance(r, Response)
            ]
            assert len(responses) == 1, (
                f"one job must record exactly one response; got {len(responses)}"
            )
            assert MOCK_TOKEN in responses[0].response, (
                f"the persisted response must carry the turn's reply; got {responses[0].response!r}"
            )

            # Exactly one report for the run, carrying the run id, its outcome
            # and the reply — the report the host would deliver.
            assert _wait_for(
                lambda: recorder.find(KIND_NATIVE_REQUEST, "deliver_report") is not None,
                timeout=REPORT_TIMEOUT_S,
            ), (
                f"a report must be delivered; native requests: {recorder.by_kind(KIND_NATIVE_REQUEST)}"
            )
            deliver = recorder.find(KIND_NATIVE_REQUEST, "deliver_report")
            assert deliver is not None
            text = str(deliver["arguments"]["text"])
            assert run_id in text, f"the report must name the run; got {text!r}"
            assert "[succeeded]" in text, f"the report must carry the outcome; got {text!r}"
            assert MOCK_TOKEN in text, f"the report must carry the reply; got {text!r}"

            # The acceptance travels inbound (host -> runtime) through
            # ``runtime.handle`` and never re-enters the outbound recorder, so
            # the ordering is verified through the queue the runtime owns: the
            # pending delivery is not recorded before the reply — an acceptance
            # cannot precede the captured request — and it is recorded for this
            # run only by answering that exact request, the same contract the
            # session-execution tests assert.
            snap_before = queue.snapshot(SESSION)
            assert run_id not in snap_before.reported_run_ids, (
                "acceptance must not be recorded before the delivery is "
                f"acknowledged; got {snap_before.reported_run_ids}"
            )
            # Acknowledged only now, that the captured text is verified, and
            # after the delivery request it answers.
            runtime.handle({"kind": KIND_NATIVE_RESULT, "id": deliver["id"], "accepted": True})
            snap = queue.snapshot(SESSION)
            assert run_id in snap.reported_run_ids, (
                f"the acknowledged run must be reported; got {snap.reported_run_ids}"
            )
            assert not snap.ready, "an acknowledged run must not re-report"

            # One backstop cycle later the delivery count is still one.
            time.sleep(2 * BACKSTOP_INTERVAL_S)
            deliveries = [
                m
                for m in recorder.by_kind(KIND_NATIVE_REQUEST)
                if m.get("operation") == "deliver_report"
            ]
            assert len(deliveries) == 1, (
                f"exactly one report may be delivered; got {len(deliveries)}"
            )
        finally:
            # Bounded teardown: this connection first, then each process group
            # it launched, by recorded identity (terminate_group confirms gone).
            runtime.close()
            for owned in list(runtime._workers):
                terminate_group(
                    owned.proc.pid,
                    owned.launch_start,
                    grace=CLEANUP_GRACE_S,
                    kill_grace=CLEANUP_GRACE_S,
                )
                with contextlib.suppress(Exception):
                    owned.proc.wait(timeout=CLEANUP_GRACE_S + 1.0)
            for job in queue.list_jobs():
                if job.child_pgid is not None:
                    terminate_group(
                        job.child_pgid,
                        job.child_start,
                        grace=CLEANUP_GRACE_S,
                        kill_grace=CLEANUP_GRACE_S,
                    )
            queue.close()
