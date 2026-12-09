"""Local installer for Orchestra 2 host plugins.

Currently supports ``init pi``: installs the Pi host extension into the
configured Pi agent directory. Core keeps only the ``init`` argument surface;
the Pi-specific installation is delegated to the pi bundle's own ``install``
module, reached through plugin discovery the same way the worker is loaded.
Replacing an existing installation requires ``--force``.
"""

from __future__ import annotations

import argparse
import importlib
import sys

from orchestra.plugins import discover


def _pi_install_module():
    """The pi bundle's install module, loaded through plugin discovery."""
    return importlib.import_module(f"{discover()['pi'].__package__}.install")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra init", description="Install Orchestra 2 host plugins"
    )
    subparsers = parser.add_subparsers(dest="host", required=True)
    pi = subparsers.add_parser("pi", help="install the Pi host extension")
    pi.add_argument(
        "--force",
        action="store_true",
        help="replace an existing installation",
    )
    args = parser.parse_args(argv)
    module = _pi_install_module()
    try:
        target = module.install_pi(force=args.force)
    except module.InstallError as exc:
        print(f"orchestra init: {exc}", file=sys.stderr)
        return 1
    print(f"Installed Orchestra Pi extension at {target}")
    print("Verify inside Pi with the /orch doctor command.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
