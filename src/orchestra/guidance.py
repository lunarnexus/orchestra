"""Guidance for Orchestra 2.

Selects configured advice for acknowledgements and returns. Pure functions
over job outcomes and the prompt key map: no LLM calls, no log parsing, no
role-keyed hint sections, and no condition expression language. Missing
prompt content raises :class:`GuidanceError`; there are no defaults or
fallbacks.

Report categories use this precedence. The functions in this module classify
hard job outcomes; Results additionally examines reported verifier assessments
when assembling a report from response text:

1. ``budget_exhausted`` — some job failed and its dispatcher-recorded
   outcome reason marks a budget wrap-up (turn limit or soft timeout).
2. ``verification_disagreement`` — some verifier-role job failed while a
   builder-style prerequisite of it succeeded, OR a verifier-role job
   succeeded (hard status) but its response text reports a non-success
   verdict (semantic/prose disagreement).
3. ``hard_failure`` — some job failed for any other reason.
4. ``cancelled_by_request`` — every failed job's dispatcher-recorded reason
   marks a requested stop (no budget wrap-up, no other failure cause), so
   the run was stopped at the owner's request rather than erroring.
5. ``all_succeeded`` — nothing failed and no prose verdict disagrees
   (skipped jobs never ran and do not count; they are reported factually
   by Results).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from orchestra.config import (
    ACK_PROMPT_KEY,
    RETURN_CATEGORIES,
    _return_hint_key,
)
from orchestra.queue import Job, JobQueue

ALL_SUCCEEDED = "all_succeeded"
VERIFICATION_DISAGREEMENT = "verification_disagreement"
BUDGET_EXHAUSTED = "budget_exhausted"
HARD_FAILURE = "hard_failure"
CANCELLED_BY_REQUEST = "cancelled_by_request"

# Role names classifying prerequisite/follow-up pairs. The catalog convention
# defines exactly one auto-enabled verifier role; its name is "verifier", and
# builder-style work roles are named "builder".
VERIFIER_ROLE = "verifier"
BUILDER_ROLE = "builder"

# A dispatcher-recorded outcome reason containing this mark indicates a
# budget wrap-up (turn limit or soft timeout), never a plain crash.
BUDGET_REASON_MARK = "budget wrap-up"

# A dispatcher-recorded outcome reason containing this mark indicates the job
# was terminated because a stop was requested for its run (the dispatcher
# records the mark through the harness at execution stop). It is never a
# timeout, crash, or exit-status failure, and never inferred from generic
# termination wording.
CANCEL_REASON_MARK = "cancelled by request"

# Verdict classification: a response text's Verdict: line (if present) is a
# *reported assessment*, not an authoritative execution status. Only these
# values are treated as a success endorsement; any other non-neutral value
# is a non-success (semantic failure). Unknown values are NOT invented as
# pass.
SUCCESS_VERDICTS: frozenset[str] = frozenset(
    {"complete", "completed", "done", "pass", "passed", "success"}
)
NEUTRAL_VERDICTS: frozenset[str] = frozenset(
    {"none", "n/a", "na", "not applicable"}
)

# Pattern matching the Verdict: line convention from return format schemas.
# Supports optional markdown bold/italic markers around the label and captures
# ONLY a recognized verdict VALUE: either the multi-word neutral phrase
# ``not applicable`` (case-insensitive) or a single verdict token (letters and
# slash). The verdict vocabulary is decided by SUCCESS_VERDICTS/NEUTRAL_VERDICTS,
# not by position, so a recognized token is never extended into an arbitrary
# trailing prose word (e.g. ``PASS with observations`` keeps only ``PASS``);
# emphasis closers, parentheticals and explanatory prose after the value are
# naturally excluded because the capture stops at the first non-token character.
_VERDICT_RE = re.compile(
    r"^[\*_ ]*[Vv]erdict[\*_ ]*:\s*[\*_ ]*((?i:not applicable|[A-Za-z][A-Za-z/]*))",
    re.MULTILINE,
)

# Owner-approved broad reported-failure pattern. ANY single line of a final
# response that mentions a verdict together with a ``fail*`` token (case-
# insensitive) is a reported-failure CANDIDATE. This catches heading- and
# emphasis-styled forms the colon-only ``_VERDICT_RE`` never matched (e.g.
# ``## Verification Verdict: FAILED``). It stays deliberately broad: both
# tokens must fall on the SAME line (a verdict on one line and an unrelated
# ``fail`` on another do not match), and fenced or negated wording is not
# special-cased away. :func:`is_semantic_failure` decides a candidate line by
# the verdict value written ON THAT LINE when the colon parser can read it, and
# falls back to this pairing only for lines whose verdict value it cannot read.
# This is a narrow reported-verdict heuristic for the advisory report and the
# live-view footer/retention only -- it never changes an authoritative queue
# status, outcome, dependency release, or any execution/verification semantics.
_FAILURE_LINE_RE = re.compile(r"^(?=.*verdict)(?=.*fail)", re.IGNORECASE | re.MULTILINE)


class GuidanceError(ValueError):
    """Raised when guidance content is missing or a category is unknown."""


def _verdict_value(match: re.Match[str] | None) -> str | None:
    """Normalize a ``_VERDICT_RE`` match: lowercased value, None if neutral."""
    if match is None:
        return None
    value = match.group(1).strip().lower()
    if not value or value in NEUTRAL_VERDICTS:
        return None
    return value


def extract_verdict(text: str) -> str | None:
    """Extract the reported verdict from a job response text.

    Returns the lowercased verdict value, or None when no Verdict: line is
    present or the verdict is neutral (n/a, none, etc.).  The returned value
    is a *reported assessment* label, never an authoritative execution status.
    """
    return _verdict_value(_VERDICT_RE.search(text))


def reports_failure_line(text: str) -> bool:
    """True when any single line pairs a verdict mention with a ``fail*`` token.

    The one shared owner-broad reported-failure matcher (see
    :data:`_FAILURE_LINE_RE`). Both tokens must appear on the same line,
    case-insensitive; ``fail`` matches FAIL/FAILED/FAILING/FAILURE. This is
    matching only -- it applies no verdict precedence; :func:`is_semantic_failure`
    owns the reported-failure decision. It is the single source of the heuristic
    so live view reuses it instead of carrying its own regex.
    """
    return _FAILURE_LINE_RE.search(text) is not None


def is_semantic_failure(text: str) -> bool:
    """Return True when a response text reports a non-success verdict.

    Each line that pairs a verdict mention with a ``fail*`` token is a reported
    failure, EXCEPT where that same line states a verdict value the colon parser
    can read: the value written on the line decides that line, so a readable
    success verdict is not overturned by ``fail*`` prose or test counts sharing
    the line (``**Verdict: PASS** -- 5 passed, 0 failed``). Clearing one line
    never clears another, so a genuine failing line the parser cannot read
    (``## Verification Verdict: FAILED``) still reports a failure after an
    earlier success. With no failing line left, the first colon verdict decides:
    non-neutral and outside the success set is a failure, unknown values are NOT
    invented as pass, and an absent or neutral verdict reports no failure.
    """
    for line in text.splitlines():
        if _FAILURE_LINE_RE.match(line) is None:
            continue
        verdict = _verdict_value(_VERDICT_RE.match(line))
        if verdict is None or verdict not in SUCCESS_VERDICTS:
            return True
    verdict = extract_verdict(text)
    if verdict is None:
        return False
    return verdict not in SUCCESS_VERDICTS


def derive_return_category(
    queue: JobQueue,
    run_id: str,
    categories: Mapping[str, str],
) -> str:
    """Categorize a finished run using its recorded failure categories."""
    jobs = queue.list_jobs(run_id)
    if not jobs:
        raise GuidanceError(f"run {run_id!r} has no jobs")
    return categorize(jobs, categories)


def categorize(
    jobs: Sequence[Job],
    categories: Mapping[str, str],
) -> str:
    """Choose one hint from recorded causes, never from returned prose."""
    causes = {categories.get(job.job_id, HARD_FAILURE) for job in jobs if job.status == "failed"}
    if not causes:
        return ALL_SUCCEEDED
    if BUDGET_EXHAUSTED in causes:
        return BUDGET_EXHAUSTED
    if causes - {VERIFICATION_DISAGREEMENT, CANCELLED_BY_REQUEST}:
        return HARD_FAILURE
    if VERIFICATION_DISAGREEMENT in causes:
        return VERIFICATION_DISAGREEMENT
    return CANCELLED_BY_REQUEST


def return_hint(prompts: Mapping[str, str], category: str) -> str:
    """Return the configured hint line for one return category; loud if missing."""
    if category not in RETURN_CATEGORIES:
        raise GuidanceError(f"unknown return category {category!r}")
    key = _return_hint_key(category)
    hint = prompts.get(key)
    if not isinstance(hint, str) or not hint.strip():
        raise GuidanceError(f"prompts are missing required return hint '{key}'")
    return hint


def acknowledgement(prompts: Mapping[str, str]) -> str:
    """Return the dispatch acknowledgement text; loud if missing."""
    ack = prompts.get(ACK_PROMPT_KEY)
    if not isinstance(ack, str) or not ack.strip():
        raise GuidanceError(f"prompts are missing required '{ACK_PROMPT_KEY}'")
    return ack
