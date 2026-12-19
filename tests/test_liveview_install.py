"""Supported-checkout install regression for the live-view renderer.

The live-view viewer is resolved from the Pi plugin bundle
(``plugins/pi/worker._default_viewer_path`` = the bundle's
``plugins/pi/liveview/viewer.mjs``), not copied into the installed Pi
extension. The supported install flow is an
editable install whose recorded ``install.json`` points the installed extension
back at the checkout (``root``) and its dedicated interpreter (``python``); the
installed extension then runs that interpreter with ``PYTHONPATH = root/src``.
So the renderer is reachable through the recorded install even though it never
lives under the Pi agent directory.

This is a regression for that supported flow only. It does NOT install or
exercise wheel / pip / PyPI package distribution (not an approved requirement),
and it does NOT modify the existing ``tests/test_install.py``. It installs into
a TEMPORARY Pi agent directory using the SAME ``orchestra.install`` entry point
``./orchestra init pi`` calls — no global reinstall of unrelated tools.

Connected acceptance: the recorded interpreter, driven with the recorded
``PYTHONPATH``, finds the viewer file at its root-relative path, and ``node``
actually reaches the viewer's own code (its public Pi imports resolve) when the
viewer is launched — the installed-asset and render-entrypoint integrity the
live-view path depends on, asserted independently of any availability preflight
(a broken launch now surfaces as an ordinary open failure, not a pre-check).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKOUT_PYTHON = REPO_ROOT / ".venv" / "bin" / "python"
INSTALL_TIMEOUT_SECONDS = 600.0
COMMAND_TIMEOUT_SECONDS = 120.0

# Live subagent environment that must never leak into an install probe: a stale
# PYTHONPATH/ORCHESTRA_CONFIG would resolve orchestra to a different checkout.
_LEAKED_ENV = (
    "ORCHESTRA_DISPATCH_BUDGET",
    "ORCHESTRA_CONFIG",
    "PYTHONPATH",
    "PI_SESSION_ID",
    "PI_SESSION_FILE",
    "CMUX_WORKSPACE_ID",
    "CMUX_SURFACE_ID",
)


class _BoundedTimeout(RuntimeError):
    pass


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = COMMAND_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run argv in its own process group; on timeout kill only that group."""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise _BoundedTimeout(f"command exceeded {timeout}s: {' '.join(argv)}") from None
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _LEAKED_ENV}
    env.update(overrides)
    return env


@pytest.fixture(scope="module")
def installed_pi_extension(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[dict[str, str], Path]]:
    """Run the supported Pi install into a temp agent dir; yield its record.

    Uses the checkout's own dedicated interpreter and ``orchestra.install`` (the
    same entry point ``./orchestra init pi`` runs). Nothing is reinstalled
    globally and the checkout itself is not mutated.
    """
    if not CHECKOUT_PYTHON.is_file():
        pytest.skip("checkout .venv interpreter not prepared; run ./orchestra once")

    agent_dir = tmp_path_factory.mktemp("pi-agent-install")
    (agent_dir / "settings.json").write_text('{"existing": true}\n', encoding="utf-8")

    install = _run(
        [str(CHECKOUT_PYTHON), "-m", "orchestra.install", "pi"],
        cwd=REPO_ROOT,
        env=_clean_env(
            PYTHONPATH=str(REPO_ROOT / "src"),
            PI_CODING_AGENT_DIR=str(agent_dir),
        ),
        timeout=INSTALL_TIMEOUT_SECONDS,
    )
    assert install.returncode == 0, install.stderr

    target = agent_dir / "extensions" / "orchestra"
    record = json.loads((target / "install.json").read_text(encoding="utf-8"))
    assert isinstance(record, dict)
    yield record, target


def test_record_points_at_checkout_root_and_dedicated_interpreter(
    installed_pi_extension: tuple[dict[str, str], Path],
) -> None:
    """install.json records the real checkout root + its dedicated interpreter.

    The live-view renderer is resolved from the recorded root, so a wrong root
    would silently disable live view; this pins the record the flow depends on.
    """
    record, target = installed_pi_extension
    assert Path(record["root"]) == REPO_ROOT
    assert Path(record["python"]) == CHECKOUT_PYTHON
    # The installed extension itself is present (the copytree), while the viewer
    # is intentionally NOT under the agent dir — it resolves back to the root.
    assert (target / "index.ts").is_file()


def test_installed_extension_record_resolves_liveview_renderer(
    installed_pi_extension: tuple[dict[str, str], Path],
) -> None:
    """Through the recorded interpreter + PYTHONPATH + node, the viewer renders.

    Mirrors what the installed extension does at runtime: run ``record["python"]``
    with ``PYTHONPATH = record["root"]/src`` to resolve the live-view viewer path
    (the installed asset lives back at the checkout root, not under the agent
    dir), then launch that viewer with ``node`` against an absent source. The
    viewer's own entrypoint prints its ``liveview:`` usage/error line — proving
    its public Pi imports resolved and the render code is reachable — rather than
    node dying on an unresolved module. There is no availability preflight: a
    broken install would surface here as a node module-resolution error, exactly
    as it would at an ordinary open.
    """
    record, _target = installed_pi_extension
    root = Path(record["root"])
    python = record["python"]

    resolve = (
        "import importlib; "
        "from orchestra.plugins import discover; "
        f"worker = importlib.import_module(f\"{{discover()['pi'].__package__}}.worker\"); "
        "p = worker._default_viewer_path(); "
        "assert p.is_file(), 'viewer file not found at ' + str(p); "
        "print('VIEWER', p)"
    )
    # PYTHONPATH mirrors the installed extension (root/src) and drops any leaked
    # PYTHONPATH so the module resolves to THIS checkout's bundled viewer.
    resolved = _run(
        [str(python), "-c", resolve],
        cwd=root,
        env=_clean_env(PYTHONPATH=str(root / "src")),
    )
    assert resolved.returncode == 0, f"stdout={resolved.stdout!r} stderr={resolved.stderr!r}"
    assert "VIEWER" in resolved.stdout
    # The resolved viewer is the checkout's bundled viewer (root-relative).
    viewer = Path(resolved.stdout.split("VIEWER", 1)[1].strip())
    assert viewer == root / "plugins" / "pi" / "liveview" / "viewer.mjs"

    # Launch the real viewer via node against a source that does not exist (no
    # --wait): module resolution happens first, so if the public Pi imports were
    # unresolvable node would exit with a module-not-found error before any of
    # the viewer's code ran. Reaching the viewer's own ``liveview:`` line proves
    # the render entrypoint and its dependencies are intact.
    absent = root / "no-such-session.jsonl"
    launched = _run(["node", str(viewer), str(absent)], cwd=viewer.parent)
    combined = launched.stdout + launched.stderr
    assert "ERR_MODULE_NOT_FOUND" not in combined and "Cannot find package" not in combined, combined
    assert "liveview:" in combined, combined
    assert str(absent) in combined, combined


def test_recorded_pythonpath_makes_orchestra_importable(
    installed_pi_extension: tuple[dict[str, str], Path],
) -> None:
    """The recorded root/src on PYTHONPATH is what the extension relies on.

    A minimal connected check that the live-view module imports through the
    installed extension's recorded path, independent of the test process's own
    import machinery — proving the resolution is real for a fresh interpreter.
    """
    record, _target = installed_pi_extension
    root = Path(record["root"])
    result = _run(
        [
            str(record["python"]),
            "-c",
            "import orchestra.liveview, orchestra.cmux; print('IMPORT_OK')",
        ],
        cwd=root,
        env=_clean_env(PYTHONPATH=str(root / "src")),
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "IMPORT_OK" in result.stdout
