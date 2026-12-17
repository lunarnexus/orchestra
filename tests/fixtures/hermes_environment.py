"""Opt-in fixture for the real-Hermes tests.

Resolves the installed ``hermes`` executable (``ORCHESTRA_HERMES_BIN`` may
name an explicit absolute path; otherwise ``hermes`` from ``PATH``) and
pairs it with a caller-prepared, disposable test ``HERMES_HOME`` named by
``ORCHESTRA_HERMES_TEST_HOME``. ``child_env`` builds the one allowlist
environment both real tests launch their children with -- a pytest temp
``HOME``, ``HERMES_HOME``, and ``HERMES_DISABLE_LAZY_INSTALLS=1`` with no
ambient variable -- so the active profile, credentials, and shared caches are
never read or written.

Because the Hermes harness resolves the worker's interpreter from Hermes's own
install record, a run whose children get the temp ``HOME`` needs a record staged
in it, which ``stage_hermes_runtime`` writes. The home is per test, so a record
staged by one run cannot meet another.

The fixture provisions and launches nothing itself: the test home must
already be prepared, and once ``ORCHESTRA_HERMES_INTEGRATION`` opts in a
missing executable or an unset/invalid test home fails the run with one
clear prerequisite message -- there is no silent fallback.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest

INTEGRATION_ENV = "ORCHESTRA_HERMES_INTEGRATION"
BIN_ENV = "ORCHESTRA_HERMES_BIN"
TEST_HOME_ENV = "ORCHESTRA_HERMES_TEST_HOME"

# The repository root, so a launched child imports core from this checkout.
_REPO_ROOT = Path(__file__).resolve().parents[2]

# Truthy values for the opt-in variable, matching Hermes' own env parsing.
_OPT_IN = frozenset({"1", "true", "yes"})


@dataclass(frozen=True)
class HermesEnvironment:
    """The resolved runtime: the installed executable and the disposable homes."""

    #: The resolved Hermes executable (absolute).
    bin: Path
    #: The pytest temp ``HOME`` for launches.
    home: Path
    #: The caller-prepared disposable ``HERMES_HOME`` for launches.
    hermes_home: Path


def _resolve_bin() -> Path:
    """Resolve the Hermes executable: explicit absolute bin, else installed."""
    explicit = os.environ.get(BIN_ENV, "").strip()
    if explicit:
        candidate = Path(explicit)
        if not candidate.is_absolute():
            pytest.fail(f"{BIN_ENV} must be an absolute path, got: {explicit!r}")
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            pytest.fail(f"{BIN_ENV} names an unavailable Hermes executable: {explicit}")
        return candidate
    found = shutil.which("hermes")
    if found is None:
        pytest.fail(
            f"{INTEGRATION_ENV} is set but no Hermes executable is available: set {BIN_ENV} "
            "to an absolute path, or put the installed `hermes` on PATH"
        )
    return Path(found)


def _active_hermes_home() -> Path:
    """The real/default Hermes home, resolved the way Hermes resolves its root."""
    root = os.environ.get("HERMES_HOME", "").strip()
    if root:
        return Path(root).expanduser().resolve()
    return (Path.home() / ".hermes").resolve()


def _resolve_test_home() -> Path:
    """The supplied disposable test home, resolved and checked for disposability.

    Symlinks are resolved first, so a link escaping into the active Hermes
    home is rejected. The test home must be an existing directory (the
    caller prepared it) and must not be, contain, or sit inside the active
    Hermes home, so test state can never land in real profile territory.
    """
    raw = os.environ.get(TEST_HOME_ENV, "").strip()
    if not raw:
        pytest.fail(
            f"{INTEGRATION_ENV} is set but {TEST_HOME_ENV} is not: set it to an existing, "
            "disposable directory to serve as the test HERMES_HOME"
        )
    resolved = Path(raw).expanduser().resolve()
    if not resolved.is_dir():
        pytest.fail(f"{TEST_HOME_ENV} must name an existing directory, got: {raw}")
    active = _active_hermes_home()
    if resolved == active or active in resolved.parents or resolved in active.parents:
        pytest.fail(
            f"{TEST_HOME_ENV} resolves to {resolved}, which is not outside the active "
            f"Hermes home ({active}); point it at a disposable directory instead"
        )
    return resolved


@pytest.fixture()
def hermes_environment(tmp_path: Path) -> HermesEnvironment:
    """Resolve the installed Hermes runtime against a disposable test home.

    Per test, because a run's installs live under its ``HOME``: a record staged
    for one journey must not answer for another.
    """
    if os.environ.get(INTEGRATION_ENV, "").strip().lower() not in _OPT_IN:
        pytest.skip(f"real-Hermes tests are opt-in: set {INTEGRATION_ENV}=1 to run them")

    bin_path = _resolve_bin()
    test_home = _resolve_test_home()
    home = tmp_path / "hermes-user-home"
    home.mkdir(parents=True, exist_ok=True)
    return HermesEnvironment(bin=bin_path, home=home, hermes_home=test_home)


def stage_hermes_runtime(
    home: Path, *, install_id: str, environment: Path
) -> Path:
    """Stage one Hermes install record under ``home``, as Hermes writes it.

    The Hermes harness reads the worker's interpreter from
    ``<home>/.hermes/installs/<install>/facts.json`` and searches no other place,
    so a run whose children get this disposable ``HOME`` needs a record in it. The
    record only ever names an environment somebody actually has: the real
    installed one, or one a test built to fail for a controlled reason. Returns
    the interpreter the record names.
    """
    record_dir = home / ".hermes" / "installs" / install_id
    record_dir.mkdir(parents=True, exist_ok=True)
    (record_dir / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"environment": str(environment)}}}) + "\n",
        encoding="utf-8",
    )
    return environment / "bin" / "python3"


def child_env(
    env: HermesEnvironment,
    *,
    config_dir: Path,
    tmp_path: Path,
    base_url: str,
    model: str | None = None,
) -> dict[str, str]:
    """The whole allowlist environment every launched child gets for a run.

    Built from the resolved runtime and this run's scratch paths only, so no
    ambient variable passes through: no inherited credential, live Hermes
    profile, or shared cache location can reach the child. Native ``PATH``,
    ``HOME``, ``HERMES_HOME`` and the loopback ``OPENAI_*`` endpoint are always
    set; ``OPENAI_API_KEY`` is a test-only placeholder for the loopback model,
    not a credential. ``model``, when given, sets ``HERMES_INFERENCE_MODEL``
    (the controlled profile default a run diverges from its role model). Both
    real-Hermes tests build their child environment here so this safety-critical
    allowlist has a single source of truth.
    """
    launch = {
        "PATH": os.pathsep.join([str(env.bin.parent), "/usr/bin", "/bin"]),
        "HOME": str(env.home),
        "HERMES_HOME": str(env.hermes_home),
        "HERMES_DISABLE_LAZY_INSTALLS": "1",
        "ORCHESTRA_CONFIG": str(config_dir),
        "PYTHONPATH": str(_REPO_ROOT / "src"),
        # The child imports core from the checkout: keep the repo free of new
        # __pycache__ writes.
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(tmp_path / "tmp"),
        "OPENAI_BASE_URL": base_url,
        "OPENAI_API_KEY": "mock-key",
    }
    if model is not None:
        launch["HERMES_INFERENCE_MODEL"] = model
    return launch
