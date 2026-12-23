"""Behavior tests for the guidance module, including submit+dispatcher journeys."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from orchestra.artifacts import Response, recall
from orchestra.config import OrchestraConfig, load_orchestra_config
from orchestra.dispatcher import run
from orchestra.guidance import (
    ALL_SUCCEEDED,
    BUDGET_EXHAUSTED,
    BUILDER_ROLE,
    CANCELLED_BY_REQUEST,
    HARD_FAILURE,
    VERIFICATION_DISAGREEMENT,
    VERIFIER_ROLE,
    GuidanceError,
    acknowledgement,
    derive_return_category,
    extract_verdict,
    is_semantic_failure,
    reports_failure_line,
    return_hint,
)
from orchestra.harness import Budgets, CommandJob, Handle, Outcome
from orchestra.queue import JobQueue
from orchestra.submit import Assignment, submit

PROMPTS = {
    "delegation_guidance": "delegate",
    "dispatch_ack": "Assignment accepted; do not poll.",
    "return_hint_all_succeeded": "all good",
    "return_hint_verification_disagreement": "disagree",
    "return_hint_budget_exhausted": "budget hit",
    "return_hint_hard_failure": "hard failed",
    "return_hint_cancelled_by_request": "cancelled",
    "budget_intervention": "wrap up now",
}

ROLES_YAML = """
default_role: runner
model_limits:
  "m1":
    concurrency: 3
roles:
  builder:
    enabled: true
    dispatch_hint: Return builder changes.
    harness_config: pi
    model: "m1"
    env: {}
    skills: []
    auto_verify: false
  verifier:
    enabled: internal
    dispatch_hint: Return verdict and evidence.
    harness_config: pi
    model: "m1"
    env: {}
    skills: []
    auto_verify: false
  runner:
    enabled: true
    dispatch_hint: Return runner output.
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
"""


@pytest.fixture()
def queue(tmp_path: Path) -> Iterator[JobQueue]:
    q = JobQueue(tmp_path / "unit.db")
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
    (directory / "prompts.yaml").write_text(
        "\n".join(f"{k}: {v}" for k, v in PROMPTS.items()) + "\n", encoding="utf-8"
    )
    return load_orchestra_config(directory)


def _add(
    queue: JobQueue,
    run_id: str,
    role: str,
    prerequisites: tuple[str, ...] = (),
) -> str:
    job = queue.add_job(
        run_id=run_id,
        parent_session="sess",
        role=role,
        model="m",
        prerequisites=prerequisites,
    )
    return job.job_id


def test_all_succeeded_when_every_job_succeeded(queue: JobQueue) -> None:
    run_id = "r1"
    job_id = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "succeeded")
    assert derive_return_category(queue, run_id, {}) == ALL_SUCCEEDED


def test_skipped_jobs_do_not_break_all_succeeded(queue: JobQueue, tmp_path: Path) -> None:
    """Skipped jobs never ran; with nothing failed the run is all_succeeded.

    The queue produces skipped jobs only as dependents of a failure, which
    would itself be a failed job and dominate the category. To isolate the
    rule, this test exercises the same terminal mix (succeeded + skipped,
    nothing failed) directly on the real queue database.
    """
    run_id = "r2"
    first = _add(queue, run_id, BUILDER_ROLE)
    second = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(first, "succeeded")
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(second, "succeeded")
    connection = sqlite3.connect(tmp_path / "unit.db")
    try:
        connection.execute("UPDATE jobs SET status = 'skipped' WHERE job_id = ?", (first,))
        connection.commit()
    finally:
        connection.close()
    assert queue.get_job(first).status == "skipped"
    assert derive_return_category(queue, run_id, {}) == ALL_SUCCEEDED


def test_hard_failure_on_builder_failure(queue: JobQueue) -> None:
    run_id = "r3"
    job_id = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "failed")
    assert derive_return_category(queue, run_id, {}) == HARD_FAILURE


def test_verifier_execution_error_is_not_disagreement(queue: JobQueue) -> None:
    run_id = "r4"
    builder = _add(queue, run_id, BUILDER_ROLE)
    verifier = _add(queue, run_id, VERIFIER_ROLE, prerequisites=(builder,))
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(builder, "succeeded")
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(verifier, "failed")
    assert derive_return_category(queue, run_id, {}) == HARD_FAILURE
    assert derive_return_category(queue, run_id, {verifier: VERIFICATION_DISAGREEMENT}) == VERIFICATION_DISAGREEMENT


def test_verifier_failure_without_succeeded_prerequisite_is_hard(queue: JobQueue) -> None:
    run_id = "r5"
    job_id = _add(queue, run_id, VERIFIER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "failed")
    assert derive_return_category(queue, run_id, {}) == HARD_FAILURE


def test_budget_exhausted_by_recorded_reason(queue: JobQueue) -> None:
    run_id = "r6"
    job_id = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "failed")
    reasons = {job_id: BUDGET_EXHAUSTED}
    assert derive_return_category(queue, run_id, reasons) == BUDGET_EXHAUSTED


def test_budget_exhausted_wins_over_other_failure(queue: JobQueue) -> None:
    run_id = "r7"
    other = _add(queue, run_id, BUILDER_ROLE)
    budget = _add(queue, run_id, BUILDER_ROLE)
    for job_id in (other, budget):
        queue.claim_next(global_limit=4, per_session_limit=4)
        queue.complete_job(job_id, "failed")
    reasons = {budget: BUDGET_EXHAUSTED, other: HARD_FAILURE}
    # Documented precedence: budget_exhausted > hard_failure.
    assert derive_return_category(queue, run_id, reasons) == BUDGET_EXHAUSTED


def test_cancelled_by_request_when_every_failure_carries_stop_mark(queue: JobQueue) -> None:
    """A requested stop explains every failure: a cancellation, not hard_failure."""
    run_id = "rc1"
    job_id = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "failed")
    reasons = {job_id: CANCELLED_BY_REQUEST}
    assert derive_return_category(queue, run_id, reasons) == CANCELLED_BY_REQUEST


def test_cancelled_verifier_after_successful_builder_is_cancellation(
    queue: JobQueue,
) -> None:
    """A deliberately cancelled verifier after a successful builder is a
    cancellation, never verification_disagreement: the stop mark is filtered
    BEFORE the disagreement check."""
    run_id = "rc2"
    builder = _add(queue, run_id, BUILDER_ROLE)
    verifier = _add(queue, run_id, VERIFIER_ROLE, prerequisites=(builder,))
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(builder, "succeeded")
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(verifier, "failed")
    reasons = {verifier: CANCELLED_BY_REQUEST}
    assert derive_return_category(queue, run_id, reasons) == CANCELLED_BY_REQUEST


def test_budget_exhausted_wins_over_cancellation(queue: JobQueue) -> None:
    """A budget wrap-up is never relabeled by a stop mark (existing budget
    precedence is preserved)."""
    run_id = "rc3"
    budget = _add(queue, run_id, BUILDER_ROLE)
    stopped = _add(queue, run_id, BUILDER_ROLE)
    for job_id in (budget, stopped):
        queue.claim_next(global_limit=4, per_session_limit=4)
        queue.complete_job(job_id, "failed")
    reasons = {
        budget: BUDGET_EXHAUSTED,
        stopped: CANCELLED_BY_REQUEST,
    }
    assert derive_return_category(queue, run_id, reasons) == BUDGET_EXHAUSTED


def test_genuine_failure_plus_cancellation_stays_hard_failure(queue: JobQueue) -> None:
    """One real failure (nonzero exit) plus one cancelled job keeps the
    failure headline: the cancellation never hides a genuine failure."""
    run_id = "rc4"
    crashed = _add(queue, run_id, BUILDER_ROLE)
    stopped = _add(queue, run_id, BUILDER_ROLE)
    for job_id in (crashed, stopped):
        queue.claim_next(global_limit=4, per_session_limit=4)
        queue.complete_job(job_id, "failed")
    reasons = {
        crashed: HARD_FAILURE,
        stopped: CANCELLED_BY_REQUEST,
    }
    assert derive_return_category(queue, run_id, reasons) == HARD_FAILURE


def test_hard_timeout_is_not_a_cancellation(queue: JobQueue) -> None:
    """The shared hard-timeout wording carries no stop mark, so a timed-out
    job stays hard_failure and is never called a requested cancellation."""
    run_id = "rc5"
    job_id = _add(queue, run_id, BUILDER_ROLE)
    queue.claim_next(global_limit=4, per_session_limit=4)
    queue.complete_job(job_id, "failed")
    reasons = {job_id: "failed: terminated (hard timeout or cancellation)"}
    assert derive_return_category(queue, run_id, reasons) == HARD_FAILURE


def test_empty_run_is_loud(queue: JobQueue) -> None:
    with pytest.raises(GuidanceError, match="has no jobs"):
        derive_return_category(queue, "missing-run", {})


def test_return_hint_each_category() -> None:
    for category, expected in (
        (ALL_SUCCEEDED, "all good"),
        (VERIFICATION_DISAGREEMENT, "disagree"),
        (BUDGET_EXHAUSTED, "budget hit"),
        (HARD_FAILURE, "hard failed"),
        (CANCELLED_BY_REQUEST, "cancelled"),
    ):
        assert return_hint(PROMPTS, category) == expected


def test_return_hint_missing_category_is_loud() -> None:
    without = {k: v for k, v in PROMPTS.items() if k != "return_hint_hard_failure"}
    with pytest.raises(GuidanceError, match="return_hint_hard_failure"):
        return_hint(without, HARD_FAILURE)


def test_return_hint_unknown_category_is_loud() -> None:
    with pytest.raises(GuidanceError, match="unknown return category"):
        return_hint(PROMPTS, "no_such_category")


def test_acknowledgement_present_and_missing() -> None:
    assert acknowledgement(PROMPTS) == "Assignment accepted; do not poll."
    with pytest.raises(GuidanceError, match="dispatch_ack"):
        acknowledgement({})


class _ScenarioHandle:
    """Handle for :class:`_ScenarioHarness`; nothing is ever launched."""

    on_launch: Callable[[int, float | None], None] | None = None


class _ScenarioHarness:
    """Deterministic agent harness reporting one canned outcome per job.

    It stands in for a real agent runtime so the journeys still exercise the
    supported submission path -- Submit's gate and assembled prompt, the queue,
    and the dispatcher's recorded outcome -- with no host, no model, and no
    external command. What varies between scenarios is exactly what a runtime
    reports: success, a plain failure, or a budget-limited wrap-up.
    """

    def __init__(self, outcome: Outcome) -> None:
        self._outcome = outcome

    def new_handle(self) -> Handle:
        return _ScenarioHandle()

    def execute(
        self, job: CommandJob, budgets: Budgets, handle: Handle | None = None
    ) -> Outcome:
        return self._outcome

    def terminate(self, handle: Handle, reason: str | None = None) -> None:
        return None


def _outcome(
    *,
    success: bool,
    output: str = "",
    reason: str | None = None,
    failure_category: str | None = None,
) -> Outcome:
    """One canned runtime outcome; a failure names its own recorded cause."""
    return Outcome(
        success=success,
        exit_status=0 if success else 1,
        output=output,
        error="",
        started_at=0.0,
        finished_at=1.0,
        reason=reason,
        failure_category=failure_category,
    )


def _dispatch(config: OrchestraConfig, queue: JobQueue, outcome: Outcome) -> str:
    """Submit one normal agent assignment and execute it deterministically."""
    submission = submit(
        config.runtime.state_dir,
        queue,
        config,
        "sess-main",
        [Assignment(goal="run", role="runner")],
    )
    run(
        queue,
        config.runtime.state_dir,
        _ScenarioHarness(outcome),
        submission.run_id,
        global_limit=4,
        per_session_limit=4,
        payloads=dict(submission.payloads),
    )
    return submission.run_id


def _recorded_categories(state_dir: Path, run_id: str) -> dict[str, str]:
    """The failure categories the dispatcher recorded for this run's jobs.

    Guidance categorizes a run from recorded causes, so the journeys read the
    same persisted categories Results reads instead of reconstructing them.
    """
    categories: dict[str, str] = {}
    for record in recall(state_dir, run_id):
        if isinstance(record, Response) and record.failure_category is not None:
            categories[record.job_id] = record.failure_category
    return categories


def test_integration_success_derives_all_succeeded_hint(
    tmp_path: Path, config: OrchestraConfig
) -> None:
    queue = JobQueue(tmp_path / "ok.db")
    try:
        run_id = _dispatch(config, queue, _outcome(success=True, output="the work is done"))
        category = derive_return_category(
            queue, run_id, _recorded_categories(config.runtime.state_dir, run_id)
        )
        assert category == ALL_SUCCEEDED
        assert return_hint(PROMPTS, category) == "all good"
    finally:
        queue.close()


def test_integration_failure_derives_hard_failure_hint(
    tmp_path: Path, config: OrchestraConfig
) -> None:
    queue = JobQueue(tmp_path / "bad.db")
    try:
        run_id = _dispatch(config, queue, _outcome(success=False, output="boom"))
        category = derive_return_category(
            queue, run_id, _recorded_categories(config.runtime.state_dir, run_id)
        )
        assert category == HARD_FAILURE
        assert return_hint(PROMPTS, category) == "hard failed"
    finally:
        queue.close()


def test_integration_budget_wrap_up_reason_derives_budget_exhausted_hint(
    tmp_path: Path, config: OrchestraConfig
) -> None:
    queue = JobQueue(tmp_path / "budget.db")
    try:
        run_id = _dispatch(
            config,
            queue,
            # Exactly what a budget-limited plugin reports: a failed outcome
            # whose reason marks the wrap-up and whose recorded category is the
            # budget one, carried separately from the text it returned.
            _outcome(
                success=False,
                output="partial work",
                reason="budget wrap-up: turn limit reached",
                failure_category=BUDGET_EXHAUSTED,
            ),
        )
        category = derive_return_category(
            queue, run_id, _recorded_categories(config.runtime.state_dir, run_id)
        )
        assert category == BUDGET_EXHAUSTED
        assert return_hint(PROMPTS, category) == "budget hit"
    finally:
        queue.close()


# ---------------------------------------------------------------------------
# Unit tests for prose verdict extraction (reported assessment, not hard status).
# ---------------------------------------------------------------------------


def test_extract_verdict_plain_line() -> None:
    text = "Status: complete\nVerdict: fail\n\nIssues found\n"
    assert extract_verdict(text) == "fail"


def test_extract_verdict_case_insensitive() -> None:
    assert extract_verdict("verdict: FAIL") == "fail"
    assert extract_verdict("Verdict: Pass") == "pass"


def test_extract_verdict_neutral_returns_none() -> None:
    assert extract_verdict("Verdict: n/a") is None
    assert extract_verdict("Verdict: none") is None
    assert extract_verdict("Verdict: NA") is None
    assert extract_verdict("Verdict: not applicable") is None


def test_extract_verdict_absent_returns_none() -> None:
    assert extract_verdict("just some text\nno verdict here") is None


def test_extract_verdict_success_values() -> None:
    for v in ("complete", "completed", "done", "pass", "passed", "success"):
        assert extract_verdict(f"Verdict: {v}") == v


def test_is_semantic_failure_on_fail() -> None:
    assert is_semantic_failure("Status: complete\nVerdict: fail\n") is True


def test_is_semantic_failure_on_unknown_not_invented_as_pass() -> None:
    assert is_semantic_failure("Verdict: maybe\n") is True


def test_is_semantic_failure_false_on_success() -> None:
    assert is_semantic_failure("Verdict: pass\n") is False
    assert is_semantic_failure("Verdict: complete\n") is False


def test_is_semantic_failure_false_on_neutral() -> None:
    assert is_semantic_failure("Verdict: n/a\n") is False


def test_is_semantic_failure_false_on_absent() -> None:
    assert is_semantic_failure("no verdict\n") is False


# --- owner-approved broad reported-failure line (shared parser) -------------
# A single line pairing a verdict mention with a fail* token (case-insensitive)
# is a reported-failure candidate, even in heading/emphasis forms the colon-only
# parser never matched. Both tokens must fall on the SAME line; a lone 'fail'
# without a verdict never matches. reports_failure_line is the raw matcher;
# is_semantic_failure lets a verdict value readable on that same line decide it.


def test_reports_failure_line_catches_heading_and_mixed_case() -> None:
    assert reports_failure_line("## Verification Verdict: FAILED") is True
    assert reports_failure_line("verdict: FAILING") is True
    assert reports_failure_line("**Verdict**: FAILURE") is True
    assert reports_failure_line("### Verdict — the build FAILED to build") is True
    assert reports_failure_line("Verdict: the run is a failure") is True


def test_reports_failure_line_both_orders_on_one_line() -> None:
    assert reports_failure_line("this failed, verdict pending") is True
    assert reports_failure_line("FAILURE on this verdict") is True


def test_reports_failure_line_tokens_on_different_lines_not_matched() -> None:
    assert reports_failure_line("the build failed\nstatus is unknown\nno verdict line") is False
    assert reports_failure_line("## Verification\nsomething failed here") is False


def test_reports_failure_line_generic_fail_without_verdict_not_matched() -> None:
    assert reports_failure_line("the test failed with 3 errors") is False
    assert reports_failure_line("failure\nfailure\nfailure") is False


def test_reports_failure_line_does_not_exclude_fenced_or_negated_forms() -> None:
    # Owner chose the broad rule deliberately: fenced or negated lines are NOT
    # special-cased away. A line carrying both tokens still counts.
    assert reports_failure_line("```\nVerdict: FAILED\n```") is True
    assert reports_failure_line("Verdict: not a failure is unlikely here") is True


def test_is_semantic_failure_true_on_heading_failed_verdict() -> None:
    # The colon-only extract_verdict never matched this form; the broad line wins.
    assert extract_verdict("## Verification Verdict: FAILED") is None
    assert is_semantic_failure("## Verification Verdict: FAILED") is True


def test_is_semantic_failure_readable_verdict_decides_its_own_line() -> None:
    # Precedence decision: a verdict value the colon parser can read ON the
    # failing line decides that line, so trailing prose that merely mentions
    # fail no longer overturns it. A line with no readable value is still
    # decided by the broad pairing (next test).
    assert is_semantic_failure("Verdict: PASS overall but the FINAL VERDICT is FAIL") is False


def test_is_semantic_failure_unreadable_verdict_line_still_fails() -> None:
    # A clearable line needs a readable value on THAT line: heading forms carry
    # none, and a readable success never clears a later failing line.
    assert is_semantic_failure("## Verification Verdict: FAILED") is True
    assert is_semantic_failure("**Verdict: PASS** (0 failed)\n## Final Verdict: FAILED") is True


def test_is_semantic_failure_success_neutral_unknown_preserved() -> None:
    # No fail token on any verdict line -> unchanged verdict semantics.
    assert is_semantic_failure("Verdict: pass\n") is False
    assert is_semantic_failure("Verdict: n/a\n") is False
    assert is_semantic_failure("Verdict: maybe\n") is True  # unknown non-success
    assert is_semantic_failure("no verdict here") is False


# --- formatted verdict: trailing explanation / Markdown emphasis -------------
# The verdict VALUE must be recognized independently of trailing Markdown
# emphasis closers (``**``) or explanatory prose. A recognized success value
# also decides its own reported-failure line, counts and prose included.


def test_extract_verdict_markdown_bold_trailing_explanation() -> None:
    # Exact real-run form: '**Verdict: PASS** — Builder output conforms...'
    text = "**Verdict: PASS** \u2014 Builder output conforms to spec"
    assert extract_verdict(text) == "pass"


def test_extract_verdict_emphasis_around_label() -> None:
    # '**Verdict:** PASS' — emphasis closes the label, value follows.
    assert extract_verdict("**Verdict:** PASS") == "pass"
    assert extract_verdict("__Verdict:__ passed") == "passed"


def test_extract_verdict_bold_standalone_no_trailing() -> None:
    # '**Verdict: PASS**' (no trailing prose) still works.
    assert extract_verdict("**Verdict: PASS**") == "pass"


def test_extract_verdict_trailing_parenthetical() -> None:
    # 'Verdict: PASS (all conformance checks pass)' — parenthetical ignored.
    assert extract_verdict("Verdict: PASS (all conformance checks pass)") == "pass"


def test_extract_verdict_trailing_explanation_no_markdown() -> None:
    # Verdict word followed by explanatory prose (no emphasis closers).
    assert extract_verdict("Verdict: PASS -- all checks passed") == "pass"


def test_extract_verdict_word_boundary_not_prefix() -> None:
    # 'passenger' is NOT 'pass' (word boundary respected).
    assert extract_verdict("Verdict: passenger") == "passenger"
    assert is_semantic_failure("Verdict: passenger") is True


def test_is_semantic_failure_false_on_formatted_pass() -> None:
    # Formatted PASS with explanation must NOT be a semantic failure. A
    # recognized success token followed by explanatory prose keeps its verdict
    # (``completed`` + the trailing adverb ``successfully`` is still a success).
    assert is_semantic_failure("**Verdict: PASS** \u2014 conforms") is False
    assert is_semantic_failure("**Verdict:** PASS") is False
    assert is_semantic_failure("Verdict: completed successfully") is False


def test_is_semantic_failure_pass_with_test_counts_is_not_a_failure() -> None:
    # Regression for the reported false disagreement: a readable PASS is not
    # overturned by same-line test counts or failure prose -- those describe the
    # suite, not a second verdict.
    assert is_semantic_failure("**Verdict: PASS** \u2014 no failures") is False
    assert is_semantic_failure(
        "**Verdict: PASS** \u2014 the recorded gate (5 passed, 0 failed, 5 collected)"
    ) is False
    assert is_semantic_failure("Verdict: PASS \u2014 1 failed") is False


# --- reported bug: recognized verdict token must not absorb trailing prose ---
# Root-cause regression for ``Verdict: PASS with observations`` (the exact real
# verifier form). The optional second-word group that "fixed" markdown closers
# still swallowed the following prose word (``pass with``), flipping a clear
# success into a reported failure. A recognized verdict VALUE is a single token
# (or the multi-word neutral phrase); trailing explanatory prose is never part
# of the verdict. The broad same-line matcher is untouched; a readable value on
# the line decides it.


def test_extract_verdict_pass_with_trailing_prose_is_not_a_failure() -> None:
    # The reported bug, verbatim: bare 'Verdict:' + PASS + space-prose.
    text = "Verdict: PASS with observations"
    assert extract_verdict(text) == "pass"
    assert is_semantic_failure(text) is False
    assert reports_failure_line(text) is False


# Every SUCCESS token with an explanatory suffix must classify as success. The
# suffix deliberately includes lowercase prose that the old optional-second-word
# group would have absorbed (short gap) and multi-word prose (long gap).
@pytest.mark.parametrize(
    "token",
    ["complete", "completed", "done", "pass", "passed", "success"],
)
@pytest.mark.parametrize(
    "suffix",
    [
        " with observations",  # short gap: single lowercase prose word
        " with a couple of minor observations noted inline",  # long gap prose
        " -- all conformance checks passed",
        " for the scoped change",
    ],
)
def test_extract_verdict_success_token_never_absorbs_trailing_prose(
    token: str, suffix: str
) -> None:
    text = f"Verdict: {token}{suffix}"
    assert extract_verdict(text) == token
    assert is_semantic_failure(text) is False


@pytest.mark.parametrize("token", ["complete", "completed", "done", "pass", "passed", "success"])
@pytest.mark.parametrize("suffix", [" (all checks pass)", " (**all good**)", " \u2014 conforms"])
def test_extract_verdict_success_token_markdown_and_parenthetical_suffix(
    token: str, suffix: str
) -> None:
    # Markdown emphasis closers / parentheticals after the token are prose too.
    text = f"Verdict: {token}{suffix}"
    assert extract_verdict(text) == token
    assert is_semantic_failure(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "Verdict: not applicable",
        "Verdict: Not Applicable",
        "Verdict: NOT APPLICABLE",
        "**Verdict:** Not Applicable",
        "Verdict: Not applicable (out of scope)",
    ],
)
def test_extract_verdict_multiword_neutral_across_casing_and_formatting(
    text: str
) -> None:
    # The multi-word neutral phrase must be recognized regardless of casing or
    # markdown/parenthetical formatting -- never reduced to 'not' (failure).
    assert extract_verdict(text) is None
    assert is_semantic_failure(text) is False


@pytest.mark.parametrize(
    "token",
    ["maybe", "passenger", "inconclusive", "partial", "unknown"],
)
def test_extract_verdict_unknown_token_still_reports_failure(token: str) -> None:
    # A word beginning with a success prefix (passenger) or an unknown verdict is
    # never invented as pass; it stays a semantic failure.
    assert extract_verdict(f"Verdict: {token}") == token
    assert is_semantic_failure(f"Verdict: {token}") is True
