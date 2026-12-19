"""Local installer for Orchestra 2 host plugins.

Core owns only the ``init`` argument surface. It discovers bundles and gives
each bundle that ships its own ``install.py`` the subparser named for that
bundle, so every installable plugin gets ``orchestra init <bundle>`` without
core naming any runtime. A bundle's installer registers its own flags and
handler on the subparser it is handed, prints its own success output, and
raises ``InstallError`` for a user-facing failure, which core reports on stderr
with exit status 1. A bundle without an ``install.py`` gets no init
subcommand; replacing an existing installation is the installer's own
decision, expressed through whatever flag it registers.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import sys
from types import ModuleType

from orchestra.plugins import discover

# The optional bundle-local module that registers a bundle's init command.
INSTALL_MODULE = "install"


def _installer_module(bundle: ModuleType) -> ModuleType | None:
    """The bundle's ``install`` module, or ``None`` when it ships none."""
    name = f"{bundle.__package__}.{INSTALL_MODULE}"
    if importlib.util.find_spec(name) is None:
        return None
    return importlib.import_module(name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra init", description="Install Orchestra 2 host plugins"
    )
    subparsers = parser.add_subparsers(dest="host", required=True)
    installers: dict[str, ModuleType] = {}
    for name, bundle in sorted(discover().items()):
        module = _installer_module(bundle)
        if module is None:
            continue
        installers[name] = module
        module.register(
            subparsers.add_parser(name, help=f"install the {name} host plugin")
        )
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except installers[args.host].InstallError as exc:
        print(f"orchestra init: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
