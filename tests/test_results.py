"""Results journeys: real queue, real shell jobs, real artifacts, real prompts."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from orchestra.artifacts import Response, append, recall
from orchestra.config import (
    PROMPTS_FILENAME,
    OrchestraConfig,
    load_orchestra_config,
    load_prompts,
    resolve_config_dir,
)
from orchestra.dispatcher import record_response, resolve_answer, run
from orchestra.guidance import reports_failure_line
from orchestra.queue import Job, JobQueue
from orchestra.results import (
    RUN_SCOPE_NOTE,
    SKIPPED_LINE,
    AssembledReturn,
    ResultsError,
    assemble,
    assemble_session,
    render_report_text,
    reports_failure,
)
from orchestra.shell import ShellHarness
from orchestra.submit import Assignment, submit

SESSION = "sess-main"

ROLES_YAML = """
default_role: builder
model_limits:
  "m1":
    concurrency: 3
roles:
  builder:
    enabled: manual
    dispatch_hint: Return builder changes.
    harness_config: pi
    model: "m1"
    env: {}
    skills: []
    auto_verify: true
  verifier:
    enabled: auto
    dispatch_hint: Return verdict and evidence.
    harness_config: pi
    model: "m1"
    env: {}
    skills: []
    auto_verify: false
  plain:
    enabled: manual
    dispatch_hint: Return plain result.
    harness_config: pi
    model: "m1"
    env: {}
    skills: []
    auto_verify: false
"""

CONFIG_YAML = """
state_dir: {state_dir}
log_dir: {state_dir}/logs
default_timeout: 1500
soft_timeout: 1200
turn_limit: 60
concurrency:
  global: 6
  per_session: 3
retention_days: 90
default_mode: 'off'
"""

HARNESSES_YAML = """
pi:
  harness: pi
  command: ["pi"]
shell:
  harness: shell
  command: ["sh", "-c"]
"""

PROMPTS_YAML = """
delegation_guidance: delegate
dispatch_ack: ack
return_hint_all_succeeded: all good
return_hint_verification_disagreement: disagree
return_hint_budget_exhausted: budget hit
return_hint_hard_failure: hard failed
return_hint_cancelled_by_request: cancelled
budget_intervention: budget
"""


@pytest.fixture()
def queue(tmp_path: Path) -> Iterator[JobQueue]:
    q = JobQueue(tmp_path / "state.db")
    yield q
    q.close()


@pytest.fixture()
def config(tmp_path: Path) -> OrchestraConfig:
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "agent-catalog.yaml").write_text(ROLES_YAML, encoding="utf-8")
    (directory / "config.yaml").write_text(
        CONFIG_YAML.format(state_dir=tmp_path / "state"), encoding="utf-8"
    )
    (directory / "harnesses.yaml").write_text(HARNESSES_YAML, encoding="utf-8")
    (directory / "prompts.yaml").write_text(PROMPTS_YAML, encoding="utf-8")
    return load_orchestra_config(directory)


def _submit_and_run(
    queue: JobQueue,
    config: OrchestraConfig,
    state_dir: Path,
    *assignments: Assignment,
    commands: Sequence[tuple[str, ...]] = (),
    verifier_payload: tuple[str, ...] | None = None,
) -> str:
    submission = submit(state_dir, queue, config, SESSION, list(assignments))
    payloads = dict(submission.payloads)
    # Every directly-submitted job runs its own deterministic command; an
    # auto-verify follow-up, when Submit queues one, is always the run's last
    # job and takes the separate verifier payload.
    for job, command in zip(submission.jobs[: len(assignments)], commands):
        payloads[job.job_id] = command
    if verifier_payload is not None:
        payloads[submission.jobs[-1].job_id] = verifier_payload
    run(
        queue,
        state_dir,
        ShellHarness(),
        submission.run_id,
        global_limit=4,
        per_session_limit=4,
        payloads=payloads,
    )
    return submission.run_id
def test_full_success_journey(queue: JobQueue, config: OrchestraConfig, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("true",)],
        verifier_payload=("true",),
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert isinstance(result, AssembledReturn)
    assert result.category == "all_succeeded"
    assert result.hint == "all good"
    assert result.note == RUN_SCOPE_NOTE
    assert len(result.jobs) == 2
    builder, verifier = result.jobs
    assert builder.role == "builder"
    assert builder.status == "succeeded"
    assert builder.summary == "succeeded"
    assert verifier.role == "verifier"
    assert verifier.status == "succeeded"
    assert verifier.summary == "succeeded"
    # Verifier receives the builder's Task record as an input artifact reference.
    assert verifier.artifact_paths
    for path in verifier.artifact_paths:
        assert Path(path).exists()


def test_failed_verifier_command_is_execution_failure(queue: JobQueue, config: OrchestraConfig, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("true",)],
        verifier_payload=("false",),
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "hard_failure"
    assert result.hint == config.prompts["return_hint_hard_failure"]
    by_role = {job.role: job for job in result.jobs}
    assert by_role["builder"].summary == "succeeded"
    assert by_role["builder"].status == "succeeded"
    assert by_role["verifier"].status == "failed"
    assert by_role["verifier"].summary == "failed: exit status 1"


def test_budget_exhausted_preserves_child_response(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing", role="plain"),
        commands=[("false",)],
    )
    child_text = "failed: budget wrap-up (turn limit reached)"
    job_id = queue.list_jobs(run_id)[0].job_id
    append(state_dir, run_id, Response(
        job_id=job_id, timestamp="t", response=child_text, failure_category="budget_exhausted",
    ))

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "budget_exhausted"
    assert result.hint == "budget hit"
    assert result.jobs[0].summary == child_text


def test_budget_exhausted_report_omits_worker_task_status(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Delivered report of a budget-exhausted run omits the standalone marker.

    The builder hit its budget and its wrap-up handoff ends with a
    ``Task status: succeeded`` line. The recorded budget failure is the
    outcome: the delivered report presents the handoff WITHOUT that marker
    (no second verdict), keeps the recorded failure reason, the budget
    guidance hint, and the skipped verifier line; the raw Response record
    keeps the marker untouched.
    """
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("false",)],
        verifier_payload=("true",),
    )
    builder_id = queue.list_jobs(run_id)[0].job_id
    handoff = (
        "## Handoff\n"
        "Implemented the approved fix; focused tests pass.\n"
        "Remaining work: finish the trace.\n"
        "\n"
        "Task status: succeeded"
    )
    record_response(
        state_dir,
        run_id,
        builder_id,
        "failed: budget wrap-up (turn limit)",
        handoff,
        failure_category="budget_exhausted",
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "budget_exhausted"
    assert result.hint == "budget hit"  # existing budget guidance preserved
    by_role = {job.role: job for job in result.jobs}
    builder_block = by_role["builder"]
    assert builder_block.status == "failed"  # recorded outcome stands
    assert "Task status" not in builder_block.summary
    assert "failed: budget wrap-up (turn limit)" in builder_block.summary
    assert "Remaining work: finish the trace." in builder_block.summary
    verifier_block = by_role["verifier"]
    assert verifier_block.status == "skipped"
    assert verifier_block.summary == SKIPPED_LINE

    rendered = render_report_text(
        assemble_session(queue, state_dir, config.prompts, SESSION, [run_id])
    )
    assert "Task status" not in rendered
    assert "Remaining work: finish the trace." in rendered
    assert "budget hit" in rendered

    # Report-only omission: the raw recorded response keeps the marker.
    record = next(
        item
        for item in reversed(recall(state_dir, run_id))
        if isinstance(item, Response) and item.job_id == builder_id
    )
    assert "Task status: succeeded" in record.response


def test_mixed_budget_and_real_error_report_strips_only_budget_marker(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Marker omission is per-job by recorded category, not per-run.

    One run holds a hard-failed job whose returned text carries a Task
    status line (kept: it is not a budget failure) and a budget-exhausted
    job whose handoff marker is omitted.
    """
    state_dir = tmp_path / "state"
    hard_payload = ("sh", "-c", "echo 'Task status: blocked'; exit 1")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="hard job", role="plain"),
        Assignment(goal="budget job", role="plain"),
        commands=[hard_payload, ("false",)],
    )
    jobs = queue.list_jobs(run_id)
    budget_id = jobs[1].job_id
    record_response(
        state_dir,
        run_id,
        budget_id,
        "failed: budget wrap-up (turn limit)",
        "handoff continues later\n\nTask status: succeeded",
        failure_category="budget_exhausted",
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "budget_exhausted"
    by_status = {job.job_id: job for job in result.jobs}
    hard_block = by_status[jobs[0].job_id]
    assert hard_block.status == "failed"
    # Not a budget failure: the hard job's returned text is untouched.
    assert "Task status: blocked" in hard_block.summary
    budget_block = by_status[budget_id]
    assert budget_block.status == "failed"
    assert "Task status" not in budget_block.summary
    assert "handoff continues later" in budget_block.summary


def test_strip_task_status_matches_only_standalone_markers() -> None:
    """The shared marker matcher strips marker lines and nothing else."""
    from orchestra.task_status import strip_task_status

    text = (
        "## Handoff\n"
        "- Task status: succeeded\n"
        "Task status: banana\n"
        "ended with `Task status: succeeded` in the log\n"
        "Task status: failed"
    )
    stripped = strip_task_status(text)
    lines = stripped.splitlines()
    # Valid standalone markers are removed (markdown/presentation tolerated).
    assert "- Task status: succeeded" not in lines
    assert "Task status: succeeded" not in lines
    assert "Task status: failed" not in lines
    # Non-marker lines survive: unknown value and an in-prose mention.
    assert "Task status: banana" in lines
    assert "ended with `Task status: succeeded` in the log" in lines


def test_large_answer_resolved_in_results_from_output_file(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Results reads the full answer through the shared resolution function.

    The run record stays compact (the success marker) while the byte-exact
    answer lives only in the job's ``.output`` file; the assembled summary is
    that full answer, proving Results uses the one core resolution path rather
    than a copied-inline or CLI-side promotion.
    """
    state_dir = tmp_path / "state"
    payload = ("python3", "-c", "import sys; sys.stdout.write('x' * 100_000)")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="emit a large answer", role="plain"),
        commands=[payload],
    )

    (record,) = [
        item for item in recall(state_dir, run_id) if isinstance(item, Response)
    ]
    assert record.response == "succeeded"  # record kept compact, not the answer
    assert record.transcript is not None

    result = assemble(queue, state_dir, config.prompts, run_id)
    (job,) = result.jobs
    assert job.status == "succeeded"
    assert job.summary == "x" * 100_000  # resolved from the output file


def test_failure_with_skipped_dependent(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("sh", "-c", "echo boom; exit 1")],
        verifier_payload=("true",),
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "hard_failure"
    assert result.hint == "hard failed"
    builder, verifier = result.jobs
    assert builder.role == "builder"
    assert builder.status == "failed"
    # The shared answer resolution keeps the diagnostic reason first and then
    # the text the job actually returned before it failed.
    assert builder.summary == "failed: exit status 1\n\nboom"
    assert builder.summary.startswith("failed: exit status 1")
    assert verifier.role == "verifier"
    assert verifier.status == "skipped"
    assert verifier.summary == SKIPPED_LINE
    assert Path(builder.artifact_paths[0]).exists()


def test_uses_real_project_prompts(queue: JobQueue, config: OrchestraConfig, tmp_path: Path) -> None:
    real_prompts = load_prompts(resolve_config_dir() / PROMPTS_FILENAME)
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("true",)],
        verifier_payload=("true",),
    )

    result = assemble(queue, state_dir, real_prompts, run_id)

    assert result.category == "all_succeeded"
    assert result.hint == real_prompts["return_hint_all_succeeded"]
    assert result.hint.strip()


def test_single_role_success_hint_is_role_neutral(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """A run with no verifier must not get a hint claiming one succeeded."""
    real_prompts = load_prompts(resolve_config_dir() / PROMPTS_FILENAME)
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing", role="plain"),
        commands=[("true",)],
    )

    result = assemble(queue, state_dir, real_prompts, run_id)

    assert result.category == "all_succeeded"
    assert result.hint == real_prompts["return_hint_all_succeeded"]
    assert "verifier" not in result.hint.lower()
    assert "builder" not in result.hint.lower()


def test_deterministic(queue: JobQueue, config: OrchestraConfig, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="do the thing"),
        commands=[("true",)],
        verifier_payload=("true",),
    )

    first = assemble(queue, state_dir, config.prompts, run_id)
    second = assemble(queue, state_dir, config.prompts, run_id)
    assert first == second


def test_multistep_chain_has_ordered_job_boundaries(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Any 2+-job chain assembles as ordered, individually labeled steps.

    Uses two plain jobs chained by a prerequisite (no verifier, no
    role-specific path) so structural separation is proven as a universal
    property: each job is a delimited step carrying its own step ordinal,
    job id, role, status, summary, and artifact references, and an upstream
    job always precedes its follow-up.
    """
    state_dir = tmp_path / "state"
    first = submit(
        state_dir,
        queue,
        config,
        SESSION,
        [Assignment(goal="first step", role="plain")],
    )
    (first_job,) = queue.list_jobs(first.run_id)
    run(
        queue,
        state_dir,
        ShellHarness(),
        first.run_id,
        global_limit=4,
        per_session_limit=4,
        payloads={first_job.job_id: ("sh", "-c", "echo one")},
    )
    second = submit(
        state_dir,
        queue,
        config,
        SESSION,
        [
            Assignment(
                goal="second step",
                role="plain",
                prerequisites=(first_job.job_id,),
            )
        ],
    )
    (second_job,) = queue.list_jobs(second.run_id)
    run(
        queue,
        state_dir,
        ShellHarness(),
        second.run_id,
        global_limit=4,
        per_session_limit=4,
        payloads={second_job.job_id: ("sh", "-c", "echo two")},
    )

    # Consolidate both runs into one session return: a 2-job chain.
    session = assemble_session(
        queue,
        state_dir,
        config.prompts,
        SESSION,
        [first.run_id, second.run_id],
    )
    assert len(session.jobs) == 2
    upstream, follow_up = session.jobs
    # Distinct, core-supplied boundary data per step.
    assert upstream.job_id == first_job.job_id
    assert follow_up.job_id == second_job.job_id
    assert upstream.job_id != follow_up.job_id
    assert upstream.step < follow_up.step
    # Step ordering preserves prerequisite order: upstream precedes follow-up.
    assert [job.step for job in session.jobs] == sorted(job.step for job in session.jobs)
    # Each step carries its own summary and its own artifact reference.
    for job in session.jobs:
        assert job.summary.strip()
        assert job.artifact_paths
        for path in job.artifact_paths:
            assert Path(path).exists()
    # The hint is a single value for the whole return, not stored per job.
    assert session.hint == config.prompts["return_hint_all_succeeded"]


def test_unknown_run_is_loud(queue: JobQueue, config: OrchestraConfig, tmp_path: Path) -> None:
    with pytest.raises(ResultsError, match="unknown run"):
        assemble(queue, tmp_path / "state", config.prompts, "nope")


def test_non_terminal_run_is_loud(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    submission = submit(
        state_dir, queue, config, SESSION, [Assignment(goal="do the thing")]
    )

    with pytest.raises(ResultsError, match="not terminal"):
        assemble(queue, state_dir, config.prompts, submission.run_id)


# ---------------------------------------------------------------------------
# Semantic verdict: a verifier that exits 0 (hard queue status = succeeded)
# but whose response text contains a non-success Verdict line must NOT
# produce an all_succeeded endorsement.  The hard status is preserved; only
# the report category and rendered text reflect the prose disagreement.
# ---------------------------------------------------------------------------


def test_verifier_prose_verdict_fail_is_semantic_disagreement(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Normal-exit verifier reporting Verdict: fail → not all_succeeded.

    The verifier exits 0 so its hard queue status is 'succeeded', but its
    stdout contains 'Verdict: fail' with findings. The assembled category
    must reflect the disagreement, hard statuses are preserved, and the
    rendered report must display the reported verdict conspicuously without
    a misleading whole-run endorsement.
    """
    state_dir = tmp_path / "state"
    verifier_cmd = (
        "sh",
        "-c",
        (
            "printf 'Status: complete\\nVerdict: fail\\n\\n"
            "Build has 3 critical issues:\\n- null deref\\n- OOM path\\n- race'\n"
        ),
    )
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    # Hard queue statuses are preserved: both jobs are 'succeeded'.
    by_role = {job.role: job for job in result.jobs}
    assert by_role["builder"].status == "succeeded"
    assert by_role["verifier"].status == "succeeded"

    # Category must NOT be all_succeeded; the prose verdict disagrees.
    assert result.category != "all_succeeded"
    assert result.category == "verification_disagreement"

    # Hint must not endorse blind trust.
    assert "trust" not in result.hint.lower()

    # Rendered report displays the reported verdict and findings.
    rendered = render_report_text(
        assemble_session(
            queue, state_dir, config.prompts, SESSION, [run_id]
        )
    )
    # Verdict label appears in the rendered text.
    assert "reported verdict:" in rendered.lower()
    assert "fail" in rendered.lower()
    # The full findings are visible (not suppressed by all_succeeded).
    assert "null deref" in rendered


def test_verifier_heading_verdict_failed_is_semantic_disagreement(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """A heading-style FAILED verdict (exit 0) is caught by the shared parser.

    ``## Verification Verdict: FAILED`` is the form the colon-only extract_verdict
    never matched. The owner-approved broad line pairs verdict + fail*, so the
    advisory report category becomes verification_disagreement while both hard
    queue statuses stay 'succeeded' (no execution/status change).
    """
    state_dir = tmp_path / "state"
    verifier_cmd = (
        "sh",
        "-c",
        "printf '## Verification Verdict: FAILED\\n\\nfound 3 critical issues\\n'",
    )
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    by_role = {job.role: job for job in result.jobs}
    assert by_role["builder"].status == "succeeded"
    assert by_role["verifier"].status == "succeeded"
    assert result.category == "verification_disagreement"


def test_verifier_prose_verdict_pass_does_not_trigger_disagreement(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Verifier reporting Verdict: pass (exit 0) remains all_succeeded."""
    state_dir = tmp_path / "state"
    verifier_cmd = ("sh", "-c", "printf 'Status: complete\\nVerdict: pass\\n'")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "all_succeeded"


def test_verifier_pass_with_failure_counts_is_not_a_disagreement(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Reported bug: a readable PASS sharing its line with test counts.

    The real verifier line is '**Verdict: PASS** \u2014 the recorded gate
    (5 passed, 0 failed, 5 collected)'. The same-line `fail*` count is evidence
    about the suite, not a reported failure, so the advisory category stays
    all_succeeded while both hard queue statuses remain 'succeeded'.
    """
    state_dir = tmp_path / "state"
    verifier_cmd = (
        "sh",
        "-c",
        (
            "printf '**Verdict: PASS** \u2014 the recorded gate "
            "(5 passed, 0 failed, 5 collected)\\n'"
        ),
    )
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "all_succeeded"


def test_verifier_prose_verdict_na_does_not_trigger_disagreement(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Neutral/absent verdict (Verdict: n/a) remains all_succeeded."""
    state_dir = tmp_path / "state"
    verifier_cmd = ("sh", "-c", "printf 'Status: complete\\nVerdict: n/a\\n'")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    assert result.category == "all_succeeded"


def test_verifier_unknown_verdict_not_invented_as_pass(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Unknown verdict text is NOT treated as pass — it is non-success."""
    state_dir = tmp_path / "state"
    verifier_cmd = ("sh", "-c", "printf 'Verdict: maybe\\n\\nNot sure about this'\n")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    result = assemble(queue, state_dir, config.prompts, run_id)

    # Unknown verdict is non-success → semantic disagreement.
    assert result.category == "verification_disagreement"


# ---------------------------------------------------------------------------
# reports_failure: the advisory reported-failure read must look ONLY at a job's
# authoritative final answer (the same Response/``resolve_answer`` the report
# uses). A native child session log (the live-view source / tool payload) is a
# separate artifact core never reads here, so native tool-result text that
# carries the same owner-broad fail line must NOT drive reports_failure or the
# report category. These cases use real Submit/dispatcher runs, real artifacts
# files, and real native session JSONL bytes.
# ---------------------------------------------------------------------------

# Exact bytes the broad reported-failure rule matches, planted in the native
# child-session tool-result payload (NOT in any job's authoritative final answer).
_NATIVE_FAIL_BYTES = "VERDICT FAILURE emitted by a tool in the child session"


def _write_native_session_log(
    state_dir: Path, run_id: str, job_id: str, fail_text: str
) -> Path:
    """Write a real Pi-style native session JSONL carrying a failing tool result.

    Mirrors the saved child-session format (header + message entries, a
    ``toolResult`` whose text holds the broad fail line) — the file a live
    view reads and the path a native harness records in a Response's
    ``transcript`` field. It is genuinely separate from the job's authoritative
    ``.output`` answer file.
    """
    path = state_dir / "artifacts" / run_id / f"native_orchestra-worker-{job_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        {"type": "header", "version": 3, "id": f"orchestra-worker-{job_id}"},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "running the test suite"}],
            },
        },
        {
            "type": "message",
            "message": {
                "role": "toolResult",
                "toolName": "bash",
                "content": [{"type": "text", "text": fail_text}],
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
    )
    return path


def _verifier_job(queue: JobQueue, run_id: str) -> Job:
    return next(job for job in queue.list_jobs(run_id) if job.role == "verifier")


def test_reports_failure_ignores_native_tool_payload_when_final_answer_clean(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """Clean final answer + native tool payload with a fail verdict → no failure.

    The verifier exits 0 and its authoritative final answer is clean, but a
    real native child-session log on disk carries the same-line broad fail
    bytes in a tool result. reports_failure reads only the final answer, so it
    stays False and the category stays all_succeeded: the new broad rule never
    inspects the tool payload.
    """
    state_dir = tmp_path / "state"
    verifier_cmd = ("sh", "-c", "printf 'All checks passed. Verdict: pass\\n'")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    verifier = _verifier_job(queue, run_id)
    assert verifier.status == "succeeded"

    # Plant a real native session log whose tool-result bytes match the broad
    # rule — the excluded tool-payload source, present on disk with exact bytes.
    native = _write_native_session_log(state_dir, run_id, verifier.job_id, _NATIVE_FAIL_BYTES)
    assert _NATIVE_FAIL_BYTES in native.read_text(encoding="utf-8")
    assert reports_failure_line(native.read_text(encoding="utf-8"))  # payload alone would flag

    # The authoritative final answer does NOT match, and reports_failure reads it.
    answer = resolve_answer(
        state_dir,
        run_id,
        next(
            r
            for r in recall(state_dir, run_id, verifier.job_id)
            if isinstance(r, Response)
        ),
    )
    assert not reports_failure_line(answer)
    assert reports_failure(state_dir, run_id, verifier) is False

    # And the assembled category is unaffected by the native tool payload.
    result = assemble(queue, state_dir, config.prompts, run_id)
    assert result.category == "all_succeeded"


def test_resolve_answer_reads_final_answer_not_transcript_pointer_body(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """The transcript field is a path; resolve_answer never reads its body.

    A Response whose authoritative inline answer is clean but whose
    ``transcript`` points at a native session log full of the broad fail bytes
    resolves to the clean inline answer. This verifies the field-path semantics
    and that reports_failure's source is the final answer, not the tool payload.
    """
    state_dir = tmp_path / "state"
    verifier_cmd = ("sh", "-c", "printf 'All checks passed. Verdict: pass\\n'")
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )
    verifier = _verifier_job(queue, run_id)
    clean = "All checks passed. Verdict: pass"

    native = _write_native_session_log(state_dir, run_id, verifier.job_id, _NATIVE_FAIL_BYTES)

    # A crafted Response: clean inline final answer, transcript = native log PATH
    # (pointer field holds a path to real failing bytes, never the body inline).
    record = Response(
        job_id=verifier.job_id,
        timestamp="t",
        response=clean,
        transcript=str(native),
    )
    resolved = resolve_answer(state_dir, run_id, record)
    assert resolved == clean  # pointer target body is never the source
    assert not reports_failure_line(resolved)
    # The pointer target itself would match — proving the exclusion is meaningful.
    assert reports_failure_line(native.read_text(encoding="utf-8"))


def test_reports_failure_true_on_final_answer_broad_line_status_unchanged(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """A verifier whose FINAL ANSWER carries the broad fail line → advisory True.

    reports_failure is advisory: the job's hard queue status stays 'succeeded'
    (exit 0), the category becomes the advisory verification_disagreement, and
    the builder's own clean answer keeps reports_failure False (per-job scope).
    """
    state_dir = tmp_path / "state"
    verifier_cmd = (
        "sh",
        "-c",
        "printf 'VERDICT FAILURE: build broke in 3 places\\n\\nsee findings\\n'",
    )
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    verifier = _verifier_job(queue, run_id)
    assert verifier.status == "succeeded"  # advisory only: hard status unchanged
    assert reports_failure(state_dir, run_id, verifier) is True

    result = assemble(queue, state_dir, config.prompts, run_id)
    assert result.category == "verification_disagreement"

    # Per-job scope: the clean builder answer is not flagged.
    builder = next(job for job in queue.list_jobs(run_id) if job.role == "builder")
    assert reports_failure(state_dir, run_id, builder) is False


def test_reports_failure_matches_final_answer_quoted_or_negated_fail_verdict(
    queue: JobQueue, config: OrchestraConfig, tmp_path: Path
) -> None:
    """The owner-broad rule is intentional: quotes/fences/negation still match.

    A final answer that quotes or negates the fail verdict (a same-line verdict
    + fail token) still trips reports_failure and the advisory disagreement —
    the documented heuristic does NOT exclude quotes, fences, or negation.
    """
    state_dir = tmp_path / "state"
    # Fenced + quoted + negated wording; the verdict and fail tokens share one line.
    verifier_cmd = (
        "sh",
        "-c",
        "printf '```\\n\"Verdict: this is NOT a failure, ignore the VERDICT FAILURE quote\"\\n```\\n'",
    )
    run_id = _submit_and_run(
        queue,
        config,
        state_dir,
        Assignment(goal="implement feature"),
        commands=[("true",)],
        verifier_payload=verifier_cmd,
    )

    verifier = _verifier_job(queue, run_id)
    assert verifier.status == "succeeded"
    assert reports_failure(state_dir, run_id, verifier) is True

    result = assemble(queue, state_dir, config.prompts, run_id)
    assert result.category == "verification_disagreement"
