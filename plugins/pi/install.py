"""Install this bundle's Pi host extension into the Pi agent directory.

Pi-specific installation lives with the bundle that owns it: the extension
source is this bundle's ``orchestra`` directory, the destination is the
configured Pi agent directory (``PI_CODING_AGENT_DIR`` or ``~/.pi/agent``), and
an ``install.json`` record written beside the installed extension pins this
checkout's root and dedicated interpreter, so the installed extension always
invokes Python from this checkout's project-local environment. Replacing an
existing installation requires ``--force``.

This module is the bundle half of ``orchestra init``. Core discovers it by
convention and hands it the subparser named ``pi``; :func:`register` adds this
bundle's own flags and handler there, so no core module names Pi.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path

from orchestra.plugins import plugin_root


class InstallError(Exception):
    """Raised when the installation cannot proceed; the message is user-facing.

    Defined here, beside the implementation that raises it, so callers reach
    the same class object whether this module is imported or ``python -m
    orchestra.install`` runs core as ``__main__``.
    """


# The checkout this bundle ships in; the installed record points at it.
ROOT = plugin_root().parent
PI_AGENT_DIR_ENV = "PI_CODING_AGENT_DIR"
INSTALL_MARKER = "install.json"


def default_pi_agent_dir() -> Path:
    raw = os.environ.get(PI_AGENT_DIR_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".pi" / "agent"


def pi_extension_target(agent_dir: Path | None = None) -> Path:
    return (agent_dir or default_pi_agent_dir()) / "extensions" / "orchestra"


def register(subparser: argparse.ArgumentParser) -> None:
    """Register this bundle's init flags and handler on core's subparser."""
    subparser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing installation",
    )
    subparser.set_defaults(handler=install_host)


def install_host(args: argparse.Namespace) -> Path:
    """Run this bundle's init command and report where it installed."""
    target = install_pi(force=args.force)
    print(f"Installed Orchestra Pi extension at {target}")
    print("Verify inside Pi with the /orch doctor command.")
    return target


def install_pi(force: bool = False, source_root: Path | None = None) -> Path:
    """Install the Pi extension and return the installation directory."""
    root = (source_root or ROOT).resolve()
    source = root / "plugins" / "pi" / "orchestra"
    if not (source / "index.ts").is_file():
        raise InstallError(f"Pi extension source not found: {source}")
    python = root / ".venv" / "bin" / "python"
    if not python.is_file():
        raise InstallError(
            "checkout environment not prepared; run ./orchestra once first"
        )
    target = pi_extension_target()
    if target.exists():
        if not force:
            raise InstallError(
                f"extension already installed at {target}; pass --force to replace it"
            )
        shutil.rmtree(target)
    shutil.copytree(source, target)
    (target / INSTALL_MARKER).write_text(
        json.dumps({"root": str(root), "python": str(python)}, indent=2) + "\n",
        encoding="utf-8",
    )
    return target