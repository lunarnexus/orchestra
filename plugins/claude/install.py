"""Install this checkout's plugin with Claude Code's own installer.

``claude plugin install`` registers this directory as a local marketplace and
enables the plugin for the user. Claude Code then loads ``host/`` in place, so
the running plugin is always this checkout's. Claude Code owns the settings it
writes, repeat installs, and refusing to replace another checkout's plugin.
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from orchestra.plugins import plugin_root

ROOT = plugin_root().parent
MARKETPLACE = Path(__file__).resolve().parent


class InstallError(Exception):
    """Raised when the installation cannot proceed; the message is user-facing."""


def register(subparser: argparse.ArgumentParser) -> None:
    """Register this bundle's init handler on core's subparser."""
    subparser.set_defaults(handler=install_host)


def install_host(args: argparse.Namespace) -> None:
    """Run Claude Code's installer on this checkout's marketplace."""
    if not (ROOT / ".venv" / "bin" / "python").is_file():
        raise InstallError("checkout environment not prepared; run ./orchestra once first")
    command = ["claude", "plugin", "install", "orchestra", "--marketplace", str(MARKETPLACE)]
    try:
        result = subprocess.run(command, check=False)
    except FileNotFoundError:
        raise InstallError("the claude command was not found on PATH; install Claude Code first") from None
    if result.returncode != 0:
        raise InstallError("Claude Code did not install the plugin; its reason is above")
    print("Start a new Claude Code session, then verify with /orch doctor.")
