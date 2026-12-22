"""Tests for the Hermes bundle's installer.

The init surface is exercised in-process against the contract core's install
module hands every bundle that ships an installer: the bundle's own
``register()`` is called on a subparser named for the bundle, then the real
``install_hermes`` runs against scratch checkout doubles and scratch
``HERMES_HOME`` destinations. No real Hermes profile is written and no test
depends on the bundle's core-discovery entry.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_PATH = REPO_ROOT / "plugins" / "hermes" / "install.py"

# The bundle's installer is loaded from its bundle path, the same way core's
# install surface loads each bundle's ``install`` module.
_spec = importlib.util.spec_from_file_location("hermes_install_under_test", INSTALL_PATH)
assert _spec is not None and _spec.loader is not None
install = importlib.util.module_from_spec(_spec)
sys.modules["hermes_install_under_test"] = install
_spec.loader.exec_module(install)


@pytest.fixture
def scratch_checkout(tmp_path: Path) -> Path:
    """A minimal checkout double: the bundle's host plugin shape plus a venv."""
    root = tmp_path / "checkout"
    host = root / "plugins" / "hermes" / "host"
    host.mkdir(parents=True)
    (host / "plugin.yaml").write_text("name: orchestra-hermes\n", encoding="utf-8")
    (host / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")
    (host / "bridge.py").write_text("# bridge double\n", encoding="utf-8")
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    return root


@pytest.fixture
def hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scratch HERMES_HOME so no test touches a real profile."""
    home = tmp_path / "hermes-home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def parse(argv: list[str]) -> argparse.Namespace:
    """Parse *argv* through the subparser shape core's init surface builds."""
    parser = argparse.ArgumentParser(prog="orchestra init")
    sub = parser.add_subparsers(dest="host", required=True).add_parser(
        "hermes", help="install the hermes host plugin"
    )
    install.register(sub)
    return parser.parse_args(["hermes", *argv])


def test_register_exposes_profile_and_force_on_the_bundles_own_subparser() -> None:
    # The contract core relies on: register() adds the bundle's flags and a
    # handler, and the bundle defines the InstallError core catches.
    assert issubclass(install.InstallError, Exception)

    args = parse([])
    assert args.profile is None
    assert args.force is False
    assert args.handler is install.install_host

    args = parse(["-p", "work", "--force"])
    assert args.profile == "work"
    assert args.force is True


def test_install_places_the_host_plugin_with_a_pinned_core_record(
    scratch_checkout: Path, hermes_home: Path
) -> None:
    target = install.install_hermes(source_root=scratch_checkout)

    assert target == hermes_home / "plugins" / "orchestra-hermes"
    assert (target / "plugin.yaml").read_text(encoding="utf-8") == "name: orchestra-hermes\n"
    assert (target / "__init__.py").read_text(encoding="utf-8") == (
        "def register(ctx):\n    pass\n"
    )
    assert (target / "bridge.py").read_text(encoding="utf-8") == "# bridge double\n"

    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert record == {
        "root": str(scratch_checkout.resolve()),
        "python": str(scratch_checkout.resolve() / ".venv" / "bin" / "python"),
    }


def test_install_refuses_to_replace_without_force(
    scratch_checkout: Path, hermes_home: Path
) -> None:
    target = hermes_home / "plugins" / "orchestra-hermes"
    target.mkdir(parents=True)
    (target / "plugin.yaml").write_text("name: stale\n", encoding="utf-8")

    with pytest.raises(install.InstallError, match="already installed"):
        install.install_hermes(source_root=scratch_checkout)

    assert (target / "plugin.yaml").read_text(encoding="utf-8") == "name: stale\n"
    assert not (target / "install.json").exists()


def test_force_replaces_an_existing_installation(
    scratch_checkout: Path, hermes_home: Path
) -> None:
    target = hermes_home / "plugins" / "orchestra-hermes"
    target.mkdir(parents=True)
    (target / "stale-file").write_text("old\n", encoding="utf-8")

    result = install.install_hermes(source_root=scratch_checkout, force=True)

    assert result == target
    assert not (target / "stale-file").exists()
    assert (target / "plugin.yaml").read_text(encoding="utf-8") == "name: orchestra-hermes\n"
    assert (target / "install.json").is_file()


def test_named_profile_installs_under_its_own_profile_home(
    scratch_checkout: Path, hermes_home: Path
) -> None:
    target = install.install_hermes(profile="work", source_root=scratch_checkout)

    assert target == hermes_home / "profiles" / "work" / "plugins" / "orchestra-hermes"
    assert (target / "plugin.yaml").is_file()
    # The default-profile location is untouched: installs stay profile-isolated.
    assert not (hermes_home / "plugins" / "orchestra-hermes").exists()


def test_profile_names_normalize_like_hermes_profiles_on_disk() -> None:
    # Hermes stores named profiles lowercased and treats "default" as the
    # root home; the installer resolves -p the same way.
    assert install.hermes_plugin_target("Work") == install.hermes_plugin_target("work")
    assert install.hermes_plugin_target("default") == install.hermes_plugin_target(None)


def test_missing_host_plugin_source_fails_with_an_install_error(
    tmp_path: Path, hermes_home: Path
) -> None:
    bare = tmp_path / "bare-checkout"
    bare.mkdir()

    with pytest.raises(install.InstallError, match="source not found"):
        install.install_hermes(source_root=bare)

    assert not (hermes_home / "plugins").exists()


def test_unprepared_checkout_environment_fails_with_an_install_error(
    tmp_path: Path, hermes_home: Path
) -> None:
    # A checkout without its prepared .venv interpreter cannot pin the record.
    root = tmp_path / "no-venv-checkout"
    host = root / "plugins" / "hermes" / "host"
    host.mkdir(parents=True)
    (host / "plugin.yaml").write_text("name: orchestra-hermes\n", encoding="utf-8")
    (host / "__init__.py").write_text("def register(ctx):\n    pass\n", encoding="utf-8")

    with pytest.raises(install.InstallError, match="environment not prepared"):
        install.install_hermes(source_root=root)

    assert not (hermes_home / "plugins").exists()


def enable_spy(
    monkeypatch: pytest.MonkeyPatch, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> list[list[str]]:
    """Replace the installer's ``subprocess`` with a recorded success/verdict."""
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        assert kwargs.get("capture_output") is True and kwargs.get("text") is True
        calls.append(list(command))
        return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(install, "subprocess", types.SimpleNamespace(run=fake_run))
    return calls


def test_handler_enables_the_plugin_through_hermes_itself(
    scratch_checkout: Path,
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "ROOT", scratch_checkout)
    calls = enable_spy(monkeypatch, stdout="\u2713 Plugin orchestra-hermes enabled.\n")

    target = install.install_host(parse(["-p", "work"]))

    assert target == hermes_home / "profiles" / "work" / "plugins" / "orchestra-hermes"
    assert calls[0] == ["hermes", "-p", "work", "plugins", "enable", "orchestra-hermes"]
    out = capsys.readouterr().out
    assert f"Installed Orchestra Hermes host plugin at {target}" in out
    assert "\u2713 Plugin orchestra-hermes enabled." in out
    assert "Start a new Hermes session to load the plugin." in out
    # The scoped profile's fresh config carries the gateway-injection grant.
    assert install.hermes_config_path("work").read_text(encoding="utf-8") == (
        "plugins:\n  entries:\n    orchestra-hermes:\n"
        "      allow_gateway_injection: true\n"
    )

    install.install_host(parse([]))
    assert calls[1] == ["hermes", "plugins", "enable", "orchestra-hermes"]
    assert (hermes_home / "config.yaml").is_file()


def test_handler_fails_loudly_when_hermes_refuses_to_enable(
    scratch_checkout: Path,
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(install, "ROOT", scratch_checkout)
    # An installed-but-inert bundle is the failure this handler exists to
    # prevent, so Hermes' own refusal (with its own words) fails the command;
    # the copied files stay for a retry.
    enable_spy(monkeypatch, returncode=1, stderr="No plugin named 'orchestra-hermes'.")

    with pytest.raises(install.InstallError, match="enabling it failed") as raised:
        install.install_host(parse([]))

    assert "No plugin named 'orchestra-hermes'." in str(raised.value)
    assert (hermes_home / "plugins" / "orchestra-hermes" / "plugin.yaml").is_file()


def test_handler_reports_the_manual_command_when_hermes_is_absent(
    scratch_checkout: Path,
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(command, **kwargs):
        raise FileNotFoundError(command)

    monkeypatch.setattr(install, "ROOT", scratch_checkout)
    monkeypatch.setattr(install, "subprocess", types.SimpleNamespace(run=missing))

    with pytest.raises(install.InstallError, match="command was not found") as raised:
        install.install_host(parse(["-p", "work"]))

    assert "hermes -p work plugins enable orchestra-hermes" in str(raised.value)
    assert (hermes_home / "profiles" / "work" / "plugins" / "orchestra-hermes").is_dir()


def test_handler_reports_a_manual_grant_edit_without_failing_the_install(
    scratch_checkout: Path,
    hermes_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(install, "ROOT", scratch_checkout)
    # A config shape this edit cannot prove safe leaves the file untouched;
    # install and activation have already succeeded, so this is guidance.
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
    enable_spy(monkeypatch)

    target = install.install_host(parse([]))

    assert target.is_dir()
    out = capsys.readouterr().out
    assert "could not add the gateway-injection grant" in out
    assert "allow_gateway_injection: true" in out
    assert (hermes_home / "config.yaml").read_text(encoding="utf-8") == "plugins: {}\n"


GRANT_CONFIGS = {
    "fiona-like": (
        "# Hermes configuration\n"
        "model:\n"
        '  default: "LOADED"\n'
        "plugins:\n"
        "  # Installation timeouts\n"
        "  clone_timeout_seconds: 300\n"
        "  enabled:\n"
        "    - codex-search\n"
        "    - hindsight\n"
        "  disabled:\n"
        "    - agent-importers\n"
        "agent:\n"
        "  max_turns: 100\n"
    ),
    "entries-other-plugin": (
        "plugins:\n"
        "  enabled:\n"
        "    - orchestra-hermes\n"
        "  entries:\n"
        "    hindsight:\n"
        "      some_setting: true\n"
    ),
    "role-without-grant": (
        "plugins:\n"
        "  entries:\n"
        "    orchestra-hermes:\n"
        "      allow_tool_override: false\n"
    ),
    "grant-false": (
        "plugins:\n"
        "  entries:\n"
        "    orchestra-hermes:\n"
        "      allow_gateway_injection: false  # denied by hand\n"
    ),
}


@pytest.mark.parametrize("shape", sorted(GRANT_CONFIGS))
def test_grant_edit_adds_the_line_and_keeps_every_other_line(
    tmp_path: Path, shape: str
) -> None:
    import yaml

    home = tmp_path / "hermes-home"
    home.mkdir()
    text = GRANT_CONFIGS[shape]
    (home / "config.yaml").write_text(text, encoding="utf-8")

    assert install.ensure_gateway_injection_grant(home=home) == "granted"

    written = (home / "config.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(written)
    assert parsed["plugins"]["entries"]["orchestra-hermes"]["allow_gateway_injection"] is True
    if shape == "grant-false":
        assert "# denied by hand" in written
        assert written.count(install.GRANT_KEY) == 1
    # Every original line survives, in order; only insertions (and the one
    # false->true flip) are permitted.
    assert install._inserts_only(text, written)
    # Settings that existed before are unchanged under the same parse.
    before = yaml.safe_load(text)
    for key, value in before.items():
        if key != "plugins":
            assert parsed[key] == value
    if isinstance(before.get("plugins"), dict):
        for key, value in before["plugins"].items():
            if key != "entries":
                assert parsed["plugins"][key] == value


def test_grant_edit_is_already_true_and_writes_nothing(tmp_path: Path) -> None:
    home = tmp_path / "hermes-home"
    home.mkdir()
    text = (
        "plugins:\n  entries:\n    orchestra-hermes:\n"
        "      allow_gateway_injection: true\n"
    )
    (home / "config.yaml").write_text(text, encoding="utf-8")

    assert install.ensure_gateway_injection_grant(home=home) == "already"
    assert (home / "config.yaml").read_text(encoding="utf-8") == text


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("plugins: {}\n", "inline plugins mapping"),
        ("plugins:\n  entries: {}\n", "inline entries mapping"),
        ("plugins:\n  entries:\n    orchestra-hermes: false\n", "scalar role value"),
        ("plugins:\n\tenabled: []\n", "tab-indented file"),
        ("plugins:\n  entries:\n    - one\n", "sequence entries"),
        ("plugins:\n  enabled [\n", "unparseable yaml"),
        ("just a scalar\n", "non-mapping config"),
    ],
)
def test_grant_edit_fails_closed_untouched(tmp_path: Path, text: str, label: str) -> None:
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(text, encoding="utf-8")

    assert install.ensure_gateway_injection_grant(home=home) == "manual", label
    assert (home / "config.yaml").read_text(encoding="utf-8") == text


def test_grant_edit_creates_a_config_in_an_existing_home(tmp_path: Path) -> None:
    import yaml

    home = tmp_path / "hermes-home"
    (home / "plugins").mkdir(parents=True)

    assert install.ensure_gateway_injection_grant(home=home) == "granted"

    parsed = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert parsed["plugins"]["entries"]["orchestra-hermes"]["allow_gateway_injection"] is True


def test_grant_edit_leaves_a_missing_profile_home_alone(tmp_path: Path) -> None:
    assert (
        install.ensure_gateway_injection_grant(home=tmp_path / "absent-home") == "manual"
    )
    assert not (tmp_path / "absent-home").exists()


def test_the_shipped_bundle_installs_from_the_real_checkout(hermes_home: Path) -> None:
    # The real bundle passes the installer's own source validation.
    if not (REPO_ROOT / ".venv" / "bin" / "python").is_file():
        pytest.skip("checkout .venv interpreter not prepared; run ./orchestra once")

    target = install.install_hermes(source_root=REPO_ROOT)

    assert target == hermes_home / "plugins" / "orchestra-hermes"
    source_manifest = (REPO_ROOT / "plugins" / "hermes" / "host" / "plugin.yaml").read_text(
        encoding="utf-8"
    )
    assert (target / "plugin.yaml").read_text(encoding="utf-8") == source_manifest
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert record["root"] == str(REPO_ROOT)
    assert Path(record["python"]) == REPO_ROOT / ".venv" / "bin" / "python"


# --- installed-layout host resolution ---------------------------------------
# An installed copy lives under HERMES_HOME, far from the checkout, and runs
# inside the Hermes interpreter, which cannot import or run core. The record
# the real installer writes beside the copy is the only truthful source for
# the checkout root and interpreter, so a probe process loads the installed
# package exactly as Hermes loads a directory plugin and reports what the
# host code resolves. The scratch checkout double points at paths the
# installed location and the probe interpreter could never produce, so a
# self-referential resolution fails these assertions instead of passing them
# vacuously.


def real_host_checkout(tmp_path: Path) -> Path:
    """A checkout double with the REAL host code, a src double carrying the
    real ``dispatch_guard`` policy, and a distinguishable venv interpreter."""
    root = tmp_path / "real-checkout"
    shutil.copytree(
        REPO_ROOT / "plugins" / "hermes" / "host",
        root / "plugins" / "hermes" / "host",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    src = root / "src" / "orchestra"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy(REPO_ROOT / "src" / "orchestra" / "dispatch_guard.py", src / "dispatch_guard.py")
    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    return root


# Loaded exactly as the directory-plugin loader loads it (package spec with
# its own search locations, so the relative ``from .bridge import`` binds the
# installed copy), then reports what the host guard and the launch defaults
# resolve. Each probe records the real failure kind instead of dying, so the
# test can assert fail-closed behavior, not just a crashed probe.
_INSTALLED_HOST_PROBE = r'''
import importlib.util
import json
import os
import sys
from pathlib import Path

target = Path(sys.argv[1])
expected_core_src = sys.argv[2]
_spec = importlib.util.spec_from_file_location(
    "hermes_host_installed",
    target / "__init__.py",
    submodule_search_locations=[str(target)],
)
_module = importlib.util.module_from_spec(_spec)
sys.modules["hermes_host_installed"] = _module
_spec.loader.exec_module(_module)
_bridge = importlib.import_module("hermes_host_installed.bridge")

report = {}


def capture(key, fn):
    try:
        report[key] = fn()
    except Exception as exc:  # the probe reports the real failure, never a fake value
        report[key] = f"error: {type(exc).__name__}"


capture("may_attach", _module._may_attach)
os.environ["ORCHESTRA_DISPATCH_BUDGET"] = "1"
capture("marked_may_attach", _module._may_attach)
del os.environ["ORCHESTRA_DISPATCH_BUDGET"]
# The guard read is what makes the resolved source tree importable, so this is
# checked after the reads that depend on it.
capture("core_src_in_path", lambda: expected_core_src in sys.path)
capture("argv", lambda: _bridge.default_argv("installed-native-1"))
capture(
    "pythonpath0", lambda: _bridge.default_env()["PYTHONPATH"].split(os.pathsep)[0]
)
capture("config", lambda: _bridge.default_env().get("ORCHESTRA_CONFIG"))
# AMBIENT POISON: another checkout's code on the inherited PYTHONPATH must not
# reach the spawned core; an explicit ORCHESTRA_CONFIG is configuration-only.
os.environ["PYTHONPATH"] = "/ambient/other-checkout/src"
capture("pythonpath_pinned", lambda: _bridge.default_env()["PYTHONPATH"])
os.environ["ORCHESTRA_CONFIG"] = "/inherited-config"
capture("config_inherited", lambda: _bridge.default_env().get("ORCHESTRA_CONFIG"))
print(json.dumps(report))
'''


def probe_installed_host(target: Path, core_src: Path) -> Any:
    """Run the probe against *target* in a scrubbed environment: no
    PYTHONPATH, no Orchestra markers — only what the installed code itself
    resolves can reach the report."""
    script = target.parent.parent.parent / "installed_host_probe.py"
    script.write_text(_INSTALLED_HOST_PROBE, encoding="utf-8")
    env = {"HOME": str(target.parent.parent.parent), "PATH": "/usr/bin:/bin"}
    proc = subprocess.run(
        [sys.executable, str(script), str(target), str(core_src)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_installed_host_resolves_core_from_the_record_not_its_location(
    tmp_path: Path, hermes_home: Path
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))

    report = probe_installed_host(target, checkout / "src")

    # The core launch uses the recorded checkout interpreter, never the
    # host's own interpreter, and keeps the real session entry contract.
    assert report["argv"] == [
        record["python"], "-m", "orchestra", "__session",
        "--parent-session", "installed-native-1",
    ]
    assert report["argv"][0] != sys.executable
    # Core source and config pin to the recorded checkout root, not to a root
    # derived from the Hermes installation location.
    assert report["pythonpath0"] == str(checkout / "src")
    assert report["config"] == str(checkout.resolve())
    # The recorded source tree is the WHOLE pinned code path: an inherited
    # PYTHONPATH cannot append or prepend another checkout. An inherited
    # ORCHESTRA_CONFIG still wins as configuration only.
    assert report["pythonpath_pinned"] == str(checkout / "src")
    # An inherited ORCHESTRA_CONFIG still wins over the record, and the
    # recorded source tree still leads PYTHONPATH.
    assert report["config_inherited"] == "/inherited-config"
    # The no-nesting guard reads the CORE-owned rule through the recorded
    # root: importable from there, and still refusing a marked child.
    assert report["core_src_in_path"] is True
    assert report["may_attach"] is True
    assert report["marked_may_attach"] is False


@pytest.mark.parametrize(
    "record_bytes",
    [
        b"not json",  # valid UTF-8, malformed JSON
        b"\xff\xfe not json \x80\x81",  # not even valid UTF-8
    ],
    ids=["malformed-json", "non-utf8-bytes"],
)
def test_installed_host_with_an_unusable_record_fails_closed(
    tmp_path: Path, hermes_home: Path, record_bytes: bytes
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    # A tampered or truncated sidecar record is present-but-unusable; an
    # installed copy must refuse rather than silently guess from its own
    # location or the host's interpreter.
    (target / "install.json").write_bytes(record_bytes)

    report = probe_installed_host(target, checkout / "src")

    assert report["core_src_in_path"] is False
    assert report["may_attach"] is False
    assert report["marked_may_attach"] is False
    assert report["argv"] == "error: BridgeError"
    assert report["pythonpath0"] == "error: BridgeError"
    assert report["config"] == "error: BridgeError"


# --- installed-layout guard read and session attachment ---------------------
# A Hermes process can import an ``orchestra`` package that has nothing to do
# with the record beside the installed copy: an ambient ``PYTHONPATH``
# checkout, or one the host imported before the plugin loaded. Both the
# no-nesting guard read and the core launch must come from the recorded
# checkout, and opening a session must answer a broken install by returning,
# never by raising into the host. These probes drive an installed copy's real
# ``register`` and ``on_session_open`` against scratch ambient fakes and report
# what the installed code actually did.

# A foreign core double: its no-nesting rule always permits dispatch and leaves
# a marker every time it is evaluated, so "the guard was read from the wrong
# core" is an observed fact rather than an inference.
AMBIENT_CORE_GUARD = '''
import os


def orchestra_can_dispatch(env=None):
    marker = os.environ.get("AMBIENT_CORE_MARKER")
    if marker:
        with open(marker, "a", encoding="utf-8") as handle:
            handle.write("guard evaluated\\n")
    return True
'''

# The delivery route a gateway host binds around a hook delivery, so a refusal
# can only come from the core resolution and never from a missing route.
AMBIENT_ROUTE = '''
def bound_session_key():
    return "agent:main:local:dm:chat-native-1"
'''


# The profile scope a gateway host has for the session it opens: inside the
# ``on_session_open`` delivery the owning profile's runtime scope is bound
# (``_profile_runtime_scope`` in ``gateway/session_open.py``), which is what
# makes ``hermes_constants.get_hermes_home_override()`` name that session's own
# Hermes home. The literal home below stands in for that scope so the probe can
# show a launch proceeding, refusing, or pinning the wrong profile.
def _profile_scope_module(home: Path) -> str:
    return (
        "def get_hermes_home_override():\n"
        f"    return {str(home)!r}\n"
    )


@pytest.fixture
def ambient_fakes(tmp_path: Path) -> dict[str, Path]:
    """Scratch doubles for what the host process can import on its own: a
    foreign ``orchestra`` core and a ``gateway.session_context`` with a bound
    route. Nothing here comes from a real Orchestra checkout.

    ``profile`` is the Hermes home a scoped host would answer for the opened
    session; ``host`` holds the importable host-side doubles, and the probe
    writes its ``hermes_constants`` there per case."""
    core_root = tmp_path / "ambient-core"
    core = core_root / "orchestra"
    core.mkdir(parents=True)
    (core / "__init__.py").write_text("", encoding="utf-8")
    (core / "dispatch_guard.py").write_text(AMBIENT_CORE_GUARD, encoding="utf-8")
    host_root = tmp_path / "ambient-host"
    gateway = host_root / "gateway"
    gateway.mkdir(parents=True)
    (gateway / "__init__.py").write_text("", encoding="utf-8")
    (gateway / "session_context.py").write_text(AMBIENT_ROUTE, encoding="utf-8")
    profile = tmp_path / "hermes-home" / "profiles" / "tori"
    profile.mkdir(parents=True)
    return {"core": core_root, "host": host_root, "profile": profile}


# Loads the installed copy exactly as the directory-plugin loader loads it,
# registers against a minimal PluginContext double, then opens one native
# session. The bridge's own launch seam is replaced when asked, so a launch is
# recorded without ever starting a core process. Escaped exceptions, log
# records, launches, registered commands, and the module the no-nesting rule
# actually came from are all reported instead of inferred.
_INSTALLED_HOST_HOOK_PROBE = r'''
import importlib
import importlib.util
import json
import logging
import sys
import types
from pathlib import Path

target = Path(sys.argv[1])
ambient = sys.argv[2]
fail_launch = sys.argv[3] == "1"

if ambient == "preimport":
    # A host process that already imported its own core before the plugin
    # loaded: that is the orchestra ``import orchestra`` finds from now on.
    import orchestra.dispatch_guard  # noqa: F401

_spec = importlib.util.spec_from_file_location(
    "hermes_host_installed",
    target / "__init__.py",
    submodule_search_locations=[str(target)],
)
_module = importlib.util.module_from_spec(_spec)
sys.modules["hermes_host_installed"] = _module
_spec.loader.exec_module(_module)
_bridge = importlib.import_module("hermes_host_installed.bridge")

logs = []


class Capture(logging.Handler):
    def emit(self, record):
        logs.append(record.levelname + " " + record.name + ": " + record.getMessage())


logging.getLogger().addHandler(Capture())
logging.getLogger().setLevel(logging.DEBUG)

launches = []
# The HERMES_HOME each recorded launch pinned for its core, read from the
# launch environment itself.
launch_envs = []


class ProbeLaunchDenied(OSError):
    pass


def spy_popen(*args, **kwargs):
    argv = args[0] if args else kwargs.get("args")
    launches.append([str(token) for token in argv])
    launch_envs.append(str((kwargs.get("env") or {}).get("HERMES_HOME", "")))
    raise ProbeLaunchDenied("probe: core launch is not permitted")


if fail_launch:
    # Only the bridge's launch seam is replaced, so the probe starts no core
    # process while still recording the launch the host asked for.
    _bridge.subprocess = types.SimpleNamespace(Popen=spy_popen, PIPE=object())


class FakeCtx:
    def __init__(self):
        self.hooks = {}
        self.commands = []

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)

    def register_middleware(self, kind, callback):
        pass

    def register_tool(self, **kwargs):
        pass

    def register_command(self, name, handler, **kwargs):
        self.commands.append(name)

    def inject_message(self, text, role="user", session_key=None):
        return True


report = {
    "register_error": None,
    "hook_error": None,
    "commands": [],
    "launches": launches,
    "launch_envs": launch_envs,
    "guard_origin": None,
    "logs": logs,
}

ctx = FakeCtx()
try:
    _module.register(ctx)
except BaseException as exc:  # report what escaped, never substitute a fake value
    report["register_error"] = type(exc).__name__ + ": " + str(exc)
for hook in ctx.hooks.get("on_session_open", []):
    try:
        hook(session_id="native-1", platform="cli", reason="create")
    except BaseException as exc:
        report["hook_error"] = type(exc).__name__ + ": " + str(exc)
report["commands"] = list(ctx.commands)
_rule = sys.modules.get("orchestra.dispatch_guard")
if _rule is not None:
    report["guard_origin"] = getattr(_rule, "__file__", None)
print(json.dumps(report))
'''


def probe_installed_host_hooks(
    target: Path,
    fakes: dict[str, Path],
    marker: Path,
    *,
    ambient: str,
    fail_launch: bool = False,
    scope: str = "profile",
) -> Any:
    """Open one native session through *target* with only the scratch *fakes*
    importable: no real Orchestra checkout, no Orchestra markers.

    *scope* is what the host's profile scope answers for the opened session:
    ``"profile"`` the bound profile home, as the gateway delivers it;
    ``"unbound"`` no scope bound (``None``, what an unscoped process answers);
    ``"absent"`` no ``hermes_constants`` importable at all."""
    script = target.parent.parent.parent / "installed_host_hook_probe.py"
    script.write_text(_INSTALLED_HOST_HOOK_PROBE, encoding="utf-8")
    scope_module = fakes["host"] / "hermes_constants.py"
    if scope == "profile":
        scope_module.write_text(_profile_scope_module(fakes["profile"]), encoding="utf-8")
    elif scope == "unbound":
        scope_module.write_text(
            "def get_hermes_home_override():\n    return None\n", encoding="utf-8"
        )
    elif scope != "absent":
        raise ValueError(f"unknown profile scope case {scope!r}")
    else:
        scope_module.unlink(missing_ok=True)
    path = [str(fakes["host"])]
    if ambient != "none":
        path.insert(0, str(fakes["core"]))
    env = {
        "HOME": str(target.parent.parent.parent),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": os.pathsep.join(path),
        "AMBIENT_CORE_MARKER": str(marker),
    }
    proc = subprocess.run(
        [sys.executable, str(script), str(target), ambient, "1" if fail_launch else "0"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_installed_session_open_refuses_an_unusable_record_with_an_ambient_core(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path]
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    # A present-but-unusable record plus a core the host could import: the
    # install cannot be trusted, so nothing may be registered or launched.
    (target / "install.json").write_text("{ not a record", encoding="utf-8")
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="preimport"
    )

    # A plugin hook answers by returning, never by raising into the host.
    assert report["register_error"] is None, report
    assert report["hook_error"] is None, report
    assert report["launches"] == [], report
    assert report["commands"] == [], report
    # The foreign core's rule is never the one consulted.
    assert not marker.exists()
    # The refusal is loud and names the install that cannot be read.
    assert any(str(target) in line for line in report["logs"]), report["logs"]


def test_installed_host_never_reads_the_guard_from_another_checkout(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path]
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="preimport"
    )

    # The usable record names a core, but that core is not the one already
    # imported in the host process: the rule would have come from elsewhere, so
    # the attachment is refused instead of governed by a foreign checkout.
    assert report["hook_error"] is None, report
    assert report["launches"] == [], report
    assert not marker.exists()
    assert any(str(ambient_fakes["core"]) in line for line in report["logs"]), report
    # The record itself is fine: the launch defaults still resolve.
    assert report["register_error"] is None, report


def test_installed_host_prefers_the_recorded_core_over_an_ambient_path(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path]
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="shadow", fail_launch=True
    )

    # The no-nesting rule is read from the recorded checkout even though a
    # foreign core is importable first on the host's own path.
    assert report["guard_origin"] == str(
        checkout / "src" / "orchestra" / "dispatch_guard.py"
    ), report
    assert not marker.exists()
    # Attachment still proceeds, against the recorded interpreter.
    assert report["launches"] == [
        [record["python"], "-m", "orchestra", "__session", "--parent-session", "native-1"]
    ], report
    # The core it launches runs as the profile the session belongs to: the
    # profile scope the open is delivered under pins it, and nothing else here
    # supplies a Hermes home.
    assert report["launch_envs"] == [str(ambient_fakes["profile"])], report
    # The probe's denied launch surfaces as a logged refusal, not an exception.
    assert report["hook_error"] is None, report


@pytest.mark.parametrize("scope", ["unbound", "absent"])
def test_installed_host_refuses_without_a_profile_scope_for_the_session(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path], scope: str
) -> None:
    # No profile scope names the opened session's own home -- either no scope
    # is bound at all, or the host has no profile reader importable. The
    # installed copy launches nothing rather than running this session's jobs
    # under whatever profile the host process happens to carry.
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="shadow", fail_launch=True, scope=scope
    )

    # A hook answers by returning, never by raising into the host.
    assert report["register_error"] is None, report
    assert report["hook_error"] is None, report
    assert report["launches"] == [], report
    assert report["launch_envs"] == [], report
    # The foreign core's rule is never consulted for a session that is refused.
    assert not marker.exists()
    assert any("refusing the attachment" in line for line in report["logs"]), report["logs"]


def test_installed_host_without_a_record_does_not_attach_an_ambient_core(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path]
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    # A staged copy that was never recorded: only a copy running from its own
    # checkout may resolve core from its location, and this one cannot.
    (target / "install.json").unlink()
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="shadow"
    )

    assert report["register_error"] is None, report
    assert report["hook_error"] is None, report
    assert report["launches"] == [], report
    assert report["commands"] == [], report
    assert not marker.exists()
    # The refusal names the location it resolved and found no core in.
    assert any(str(tmp_path / "src") in line for line in report["logs"]), report


def test_installed_session_open_logs_a_core_it_cannot_launch(
    tmp_path: Path, hermes_home: Path, ambient_fakes: dict[str, Path]
) -> None:
    checkout = real_host_checkout(tmp_path)
    target = install.install_hermes(source_root=checkout)
    marker = tmp_path / "ambient-guard-evaluated.log"

    report = probe_installed_host_hooks(
        target, ambient_fakes, marker, ambient="none", fail_launch=True
    )

    # The resolution is sound, so the session is still attempted once, and the
    # real launch failure is reported to the log rather than to the host.
    assert len(report["launches"]) == 1, report
    assert report["hook_error"] is None, report
    assert any("core launch is not permitted" in line for line in report["logs"]), report
    assert report["commands"] == [], report
