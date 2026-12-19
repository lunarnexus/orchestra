"""Discover Orchestra plugins from the one trusted directory.

A plugin is one immediate subdirectory of ``<checkout root>/plugins`` holding the
fixed entry file ``plugin.py``. Nothing else is a plugin: the root is never
searched for by walking the working directory, no manifest describes a bundle,
and no version is declared. Every bundle gets its own Python package named for
its resolved path, so a bundle's relative imports resolve to its own siblings and
two bundles — including two bundles sharing a directory name under different
roots — can never see each other's modules. The command surface a discovered
bundle invokes is :mod:`orchestra.plugin_interface`.

Discovery is lightweight and runs at most once per resolved root per process: a
bundle executes on first discovery and every later discovery returns the modules
already loaded. ``sys.path`` is never modified, so loading a bundle cannot change
how the rest of the process imports anything.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

# The single trusted directory, beside the source tree this module ships in.
PLUGIN_DIRNAME = "plugins"
# The one file that makes a directory a plugin.
PLUGIN_ENTRY_FILENAME = "plugin.py"
# Package namespace keeping every bundle's identity distinct in ``sys.modules``.
PACKAGE_PREFIX = "_orchestra_plugin_"

# Loaded entry modules by plugin name, per resolved root, for this process.
_loaded: dict[Path, dict[str, ModuleType]] = {}


def plugin_root() -> Path:
    """The trusted plugins directory: ``<checkout root>/plugins``.

    Derived from this module's own installed location, the same way the installer
    derives the checkout root, so the answer does not depend on the working
    directory or on which project the process was started in.
    """
    return Path(__file__).resolve().parents[2] / PLUGIN_DIRNAME


def discover() -> dict[str, ModuleType]:
    """Return each discovered plugin's loaded entry module, keyed by name."""
    return _discover(plugin_root())


def _discover(root: Path) -> dict[str, ModuleType]:
    """Discover from *root*, loading a root's bundles only on first call.

    Internal seam: the trusted root is :func:`plugin_root`, and only tests point
    discovery somewhere else.
    """
    resolved = root.resolve()
    found = _loaded.get(resolved)
    if found is None:
        found = _load_root(resolved)
        _loaded[resolved] = found
    return dict(found)


def _load_root(root: Path) -> dict[str, ModuleType]:
    found: dict[str, ModuleType] = {}
    if not root.is_dir():
        return found
    for bundle in sorted(root.iterdir()):
        if not (bundle / PLUGIN_ENTRY_FILENAME).is_file():
            continue
        found[bundle.name] = _load_bundle(bundle)
    return found


def _load_bundle(bundle: Path) -> ModuleType:
    """Load *bundle*'s entry file as a submodule of a package named for it.

    The package carries no ``__init__`` of its own; it exists only to give the
    bundle its own module search path, which is what makes the entry's relative
    sibling imports resolve inside this bundle.

    The name is derived from the bundle's resolved path, not just its directory
    name, because ``sys.modules`` identity is what keeps two bundles apart: two
    bundles called ``alpha`` under different roots must not share one identity.
    """
    resolved = bundle.resolve()
    digest = hashlib.sha256(str(resolved).encode()).hexdigest()[:12]
    name = f"{PACKAGE_PREFIX}{bundle.name}_{digest}"
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [str(bundle)]
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    entry = PLUGIN_ENTRY_FILENAME.removesuffix(".py")
    return importlib.import_module(f"{name}.{entry}")
