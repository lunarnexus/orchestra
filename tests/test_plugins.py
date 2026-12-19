"""Behavior tests for the Orchestra 2 plugin discovery helper.

Discovery is the whole trust boundary for a drop-in plugin: one checkout-relative
directory, one fixed entry file per bundle, loaded once per process. These tests
pin that behavior only. They build throwaway bundles under ``tmp_path``; no
routing, harness construction, or shipped bundle is involved.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType

import pytest

from orchestra import plugins


def make_bundle(root: Path, name: str, marker: str, log: Path | None = None) -> Path:
    """Write one plugin bundle under *root* and return its directory.

    The bundle is a directory holding a sibling module and the fixed entry file;
    the entry reads its sibling by relative import, which is the convention every
    bundle follows. When *log* is given the entry appends its marker to it at
    import time, so a test can count how often the bundle actually executed.
    """
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "shared.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    lines = ["from pathlib import Path", "", "from .shared import MARKER", "", "SEEN = MARKER"]
    if log is not None:
        lines.append(f"Path({str(log)!r}).open('a', encoding='utf-8').write(MARKER + chr(10))")
    (bundle / "plugin.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bundle


def marker_of(module: ModuleType) -> str:
    value = vars(module)["SEEN"]
    assert isinstance(value, str)
    return value


def test_default_root_is_the_checkout_plugins_directory() -> None:
    module_file = Path(plugins.__file__).resolve()
    assert plugins.plugin_root() == module_file.parents[2] / plugins.PLUGIN_DIRNAME


def test_each_bundle_loads_once_per_process(tmp_path: Path) -> None:
    root = tmp_path / plugins.PLUGIN_DIRNAME
    log = tmp_path / "imports.log"
    make_bundle(root, "alpha", "ALPHA", log)
    make_bundle(root, "beta", "BETA", log)

    first = plugins._discover(root)
    second = plugins._discover(root)

    assert sorted(first) == ["alpha", "beta"]
    assert first["alpha"] is second["alpha"]
    assert first["beta"] is second["beta"]
    assert log.read_text(encoding="utf-8").splitlines() == ["ALPHA", "BETA"]


def test_sibling_imports_stay_isolated_between_bundles(tmp_path: Path) -> None:
    root = tmp_path / plugins.PLUGIN_DIRNAME
    make_bundle(root, "alpha", "ALPHA")
    make_bundle(root, "beta", "BETA")

    found = plugins._discover(root)

    assert marker_of(found["alpha"]) == "ALPHA"
    assert marker_of(found["beta"]) == "BETA"


def test_same_bundle_name_under_different_roots_stays_distinct(tmp_path: Path) -> None:
    first_root = tmp_path / "first" / plugins.PLUGIN_DIRNAME
    second_root = tmp_path / "second" / plugins.PLUGIN_DIRNAME
    make_bundle(first_root, "alpha", "ALPHA")
    make_bundle(second_root, "alpha", "BETA")

    first = plugins._discover(first_root)
    second = plugins._discover(second_root)

    assert marker_of(first["alpha"]) == "ALPHA"
    assert marker_of(second["alpha"]) == "BETA"
    assert first["alpha"] is not second["alpha"]


def test_working_directory_decoy_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoy = tmp_path / "decoy"
    make_bundle(decoy / plugins.PLUGIN_DIRNAME, "evil", "EVIL")
    (decoy / "pyproject.toml").write_text('[project]\nname = "decoy"\n', encoding="utf-8")
    poison = tmp_path / "poison.txt"
    entry = decoy / plugins.PLUGIN_DIRNAME / "evil" / "plugin.py"
    entry.write_text(
        "from pathlib import Path\n"
        f"Path({str(poison)!r}).write_text('LOADED', encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(decoy)

    assert plugins.plugin_root() != decoy / plugins.PLUGIN_DIRNAME
    assert "evil" not in plugins.discover()
    assert not poison.exists()

    # Naming that directory is the only way it is ever considered.
    assert sorted(plugins._discover(decoy / plugins.PLUGIN_DIRNAME)) == ["evil"]
    assert poison.read_text(encoding="utf-8") == "LOADED"


def test_discovery_does_not_mutate_sys_path(tmp_path: Path) -> None:
    root = tmp_path / plugins.PLUGIN_DIRNAME
    make_bundle(root, "alpha", "ALPHA")

    before = list(sys.path)
    plugins._discover(root)

    assert sys.path == before


def test_only_directories_with_the_fixed_entry_are_plugins(tmp_path: Path) -> None:
    root = tmp_path / plugins.PLUGIN_DIRNAME
    make_bundle(root, "beta", "BETA")
    (root / "notaplugin").mkdir()
    (root / "notes.txt").write_text("stray", encoding="utf-8")

    assert sorted(plugins._discover(root)) == ["beta"]


def test_missing_root_discovers_nothing(tmp_path: Path) -> None:
    assert plugins._discover(tmp_path / "absent") == {}


def test_returned_mapping_does_not_expose_the_cache(tmp_path: Path) -> None:
    root = tmp_path / plugins.PLUGIN_DIRNAME
    make_bundle(root, "alpha", "ALPHA")

    found = plugins._discover(root)
    found.clear()

    assert sorted(plugins._discover(root)) == ["alpha"]
