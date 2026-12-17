"""Install this bundle's Hermes host plugin into a Hermes profile's plugins directory.

Hermes-specific installation lives with the bundle that owns it: the host
plugin source is this bundle's ``host`` directory (the ``plugin.yaml``
manifest plus the ``register(ctx)`` entry), the destination is the selected
Hermes profile's plugins directory (``HERMES_HOME`` or ``~/.hermes``, or
``<home>/profiles/<name>`` for ``-p <name>``), and an ``install.json`` record
written beside the installed copy pins this checkout's root and dedicated
interpreter, so the installed plugin always invokes Python from this
checkout's project-local environment. Replacing an existing installation
requires ``--force``.

The bundle installs by Hermes' documented local placement — a directory
dropped into the profile's ``plugins/`` folder with a ``plugin.yaml`` and
Python code — because ``hermes plugins install`` clones Git sources, which an
uncommitted checkout directory is not. Activation is the documented
``hermes plugins enable`` step the installer reports but never performs, so
installing changes no config on its own and grants no plugin permissions.

This module is the bundle half of ``orchestra init``. Core discovers it by
convention and hands it the subparser named ``hermes``; :func:`register` adds
this bundle's own flags and handler there, so no core module names Hermes.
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
HERMES_HOME_ENV = "HERMES_HOME"
# The installed plugin's name: the manifest name Hermes enables and lists by.
PLUGIN_NAME = "orchestra-hermes"
INSTALL_MARKER = "install.json"


def default_hermes_home() -> Path:
    raw = os.environ.get(HERMES_HOME_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".hermes"


def hermes_plugin_target(profile: str | None = None, home: Path | None = None) -> Path:
    """The installed plugin's directory in the selected profile's home.

    ``-p <name>`` resolves like Hermes profiles on disk: names are stored
    lowercased under ``profiles/<name>/`` and ``default`` is the root home.
    """
    base = home if home is not None else default_hermes_home()
    if profile is None:
        return base / "plugins" / PLUGIN_NAME
    canon = profile.strip().lower()
    if not canon or "/" in canon or "\\" in canon or ".." in canon:
        raise InstallError(f"invalid Hermes profile name: {profile!r}")
    if canon == "default":
        return base / "plugins" / PLUGIN_NAME
    return base / "profiles" / canon / "plugins" / PLUGIN_NAME


def register(subparser: argparse.ArgumentParser) -> None:
    """Register this bundle's init flags and handler on core's subparser."""
    subparser.add_argument(
        "-p",
        "--profile",
        default=None,
        help="install into this Hermes profile (default: the selected Hermes home)",
    )
    subparser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing installation",
    )
    subparser.set_defaults(handler=install_host)


def install_host(args: argparse.Namespace) -> Path:
    """Run this bundle's init command and report where it installed."""
    target = install_hermes(profile=args.profile, force=args.force)
    scope = f" -p {args.profile}" if args.profile else ""
    print(f"Installed Orchestra Hermes host plugin at {target}")
    print(f"Activate it with: hermes{scope} plugins enable {PLUGIN_NAME}")
    return target


def install_hermes(
    profile: str | None = None, force: bool = False, source_root: Path | None = None
) -> Path:
    """Install the Hermes host plugin and return the installation directory."""
    root = (source_root or ROOT).resolve()
    source = root / "plugins" / "hermes" / "host"
    if not (source / "plugin.yaml").is_file() or not (source / "__init__.py").is_file():
        raise InstallError(f"Hermes host plugin source not found: {source}")
    python = root / ".venv" / "bin" / "python"
    if not python.is_file():
        raise InstallError(
            "checkout environment not prepared; run ./orchestra once first"
        )
    target = hermes_plugin_target(profile)
    if target.exists():
        if not force:
            raise InstallError(
                f"host plugin already installed at {target}; pass --force to replace it"
            )
        shutil.rmtree(target)
    shutil.copytree(source, target)
    (target / INSTALL_MARKER).write_text(
        json.dumps({"root": str(root), "python": str(python)}, indent=2) + "\n",
        encoding="utf-8",
    )
    return target