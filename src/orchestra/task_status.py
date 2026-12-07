"""Task status protocol shared by Submit and the dispatcher."""

from __future__ import annotations

import re

TASK_STATUSES = ("succeeded", "failed", "blocked", "incomplete")
TASK_STATUS_PROMPT = (
    "End your final answer with a line in the form `Task status: succeeded`. "
    f"Choose exactly one value: {', '.join(TASK_STATUSES[:-1])}, or {TASK_STATUSES[-1]}. "
    "Put your evidence, blocker, or handoff above that line."
)

_STATUS_LINE = re.compile(r"^task[ \t]+status[ \t]*:[ \t]*(.*)$", re.IGNORECASE)
_MARKDOWN_PREFIX = re.compile(r"^(?:#{1,6}|[-+*]|\d+[.)])[ \t]+")


def task_status(answer: str) -> str | None:
    """Read an explicit status line, tolerating presentation but not other values."""
    statuses = set()
    for line in answer.splitlines():
        line = _MARKDOWN_PREFIX.sub("", line.strip())
        match = _STATUS_LINE.fullmatch(line.replace("**", "").replace("__", "").strip("` "))
        if match is not None:
            statuses.add(match[1].strip(" \t`*_").casefold())
    if len(statuses) == 1:
        value = statuses.pop()
        if value in TASK_STATUSES:
            return value
    return None
