"""``orchestra init claude`` hands this checkout's plugin to Claude Code's installer.

A stand-in ``claude`` records its arguments; ``test_claude_installed_host.py`` runs
the real installer.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from orchestra import install, plugins


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    installer = install._installer_module(plugins.discover()["claude"])
    monkeypatch.setattr(installer, "ROOT", tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (tmp_path / "bin").mkdir()
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    return tmp_path


def _claude(checkout: Path, exit_code: int) -> Path:
    asked = checkout / "asked"
    claude = checkout / "bin" / "claude"
    claude.write_text(f'#!/bin/sh\necho "$@" > "{asked}"\nexit {exit_code}\n', encoding="utf-8")
    claude.chmod(0o755)
    return asked


def test_installs_from_this_checkout(checkout: Path) -> None:
    asked = _claude(checkout, 0)
    assert install.main(["claude"]) == 0
    marketplace = plugins.plugin_root() / "claude"
    assert asked.read_text().split() == [
        "plugin", "install", "orchestra", "--marketplace", str(marketplace)
    ]
    assert os.path.isfile(marketplace / ".claude-plugin" / "marketplace.json")


def test_failures_are_readable(checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert install.main(["claude"]) == 1
    assert "claude command was not found" in capsys.readouterr().err
    _claude(checkout, 1)
    assert install.main(["claude"]) == 1
    assert "did not install" in capsys.readouterr().err
    (checkout / ".venv" / "bin" / "python").unlink()
    assert install.main(["claude"]) == 1
    assert "run ./orchestra once" in capsys.readouterr().err
