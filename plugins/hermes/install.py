"""Install this bundle's Hermes host plugin into a Hermes profile's plugins directory.

Hermes-specific installation lives with the bundle that owns it: the host
plugin source is this bundle's ``host`` directory (the ``plugin.yaml``
manifest plus the ``register(ctx)`` entry), the destination is the selected
Hermes profile's plugins directory (``HERMES_HOME`` or ``~/.hermes``, or
``<home>/profiles/<name>`` for ``-p <name>``), and an ``install.json`` record
written beside the installed copy pins this checkout's root and dedicated
interpreter, so the installed plugin always invokes Python from this
checkout's project-local environment. Replacing an existing installation
requires ``--force``.

The bundle installs by Hermes' documented local placement — a directory
dropped into the profile's ``plugins/`` folder with a ``plugin.yaml`` and
Python code — because ``hermes plugins install`` clones Git sources, which an
uncommitted checkout directory is not. Activation then runs Hermes' own
``hermes plugins enable``: Hermes plugins are opt-in, so a bundle that was
only copied loads nowhere and fails silently. Enabling is not yet full
function — report delivery needs Hermes' ``allow_gateway_injection`` grant,
which no Hermes command writes — so the handler also adds that one line
under the profile config's ``plugins.entries`` section by text edit. The
file is rewritten only when the result parses to exactly the previous
settings plus that grant, so comments and every other setting survive; a
file this edit cannot prove safe is left untouched and the exact manual
change is reported instead.

This module is the bundle half of ``orchestra init``. Core discovers it by
convention and hands it the subparser named ``hermes``; :func:`register` adds
this bundle's own flags and handler there, so no core module names Hermes.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import yaml

from orchestra.plugins import plugin_root


class InstallError(Exception):
    """Raised when the installation cannot proceed; the message is user-facing.

    Defined here, beside the implementation that raises it, so callers reach
    the same class object whether this module is imported or ``python -m
    orchestra.install`` runs core as ``__main__``.
    """


# The checkout this bundle ships in; the installed record points at it.
ROOT = plugin_root().parent
HERMES_HOME_ENV = "HERMES_HOME"
# The installed plugin's name: the manifest name Hermes enables and lists by.
PLUGIN_NAME = "orchestra-hermes"
INSTALL_MARKER = "install.json"
# Hermes' per-plugin gate on ctx.inject_message through a gateway-served chat
# (hermes_cli/plugins_injection.py). Report delivery needs it, and no Hermes
# command or capability consent writes it — only this config key.
GRANT_KEY = "allow_gateway_injection"
# Indent step for a mapping block this installer creates from scratch, when
# there are no existing children to learn the file's own step from.
DEFAULT_STEP = 2


def default_hermes_home() -> Path:
    raw = os.environ.get(HERMES_HOME_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".hermes"


def profile_home(profile: str, base: Path) -> Path:
    """One profile's home as Hermes stores it: lowercased under
    ``profiles/<name>/``, with ``default`` as the root home."""
    canon = profile.strip().lower()
    if not canon or "/" in canon or "\\" in canon or ".." in canon:
        raise InstallError(f"invalid Hermes profile name: {profile!r}")
    if canon == "default":
        return base
    return base / "profiles" / canon


def hermes_plugin_target(profile: str | None = None, home: Path | None = None) -> Path:
    """The installed plugin's directory in the selected profile's home.

    ``-p <name>`` resolves like Hermes profiles on disk: names are stored
    lowercased under ``profiles/<name>/`` and ``default`` is the root home.
    """
    base = home if home is not None else default_hermes_home()
    if profile is None:
        return base / "plugins" / PLUGIN_NAME
    return profile_home(profile, base) / "plugins" / PLUGIN_NAME


def hermes_config_path(profile: str | None = None, home: Path | None = None) -> Path:
    """The selected profile's ``config.yaml`` — the file holding Hermes' plugin gates."""
    base = home if home is not None else default_hermes_home()
    if profile is None:
        return base / "config.yaml"
    return profile_home(profile, base) / "config.yaml"


def register(subparser: argparse.ArgumentParser) -> None:
    """Register this bundle's init flags and handler on core's subparser."""
    subparser.add_argument(
        "-p",
        "--profile",
        default=None,
        help="install into this Hermes profile (default: the selected Hermes home)",
    )
    subparser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing installation",
    )
    subparser.set_defaults(handler=install_host)


def install_host(args: argparse.Namespace) -> Path:
    """Run this bundle's init command, activate it, and report the result.

    Activation is Hermes' own command, run after the files are in place so it
    resolves the freshly placed manifest; a refusal there fails the command
    with Hermes' own words, because an installed-but-inert bundle is exactly
    the failure this handler exists to prevent. The gateway-injection grant
    is then added to the profile config; a file this edit cannot prove safe
    stays untouched and the exact manual change is reported — by then the
    install and activation have already succeeded, so a prose fallback is
    guidance, not a failed install."""
    target = install_hermes(profile=args.profile, force=args.force)
    print(f"Installed Orchestra Hermes host plugin at {target}")
    command = enable_command(args.profile)
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        raise InstallError(
            f"installed at {target}, but the 'hermes' command was not found "
            f"to enable it; activate with: {shlex.join(command)}"
        ) from None
    if done.returncode != 0:
        reported = (done.stderr or done.stdout or "").strip()
        raise InstallError(
            f"installed at {target}, but enabling it failed "
            f"(exit {done.returncode}): {shlex.join(command)}\n"
            + (reported or "Hermes reported nothing")
        )
    enabled = (done.stdout or "").strip()
    if enabled:
        print(enabled)
    _report_gateway_injection_grant(args.profile)
    print("Start a new Hermes session to load the plugin.")
    return target


def install_hermes(
    profile: str | None = None, force: bool = False, source_root: Path | None = None
) -> Path:
    """Install the Hermes host plugin and return the installation directory."""
    root = (source_root or ROOT).resolve()
    source = root / "plugins" / "hermes" / "host"
    if not (source / "plugin.yaml").is_file() or not (source / "__init__.py").is_file():
        raise InstallError(f"Hermes host plugin source not found: {source}")
    python = root / ".venv" / "bin" / "python"
    if not python.is_file():
        raise InstallError(
            "checkout environment not prepared; run ./orchestra once first"
        )
    target = hermes_plugin_target(profile)
    if target.exists():
        if not force:
            raise InstallError(
                f"host plugin already installed at {target}; pass --force to replace it"
            )
        shutil.rmtree(target)
    shutil.copytree(source, target)
    (target / INSTALL_MARKER).write_text(
        json.dumps({"root": str(root), "python": str(python)}, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def enable_command(profile: str | None) -> list[str]:
    """Hermes' own activation command for this bundle, scoped to the profile.

    ``-p`` is Hermes' own profile selection (it binds ``HERMES_HOME`` before
    anything else runs), so the command enables into exactly the profile
    :func:`hermes_plugin_target` copied the files into; with no profile the
    bare command honors the ambient ``HERMES_HOME``, the same resolution."""
    command = ["hermes"]
    if profile:
        command += ["-p", profile.strip()]
    return command + ["plugins", "enable", PLUGIN_NAME]


def _report_gateway_injection_grant(profile: str | None) -> None:
    """Add the gateway-injection grant, or report the exact manual edit."""
    path = hermes_config_path(profile)
    state = ensure_gateway_injection_grant(profile)
    if state == "granted":
        print(f"Added plugins.entries.{PLUGIN_NAME}.{GRANT_KEY}: true to {path}")
    elif state == "already":
        print(f"Gateway-injection grant already set in {path}")
    else:
        print(
            f"Orchestra could not add the gateway-injection grant to {path}\n"
            "safely, so the file was left untouched. The plugin is installed\n"
            "and enabled, and reports reach live terminal sessions; delivering\n"
            "into a gateway-served chat needs this grant added by hand:\n\n"
            f"  file: {path}\n\n"
            "  plugins:\n    entries:\n"
            f"      {PLUGIN_NAME}:\n        {GRANT_KEY}: true\n"
        )


def ensure_gateway_injection_grant(
    profile: str | None = None, home: Path | None = None
) -> str:
    """Add ``plugins.entries.<plugin>.allow_gateway_injection: true`` to the
    profile config, returning ``"granted"``, ``"already"`` or ``"manual"``.

    The edit is text-only so the profile's comments and layout survive. The
    candidate is then required to parse to exactly the previously parsed
    settings plus this one grant, and to contain every original line: that
    pair of checks is what makes an unexpected file structure fail closed to
    ``"manual"`` with the file untouched. A profile home with no config file
    gets one created; a missing profile directory is someone else's absence
    and stays manual.
    """
    path = hermes_config_path(profile, home)
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    elif path.parent.is_dir():
        text = ""
    else:
        return "manual"
    try:
        original = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError:
        return "manual"
    if not isinstance(original, dict):
        return "manual"
    section = original.get("plugins")
    if isinstance(section, dict):
        entries = section.get("entries")
        if isinstance(entries, dict):
            owned = entries.get(PLUGIN_NAME)
            if isinstance(owned, dict) and owned.get(GRANT_KEY) is True:
                return "already"
    candidate = _grant_candidate(text)
    if candidate is None:
        return "manual"
    try:
        parsed = yaml.safe_load(candidate)
    except yaml.YAMLError:
        return "manual"
    if parsed != _expected_with_grant(original) or not _inserts_only(text, candidate):
        return "manual"
    mode = path.stat().st_mode if path.is_file() else 0o644
    staging = path.with_name(path.name + ".orchestra-tmp")
    staging.write_text(candidate, encoding="utf-8")
    os.chmod(staging, mode)
    os.replace(staging, path)
    return "granted"


def _expected_with_grant(original: dict) -> dict:
    """The one parse result a rewritten config is required to equal."""
    expected = copy.deepcopy(original)
    section = expected.get("plugins")
    if section is None:
        section = expected["plugins"] = {}
    if not isinstance(section, dict):
        return {"__unreachable__": True}
    entries = section.get("entries")
    if entries is None:
        entries = section["entries"] = {}
    if not isinstance(entries, dict):
        return {"__unreachable__": True}
    owned = entries.get(PLUGIN_NAME)
    if owned is None:
        owned = entries[PLUGIN_NAME] = {}
    if not isinstance(owned, dict):
        return {"__unreachable__": True}
    owned[GRANT_KEY] = True
    return expected


_GRANT_STANZA = [
    "plugins:",
    "  entries:",
    f"    {PLUGIN_NAME}:",
    f"      {GRANT_KEY}: true",
]


def _grant_candidate(text: str) -> str | None:
    """The config text with the grant added, or None when no safe position
    exists.

    Only whole-line insertions and one ``false``->``true`` flip are ever
    produced; a line carrying an inline value, a tab or carriage return, or
    any sequence shape this walker cannot place a mapping child into yields
    None and leaves the file alone. Every position it does take is re-checked
    by the caller's parse and line-preservation gates before a write.
    """
    if "\t" in text or "\r" in text:
        return None
    if not text.strip():
        return _rejoin(_GRANT_STANZA, True)
    lines = text.split("\n")
    ends_with_newline = text.endswith("\n")
    if ends_with_newline:
        lines = lines[:-1]
    start = None
    for index, line in enumerate(lines):
        if not line.strip() or line[:1] in (" ", "\t", "#"):
            continue
        if re.fullmatch(r"plugins:\s*(?:#.*)?", line):
            start = index
            break
        if line.startswith("plugins:"):
            return None
    if start is None:
        return _rejoin(lines + [""] + _GRANT_STANZA, True)
    end = _block_end(lines, start + 1, len(lines), 0)
    children = _child_indent(lines, start + 1, end)
    if children is None:
        return None
    if children == 0:
        return _rejoin(
            lines[: start + 1] + _GRANT_STANZA[1:] + lines[start + 1 :],
            ends_with_newline,
        )
    entries = _find_key(lines, start + 1, end, children, "entries")
    if entries is None:
        return _rejoin(
            lines[: start + 1]
            + [
                " " * children + "entries:",
                " " * (children + DEFAULT_STEP) + f"{PLUGIN_NAME}:",
                " " * (children + 2 * DEFAULT_STEP) + f"{GRANT_KEY}: true",
            ]
            + lines[start + 1 :],
            ends_with_newline,
        )
    entries_index, entries_rest = entries
    if entries_rest and not entries_rest.startswith("#"):
        return None
    entries_end = _block_end(lines, entries_index + 1, end, children)
    entry_children = _child_indent(lines, entries_index + 1, entries_end)
    if entry_children is None:
        return None
    if entry_children == 0:
        return _rejoin(
            lines[: entries_index + 1]
            + [
                " " * (children + DEFAULT_STEP) + f"{PLUGIN_NAME}:",
                " " * (children + 2 * DEFAULT_STEP) + f"{GRANT_KEY}: true",
            ]
            + lines[entries_index + 1 :],
            ends_with_newline,
        )
    owned = _find_key(lines, entries_index + 1, entries_end, entry_children, PLUGIN_NAME)
    if owned is None:
        return _rejoin(
            lines[: entries_index + 1]
            + [
                " " * entry_children + f"{PLUGIN_NAME}:",
                " " * (entry_children + DEFAULT_STEP) + f"{GRANT_KEY}: true",
            ]
            + lines[entries_index + 1 :],
            ends_with_newline,
        )
    owned_index, owned_rest = owned
    if owned_rest and not owned_rest.startswith("#"):
        return None
    owned_end = _block_end(lines, owned_index + 1, entries_end, entry_children)
    owned_children = _child_indent(lines, owned_index + 1, owned_end)
    if owned_children is None:
        return None
    if owned_children == 0:
        return _rejoin(
            lines[: owned_index + 1]
            + [" " * (entry_children + DEFAULT_STEP) + f"{GRANT_KEY}: true"]
            + lines[owned_index + 1 :],
            ends_with_newline,
        )
    grant = _find_key(lines, owned_index + 1, owned_end, owned_children, GRANT_KEY)
    if grant is None:
        return _rejoin(
            lines[: owned_index + 1]
            + [" " * owned_children + f"{GRANT_KEY}: true"]
            + lines[owned_index + 1 :],
            ends_with_newline,
        )
    grant_index, grant_rest = grant
    value, _, comment = grant_rest.partition("#")
    if value.strip().lower() == "true":
        return text
    if value.strip().lower() != "false":
        return None
    flipped = " " * owned_children + f"{GRANT_KEY}: true"
    if comment.strip():
        flipped += " #" + comment
    return _rejoin(lines[:grant_index] + [flipped] + lines[grant_index + 1 :], ends_with_newline)


def _rejoin(lines: list[str], ends_with_newline: bool) -> str:
    return "\n".join(lines) + ("\n" if ends_with_newline else "")


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _block_end(lines: list[str], start: int, limit: int, parent_indent: int) -> int:
    """The first line at or above *parent_indent* that ends this mapping block."""
    for index in range(start, limit):
        if _is_content(lines[index]) and _indent(lines[index]) <= parent_indent:
            return index
    return limit


def _child_indent(lines: list[str], start: int, end: int) -> int | None:
    """The mapping children's indent inside one block, 0 when it has none,
    or None when the block itself is not a plain mapping (a sequence entry
    at the children's own indent, or content dedented below the first child).
    Lines deeper than the children's indent belong to some child's own value
    and are the final parse gate's concern, not this walker's.
    """
    found: int | None = None
    for index in range(start, end):
        if not _is_content(lines[index]):
            continue
        lead = _indent(lines[index])
        if found is None:
            found = lead
        elif lead < found:
            return None
        if lead == found and lines[index].lstrip().startswith("-"):
            return None
    return found if found is not None else 0


def _find_key(
    lines: list[str], start: int, end: int, indent: int, name: str
) -> tuple[int, str] | None:
    """The first ``name:`` mapping line exactly at *indent*, with its rest.
    None when a line at this level is not a readable mapping line."""
    for index in range(start, end):
        if not _is_content(lines[index]) or _indent(lines[index]) != indent:
            continue
        stripped = lines[index].strip()
        if stripped.startswith("-"):
            return None
        key, separator, rest = stripped.partition(":")
        if not separator:
            return None
        if key.strip() == name:
            return index, rest.strip()
    return None


def _inserts_only(text: str, candidate: str) -> bool:
    """True when *candidate* keeps every original line, in order, allowing
    insertions anywhere and exactly one change: a ``false``->``true`` flip
    of the grant line itself. A dropped or altered line anywhere else means
    the walker touched something it should not have."""
    original = text.split("\n")
    joined = candidate.split("\n")
    cursor = 0
    flips = 0
    for line in original:
        matched = False
        while cursor < len(joined):
            if joined[cursor] == line:
                cursor += 1
                matched = True
                break
            if flips < 1 and _is_grant_line(line) and _is_grant_line(joined[cursor]):
                flips += 1
                cursor += 1
                matched = True
                break
            cursor += 1  # an insertion in the candidate, not a lost line
        if not matched:
            return False
    return True


def _is_grant_line(line: str) -> bool:
    return line.strip().startswith(f"{GRANT_KEY}:")