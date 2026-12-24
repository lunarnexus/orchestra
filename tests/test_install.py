"""Local launcher and installer behavior.

Two layers. The init surface is exercised in-process against throwaway
bundles, proving core adds one subcommand per bundle that ships an installer
and that each bundle owns its own flags. The shipped Pi installer is then
driven through real launcher subprocesses against a copy of this checkout in
a temporary directory; commands run in their own process group with a bounded
timeout that kills only that group.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest

from orchestra import install as core_install
from orchestra import plugins

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = REPO_ROOT / "orchestra"
INSTALL_TIMEOUT_SECONDS = 600.0
COMMAND_TIMEOUT_SECONDS = 60.0
IGNORED_COPY_NAMES = (
    ".git",
    ".codegraph",
    ".venv",
    "node_modules",
    "state",
    "logs",
    "build",
    "dist",
)


class BoundedTimeout(RuntimeError):
    """A bounded command exceeded its timeout and was killed."""


def run_bounded(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = COMMAND_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run argv in its own process group inside ``isolated_env()``; on
    timeout kill only that group."""
    process = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env else isolated_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = process.communicate()
        raise BoundedTimeout(
            f"command exceeded {timeout}s: {' '.join(argv)}; "
            f"stderr tail: {stderr[-2000:]}"
        ) from None
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def isolated_env(**overrides: str) -> dict[str, str]:
    """A subprocess environment routed only through the checkout under test.

    The owned routing inputs are dropped -- the markers this project's own code
    reads to decide *where* work runs or whether it may run at all:

    - ``PYTHONPATH`` resolves ``import orchestra``, and ``ORCHESTRA_CONFIG``
      resolves config and state (``src/orchestra/config/__init__.py``);
    - ``ORCHESTRA_DISPATCH_BUDGET`` is the reserved nested-dispatch marker
      (``src/orchestra/dispatch_guard.py``), also read by the Pi adapter to
      decide its tool surface.

    So a subprocess can only reach the checkout its own launcher or interpreter
    pins, and never inherits a claim that it is somebody else's dispatch child;
    explicit *overrides* still win. ``ORCHESTRA_TOOLS`` is not an environment
    input: the Pi adapter's tool names are a constant, read from nowhere else.
    """
    env = {key: value for key, value in os.environ.items()}
    env.pop("ORCHESTRA_CONFIG", None)
    env.pop("ORCHESTRA_DISPATCH_BUDGET", None)
    env.pop("PYTHONPATH", None)
    env.update(overrides)
    return env


# Stand-in bundle installers: each declares only its own flags, so a test can
# show the init surface comes from the bundles and not from core.
ATLAS_INSTALLER = '''
from __future__ import annotations

import argparse


class InstallError(Exception):
    pass


def register(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--region", default="local")
    subparser.set_defaults(handler=run)


def run(args: argparse.Namespace) -> None:
    print(f"atlas installed in {args.region}")
'''

BRUNO_INSTALLER = '''
from __future__ import annotations

import argparse


class InstallError(Exception):
    pass


def register(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--flavor", default="vanilla")
    subparser.set_defaults(handler=run)


def run(args: argparse.Namespace) -> None:
    print(f"bruno installed as {args.flavor}")
'''

SAGA_INSTALLER = '''
from __future__ import annotations

import argparse


class InstallError(Exception):
    pass


def register(subparser: argparse.ArgumentParser) -> None:
    subparser.set_defaults(handler=run)


def run(args: argparse.Namespace) -> None:
    raise InstallError("native host not found")
'''


def make_init_bundle(
    root: Path, name: str, installer: str | None = None
) -> Path:
    """Write one discovered bundle under *root*; *installer* is its ``install.py``.

    Passing ``None`` writes a bundle with only the fixed entry file, the shape
    of a plugin that has nothing to install into a native host.
    """
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "plugin.py").write_text(f'"""{name} bundle fixture."""\n', encoding="utf-8")
    if installer is not None:
        (bundle / "install.py").write_text(installer, encoding="utf-8")
    return bundle


@pytest.fixture
def init_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point plugin discovery at a throwaway plugins root for one test."""
    root = tmp_path / plugins.PLUGIN_DIRNAME
    root.mkdir()
    monkeypatch.setattr(plugins, "plugin_root", lambda: root)
    return root


def test_bundle_ships_its_own_flags_and_core_names_no_runtime(
    init_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two bundles, each declaring only its own flags: neither flag exists for
    # the other, and no core module knows either name.
    make_init_bundle(init_root, "atlas", ATLAS_INSTALLER)
    make_init_bundle(init_root, "bruno", BRUNO_INSTALLER)

    assert core_install.main(["atlas", "--region", "eu-west"]) == 0
    assert capsys.readouterr().out == "atlas installed in eu-west\n"

    assert core_install.main(["bruno", "--flavor", "citrus"]) == 0
    assert capsys.readouterr().out == "bruno installed as citrus\n"

    # Each bundle's flags are its own, so the other's flag is rejected.
    with pytest.raises(SystemExit) as exit_info:
        core_install.main(["atlas", "--flavor", "citrus"])
    assert exit_info.value.code == 2
    assert "unrecognized arguments: --flavor citrus" in capsys.readouterr().err


def test_bundle_without_an_installer_gets_no_init_subcommand(
    init_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_init_bundle(init_root, "quiet")

    with pytest.raises(SystemExit) as exit_info:
        core_install.main(["quiet"])

    assert exit_info.value.code == 2
    assert "invalid choice: 'quiet'" in capsys.readouterr().err


def test_bundle_install_failure_is_reported_as_a_core_init_error(
    init_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_init_bundle(init_root, "saga", SAGA_INSTALLER)

    assert core_install.main(["saga"]) == 1
    assert capsys.readouterr().err == "orchestra init: native host not found\n"


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real copy of this checkout with its environment prepared once."""
    source_dir = tmp_path_factory.mktemp("orchestra-source")
    dest = source_dir / "orchestra2"
    shutil.copytree(REPO_ROOT, dest, ignore=shutil.ignore_patterns(*IGNORED_COPY_NAMES))
    result = run_bounded(
        [str(dest / "orchestra"), "help"],
        cwd=tmp_path_factory.mktemp("elsewhere"),
        timeout=INSTALL_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    return dest


@pytest.fixture(scope="module")
def first_launcher_run(checkout: Path) -> subprocess.CompletedProcess[str]:
    """The initial launcher run (already performed by the checkout fixture)."""
    return run_bounded(
        [str(checkout / "orchestra"), "help"],
        cwd=checkout,
        timeout=COMMAND_TIMEOUT_SECONDS,
    )


def test_launcher_installs_package_and_runs_from_any_cwd(
    checkout: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    python = checkout / ".venv" / "bin" / "python"
    assert python.is_file()
    marker = checkout / ".venv" / "orchestra-launcher.json"
    assert marker.is_file()
    result = run_bounded(
        [str(python), "-c", "import orchestra; print('ok')"],
        cwd=tmp_path_factory.mktemp("anywhere"),
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_launcher_reinstall_skipped_when_dependencies_unchanged(
    first_launcher_run: subprocess.CompletedProcess[str],
) -> None:
    # The checkout fixture ran the launcher once (installing); this captured
    # run reused the prepared environment without reinstalling.
    assert "installing this project" not in first_launcher_run.stderr


def test_launcher_reinstalls_when_package_is_missing(checkout: Path) -> None:
    python = checkout / ".venv" / "bin" / "python"
    removed = run_bounded(
        [str(python), "-m", "pip", "uninstall", "-y", "--no-input", "orchestra"]
    )
    assert removed.returncode == 0, removed.stderr
    assert run_bounded([str(python), "-c", "import orchestra"]).returncode != 0

    result = run_bounded(
        [str(checkout / "orchestra"), "help"],
        cwd=checkout,
        timeout=INSTALL_TIMEOUT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    assert "installing this project" in result.stderr
    assert run_bounded([str(python), "-c", "import orchestra"]).returncode == 0


@pytest.fixture(scope="module")
def venv_python(checkout: Path) -> str:
    return str(checkout / ".venv" / "bin" / "python")


def _agent_dir_env(agent_dir: Path, checkout: Path) -> dict[str, str]:
    return isolated_env(PI_CODING_AGENT_DIR=str(agent_dir), ORCHESTRA_CONFIG=str(checkout))


@pytest.fixture(scope="module")
def pi_agent_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    agent_dir = tmp_path_factory.mktemp("pi-agent")
    (agent_dir / "settings.json").write_text('{"existing": true}\n', encoding="utf-8")
    other = agent_dir / "extensions" / "other"
    other.mkdir(parents=True)
    (other / "index.ts").write_text("export default () => {};\n", encoding="utf-8")
    return agent_dir


@pytest.fixture(scope="module")
def init_target(checkout: Path, pi_agent_dir: Path) -> Path:
    result = run_bounded(
        [str(checkout / "orchestra"), "init", "pi"],
        cwd=checkout,
        env=_agent_dir_env(pi_agent_dir, checkout),
    )
    assert result.returncode == 0, result.stderr
    target = pi_agent_dir / "extensions" / "orchestra"
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert record["root"] == str(checkout)
    assert Path(record["python"]) == checkout / ".venv" / "bin" / "python"
    assert (target / "index.ts").is_file()
    return target


def test_init_pi_installs_extension_and_preserves_existing_settings(
    init_target: Path, pi_agent_dir: Path
) -> None:
    assert (pi_agent_dir / "settings.json").read_text(encoding="utf-8") == '{"existing": true}\n'
    assert (pi_agent_dir / "extensions" / "other" / "index.ts").is_file()
    assert (init_target / "index.ts").is_file()


def test_init_pi_refuses_overwrite_without_force(
    checkout: Path, pi_agent_dir: Path
) -> None:
    target = pi_agent_dir / "extensions" / "orchestra"
    marker = target / "install.json"
    original = marker.read_text(encoding="utf-8")
    (target / "index.ts").write_text("// locally modified\n", encoding="utf-8")

    result = run_bounded(
        [str(checkout / "orchestra"), "init", "pi"],
        cwd=checkout,
        env=_agent_dir_env(pi_agent_dir, checkout),
    )
    assert result.returncode != 0
    assert "already installed" in result.stderr
    assert (target / "index.ts").read_text(encoding="utf-8") == "// locally modified\n"
    assert marker.read_text(encoding="utf-8") == original


def test_checkout_copy_survives_live_socket_in_ignored_runtime_dir(
    tmp_path: Path,
) -> None:
    # The checkout fixture copies this working tree; a running CodeGraph daemon
    # leaves a Unix socket under .codegraph, and copying that socket inode aborts
    # the copy before any install command runs. AF_UNIX paths are capped at 104
    # bytes, so the copied source tree sits directly under the system temp dir.
    dest = tmp_path / "dest"
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="orchestra-sock-") as short:
        source = Path(short) / "src"
        (source / ".codegraph").mkdir(parents=True)
        (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(source / ".codegraph" / "daemon.sock"))
            shutil.copytree(
                source, dest, ignore=shutil.ignore_patterns(*IGNORED_COPY_NAMES)
            )
        finally:
            listener.close()
    assert (dest / "pyproject.toml").is_file()
    assert not (dest / ".codegraph").exists()


def test_init_pi_force_replaces_installation(
    checkout: Path, pi_agent_dir: Path
) -> None:
    target = pi_agent_dir / "extensions" / "orchestra"
    (target / "index.ts").write_text("// stale\n", encoding="utf-8")

    result = run_bounded(
        [str(checkout / "orchestra"), "init", "pi", "--force"],
        cwd=checkout,
        env=_agent_dir_env(pi_agent_dir, checkout),
    )
    assert result.returncode == 0, result.stderr
    source = (checkout / "plugins" / "pi" / "orchestra" / "index.ts").read_text(encoding="utf-8")
    assert (target / "index.ts").read_text(encoding="utf-8") == source
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert record["root"] == str(checkout)


def _scratch_poisoned_caller_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """Route the caller's project-routing env at adversarial scratch paths.

    ``PYTHONPATH`` gains a fake ``orchestra`` package and ``ORCHESTRA_CONFIG``
    a scratch config directory, both written by the calling test, and the
    nested-dispatch marker ``ORCHESTRA_DISPATCH_BUDGET`` is set because the
    suite itself runs inside an Orchestra dispatch child. A subprocess that
    inherits them resolves *those* files, or believes it is a nested dispatch
    child, so the poisoning reproduces real ambient leakage without pointing at
    any real checkout.
    """
    poison_src = tmp_path / "poison-checkout" / "src"
    (poison_src / "orchestra").mkdir(parents=True)
    (poison_src / "orchestra" / "__init__.py").write_text(
        '__route__ = "poison-checkout"\n', encoding="utf-8"
    )
    poison_config = tmp_path / "poison-config"
    poison_config.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(poison_src))
    monkeypatch.setenv("ORCHESTRA_CONFIG", str(poison_config))
    monkeypatch.setenv("ORCHESTRA_DISPATCH_BUDGET", "1")
    return poison_src


def test_subprocess_resolves_the_pinned_checkout_when_the_caller_routes_elsewhere(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner must hand subprocesses the checkout they were pinned to even
    # when the caller's own environment routes imports and config elsewhere.
    poison_src = _scratch_poisoned_caller_env(monkeypatch, tmp_path)

    probe = run_bounded(
        [
            str(checkout / ".venv" / "bin" / "python"),
            "-c",
            (
                "import os; import orchestra; print(orchestra.__file__); "
                "print(os.environ.get('ORCHESTRA_CONFIG', '')); "
                "print(os.environ.get('ORCHESTRA_DISPATCH_BUDGET', ''))"
            ),
        ],
        cwd=tmp_path,
    )
    assert probe.returncode == 0, probe.stderr
    lines = probe.stdout.splitlines()
    resolved = lines[0]
    config = lines[1] if len(lines) > 1 else ""
    assert Path(resolved).is_relative_to(checkout), (
        f"the subprocess imported {resolved}, outside the pinned checkout"
    )
    assert config == "", "ambient ORCHESTRA_CONFIG reached the subprocess"
    budget = lines[2] if len(lines) > 2 else "?"
    assert budget == "", "ambient ORCHESTRA_DISPATCH_BUDGET reached the subprocess"

    # Control: the scratch poison really does shadow a leaking subprocess, so
    # the assertions above could fail if the routing input were inherited.
    leaked = run_bounded(
        [
            str(checkout / ".venv" / "bin" / "python"),
            "-c",
            "import orchestra; print(orchestra.__file__)",
        ],
        cwd=tmp_path,
        env=isolated_env(PYTHONPATH=str(poison_src)),
    )
    assert Path(leaked.stdout.strip()) == poison_src / "orchestra" / "__init__.py"


def test_init_pi_records_the_pinned_checkout_when_the_caller_routes_elsewhere(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The recorded install must pin the checkout under test, not whatever the
    # caller's PYTHONPATH makes ``orchestra`` resolve to.
    _scratch_poisoned_caller_env(monkeypatch, tmp_path)
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir()

    result = run_bounded(
        [str(checkout / "orchestra"), "init", "pi"],
        cwd=checkout,
        env=_agent_dir_env(agent_dir, checkout),
    )
    assert result.returncode == 0, result.stderr
    record = json.loads(
        (agent_dir / "extensions" / "orchestra" / "install.json").read_text(
            encoding="utf-8"
        )
    )
    assert record["root"] == str(checkout)
    assert Path(record["python"]) == checkout / ".venv" / "bin" / "python"


def test_init_pi_installs_from_the_bundle_without_core_pi_knowledge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The pi bundle's own installer runs behind the generic init surface: core
    # only had to discover it and hand it the subparser named for the bundle.
    agent_dir = tmp_path / "pi-agent"
    agent_dir.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    if not (REPO_ROOT / ".venv" / "bin" / "python").is_file():
        pytest.skip("checkout .venv interpreter not prepared; run ./orchestra once")

    assert core_install.main(["pi"]) == 0
    target = agent_dir / "extensions" / "orchestra"
    assert capsys.readouterr().out == (
        f"Installed Orchestra Pi extension at {target}\n"
        "Verify inside Pi with the /orch doctor command.\n"
    )
    assert (target / "index.ts").is_file()
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert record["root"] == str(REPO_ROOT)
    assert Path(record["python"]) == REPO_ROOT / ".venv" / "bin" / "python"

    # The bundle owns the overwrite safeguard, so a second run refuses.
    (target / "index.ts").write_text("// locally modified\n", encoding="utf-8")
    assert core_install.main(["pi"]) == 1
    assert "orchestra init:" in capsys.readouterr().err
    assert (target / "index.ts").read_text(encoding="utf-8") == "// locally modified\n"

    assert core_install.main(["pi", "--force"]) == 0
    source = (REPO_ROOT / "plugins" / "pi" / "orchestra" / "index.ts").read_text(
        encoding="utf-8"
    )
    assert (target / "index.ts").read_text(encoding="utf-8") == source
