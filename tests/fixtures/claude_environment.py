"""A prepared Orchestra checkout and orchestrator skill for Claude Code tests."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def prepared_checkout(target: Path) -> Path:
    """Copy this checkout's code to *target* with the environment ./orchestra prepares.

    The plugin runs only its own checkout's ``.venv``; here that is this interpreter.
    """
    for name in ("src", "plugins"):
        shutil.copytree(
            REPO_ROOT / name, target / name,
            ignore=shutil.ignore_patterns("__pycache__", "node_modules"),
        )
    python = target / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    return target


def lead_skill(config: Path) -> Path:
    """Give the orchestrator a skill in *config* and return its file."""
    catalog = config / "agent-catalog.yaml"
    catalog.write_text(
        catalog.read_text(encoding="utf-8").replace(
            "roles:\n", "roles:\n  orchestrator:\n    skills: [lead]\n"
        ),
        encoding="utf-8",
    )
    skill = config / "skills" / "lead" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: lead\ndescription: d\n---\nLEAD-SKILL\n", encoding="utf-8")
    return skill
