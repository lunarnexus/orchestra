"""Opt-in fixture for the installed-Pi host tests.

Resolves the real Pi runtime the installed-host journey drives: the ``pi``
executable from ``PATH``, the ``node`` executable the Pi launcher runs on,
and this checkout's dedicated ``.venv`` interpreter — the interpreter the
installer record must pin, so the installed extension can only launch this
checkout's core.

Launches get a pytest temp ``HOME`` so no ambient user profile is read or
written. The fixture provisions nothing: the agent directory, model config,
and Orchestra config are the test's own disposable scratch. Once
``ORCHESTRA_PI_INTEGRATION`` opts in, a missing executable or unprepared
checkout fails the run with one clear prerequisite message — there is no
silent fallback, and a skip is not passing evidence.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

INTEGRATION_ENV = "ORCHESTRA_PI_INTEGRATION"

# Truthy values for the opt-in variable, matching the Hermes fixture.
_OPT_IN = frozenset({"1", "true", "yes"})

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class PiEnvironment:
    """The resolved real-Pi runtime for an installed-host journey."""

    #: The real ``pi`` executable (absolute).
    pi_bin: Path
    #: The ``node`` executable the ``pi`` launcher runs (absolute).
    node_bin: Path
    #: This checkout's dedicated interpreter (absolute) — what the install
    #: record pins and the installed extension must therefore launch.
    python: Path
    #: The pytest temp ``HOME`` every launch gets.
    home: Path


def _resolve_pi_bin() -> Path:
    """Resolve the installed Pi executable from ``PATH``."""
    found = shutil.which("pi")
    if found is None:
        pytest.fail(
            f"{INTEGRATION_ENV} is set but no `pi` executable is on PATH; install "
            "Pi and put it on PATH to run the installed-Pi journey"
        )
    return Path(found)


def _resolve_node_bin() -> Path:
    """Resolve the node executable the Pi launcher script runs."""
    found = shutil.which("node")
    if found is None:
        pytest.fail(
            f"{INTEGRATION_ENV} is set but no `node` executable is on PATH; the Pi "
            "launcher cannot run without it"
        )
    return Path(found)


def _resolve_checkout_python() -> Path:
    """This checkout's dedicated interpreter, required by the install record."""
    python = REPO_ROOT / ".venv" / "bin" / "python"
    if not python.is_file():
        pytest.fail(
            f"{INTEGRATION_ENV} is set but this checkout's interpreter is not "
            f"prepared ({python}); run ./orchestra once first"
        )
    return python


@pytest.fixture(scope="session")
def pi_environment(tmp_path_factory: pytest.TempPathFactory) -> PiEnvironment:
    """Resolve the real Pi runtime against a disposable temp ``HOME``."""
    if os.environ.get(INTEGRATION_ENV, "").strip().lower() not in _OPT_IN:
        pytest.skip(f"installed-Pi tests are opt-in: set {INTEGRATION_ENV}=1 to run them")
    return PiEnvironment(
        pi_bin=_resolve_pi_bin(),
        node_bin=_resolve_node_bin(),
        python=_resolve_checkout_python(),
        home=tmp_path_factory.mktemp("pi-home"),
    )
