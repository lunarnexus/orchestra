"""Hermes host plugin: attach trusted native Hermes sessions to Orchestra core.

``register(ctx)`` is the Hermes plugin entry (``plugin.yaml`` beside this file).
It registers the two hooks that own one attachment lifecycle per native
session, plus the native message observer that confirms a scheduled report was
actually admitted:

* ``on_session_open`` — bind the host-assigned native ``session_id`` (never a
  prompt- or model-selected identity) to one Orchestra core process by
  constructing the sibling :mod:`bridge` ``SessionBridge`` with a
  session-bound injector and a session-bound context reader (the session's
  native conversation text through Hermes' storage interface, read from the
  profile home bound at this open), then start the bridge. The injector
  delivers through Hermes ``ctx.inject_message`` keyed
  on the delivery route the gateway bound around this hook delivery (read
  inside the hook via ``gateway.session_context.bound_session_key()``) — the
  stable routing key the host's injector admits, not the native terminal
  session id —
  while the hook's ``session_id`` stays the bridge's scope label and the
  history read's session id. The core it launches also runs as the Hermes
  profile the bound session belongs to (the session's profile name, resolved
  through Hermes' own profile table), because one gateway process serves
  several profiles and its own ``HERMES_HOME`` is only the launch profile.
  When no route is bound, or no profile resolves, the attachment is refused:
  no core process starts rather than a delivery target or a profile is
  invented.
  An attachment that cannot be built or started is refused the same way: the
  real cause goes to the log and the hook returns, so a broken install never
  raises into the host's hook dispatch.
* ``on_session_finalize`` — close that session's bridge. This is the
  supported session-teardown event (terminal/TUI teardown, gateway reset and
  shutdown). ``on_session_end`` is NOT the shutdown event: it fires at every
  turn finalization, and closing there would detach the session between turns.
* ``pre_llm_call`` — the native message observer. Hermes fires it per turn
  with the native ``session_id`` and the ORIGINAL ``user_message``; exactly
  those two strings cross, unchanged, to that session's bridge as one
  observation (``bridge.SessionBridge.observe_native_message``), because a
  scheduled report is admitted only when the session actually shows its text.
  The observer answers ``None``, the native no-op: ``pre_llm_call`` may inject
  context or veto a turn, and doing either here would change the prompt this
  observer exists only to watch. A session with no attachment — never
  attached, or finalized — has no bridge to observe, and a payload that is not
  two strings forwards nothing.

Marked Orchestra subagents never attach: the no-nesting rule is read from the
core-owned ``orchestra.dispatch_guard`` rather than re-implemented, and it is
asked ONCE, in ``register``, before any hook, command, model tool or middleware
is registered — the rule reads one process-wide marker, so an opened session
can never answer differently. That rule is read only from the core this bundle
resolves — the checkout its ``install.json`` pins, or the checkout the bundle
ships in when no record was ever written — and an ``orchestra`` that resolves
anywhere else, an unreadable rule, and an unusable resolution each fail closed
(nothing at all is registered: no command, no hook, no core process) with the
real cause logged, so the host is never governed by some other checkout's rule.
A marked child therefore exposes no orchestration control and opens no parent
connection, and a half state where sessions attach without their controls is
not reachable.

A third registration exposes the Orchestra controls natively as ONE command
family: ``/orch [subcommand]``. Bare ``/orch`` is ``help``; every served
subcommand sends one request to the originating session's attached core and
returns the core's own readable text — never a JSON envelope, and a reply
without the core's text field is reported as the malformed reply it is rather
than dumped. ``/orch do <goal>`` is the core's ``dispatch`` operation: the
sub-argument text is the assignment goal and the originating identity comes
from the native command context's ``session_id`` keyword — never from prompt
or model text. Two of the core's optional dispatch fields are exposed as
command options under the repository's existing names, ``--role ROLE`` and
``--task-label LABEL`` (the core dispatch payload's ``role`` and
``taskLabel``), read only where they open the text, before the goal, so the
rest of the text — option words and spacing included — is the assignment as
typed; the handler adds no other parsing or metadata policy of its
own, and no context option is invented because core's dispatch surface
exposes none beyond these. Validation, admission, and the acknowledgement all
stay core-owned, so a blank goal reaches core and core's real rejection is
what the user reads.

The subcommand names are core-owned, never a second list kept here: they come
from the core's host-registration metadata (``python -m orchestra tool-info``,
the same one-shot entry the Pi adapter registers from) read with the
interpreter the install record pins. That list is what the command forwards,
what its usage hint and readable refusals state, and what its help surface
carries. ``on`` and ``off`` set core's mode for the current native session.
The request middleware reads that session's core-owned instructions and
appends them to the native system layer without changing conversation history.
``liveview`` stays out of the usage until the host can serve it.
When the metadata read is unusable the command is not registered at all and
the real cause is logged: a control that cannot state its own surface would
advertise a broken feature, while attachment and report delivery stay
independent of it.

Native completion on this host is command-name completion only: Hermes
completes registered plugin command names (``/orch``) from its live plugin
registry, but its argument completer consults only the built-in command
registry (``hermes_cli/commands_completion.py``), which plugins cannot extend.
Subcommand completion has no native surface here, so the usage hint and core's
own ``help`` text carry it; no parallel completer is invented.

Model tools are registered from core metadata. The request middleware removes
their schemas when Orchestra is off or the native session is not attached;
the tool handlers independently check mode before forwarding to core.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from contextvars import copy_context
from pathlib import Path
from typing import Any

from .bridge import (
    INSTALL_MARKER,
    BridgeError,
    SessionBridge,
    default_env,
    install_record,
    orchestra_root,
    session_env,
)

logger = logging.getLogger(__name__)

# This bundle's own directory: quoted in a refusal so an install that cannot
# resolve its core says which install that is.
_HOST_DIR = Path(__file__).resolve().parent


def native_context_text(session_id: str, hermes_home: str) -> str:
    """The bound session's native conversation text, read through Hermes'
    storage interface from *hermes_home* — the profile home the session's open
    was delivered under, named by the caller. The bridge reads on its own
    thread, where Hermes' context-local profile scope is not bound, so a
    lookup here would answer for the host process's launch profile store
    instead of this session's. user/assistant message text only — no system
    instructions, tool payloads, or reasoning. A session with no such messages
    genuinely yields "" (the bridge reports that as the real capture)."""
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(Path(hermes_home)) as store:
        messages = store.messages.read_conversation(session_id)
    lines: list[str] = []
    for message in messages:
        if message.role not in ("user", "assistant"):
            continue
        text = _content_text(message.content)
        if text.strip():
            lines.append(f"{message.role}: {text}\n")
    return "".join(lines)


def _content_text(content: Any) -> str:
    """A message's text: plain strings as stored; multimodal content joined
    from its text parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    return ""


def _core_src() -> Path:
    """The source tree this bundle resolves its core from.

    The root comes from the bridge's shared sidecar resolver, so the guard read
    here and the core launch follow one rule: an installed copy resolves from
    the ``install.json`` the installer wrote beside it (never from the Hermes
    installation location), and a bundle running from its own checkout keeps the
    checkout-location derivation as the no-record fallback. Raises
    :class:`BridgeError` naming the real cause when a record exists but cannot
    be read, or when the resolved root carries no core package: an installed
    copy never falls back to whatever ``orchestra`` the host process happens to
    be able to import.
    """
    root = orchestra_root()
    src = root / "src"
    if not (src / "orchestra").is_dir():
        raise BridgeError(
            f"no Orchestra core package at {src}: the resolved root {root} "
            f"(recorded in {INSTALL_MARKER} beside this module, or this bundle's "
            "own checkout when no install record was written) is not an "
            "Orchestra checkout"
        )
    return src


def _core_dispatch_guard() -> Any:
    """The core-owned no-nesting rule module, read only from the core this
    bundle resolves (:func:`_core_src`).

    The resolved source tree leads ``sys.path``, the same precedence
    :func:`bridge.default_env` gives it in the core process's ``PYTHONPATH``, so
    the guard and the launched core are the same checkout. The module that
    answers is then checked against that tree: an ``orchestra.dispatch_guard``
    that came from anywhere else raises with both paths in the cause, so a core
    another checkout supplied is never the one that governs this host.
    """
    src = _core_src()
    entry = str(src)
    if entry not in sys.path:
        sys.path.insert(0, entry)
    try:
        from orchestra import dispatch_guard
    except ImportError as exc:
        raise BridgeError(
            f"orchestra.dispatch_guard is not importable from {src}: {exc}"
        ) from exc
    loaded = getattr(dispatch_guard, "__file__", None)
    resolved = (
        Path(loaded).resolve() if isinstance(loaded, (str, os.PathLike)) else None
    )
    if resolved is None or not resolved.is_relative_to(src.resolve()):
        raise BridgeError(
            f"orchestra.dispatch_guard resolves to {loaded or 'an unknown location'}, "
            f"not to the core at {src}: this host reads the no-nesting rule only "
            "from the Orchestra checkout its install record pins"
        )
    return dispatch_guard


def _may_attach() -> bool:
    """Whether this process may start a parent core connection, per the
    core-owned no-nesting rule (``orchestra.dispatch_guard``): a marked
    Orchestra child never attaches. The rule is read from the core this bundle
    resolves — never re-implemented, and never read from another checkout — and
    any unusable resolution answers False with the real cause logged, so no
    command is registered and no session attaches."""
    try:
        dispatch_guard = _core_dispatch_guard()
    except BridgeError as exc:
        logger.warning(
            "Orchestra core is unusable for the Hermes host at %s: %s; "
            "no native session will attach and no /orch command is registered",
            _HOST_DIR,
            exc,
        )
        return False
    return bool(dispatch_guard.orchestra_can_dispatch(os.environ))


def _bound_route() -> str:
    """The delivery route the gateway bound around this hook delivery:
    ``gateway.session_context.bound_session_key()`` — the session's stable
    routing key (its ``live.route``), which is what the host's message
    injector admits as ``session_key``. ``""`` when none is bound: there is
    no environment fallback, so the caller refuses the attachment instead of
    substituting another identity as the delivery target."""
    try:
        from gateway.session_context import bound_session_key
    except ImportError:
        logger.warning(
            "gateway.session_context is not importable from the Hermes host; "
            "no delivery route can be bound for new sessions"
        )
        return ""
    return bound_session_key()


def _session_hermes_home() -> str:
    """The Hermes home of the profile the session being opened belongs to, or
    ``""`` when the host is not running inside that profile's scope.

    This is the job's profile selection, and the profile scope Hermes
    delivers this hook under is the only native fact that names it: the
    gateway opens a local session inside the owning profile's runtime scope —
    ``_profile_runtime_scope(<profile home>)`` around the ``on_session_open``
    invocation in ``gateway/session_open.py`` — so inside the callback
    Hermes' profile-scoped readers answer for the session's own profile. The
    installed docs state the same contract ("It runs in the agent that owns
    the session, so on a gateway serving several agents each agent's plugins
    see only their own sessions"), and Hermes' own open-hook test reads the
    profile home from inside the callback to prove it.

    ``hermes_constants.get_hermes_home_override()`` is that scope's home and
    nothing more: it answers ``None`` outside a bound scope, so — unlike
    ``get_hermes_home()`` — it can never fall through to this process's
    ``HERMES_HOME``. On a gateway serving several profiles that home is the
    launch profile, and a core that inherited it would run this session's
    jobs against the wrong provider. The per-turn session var is not a
    substitute: ``gateway/session_context.py`` binds ``HERMES_SESSION_PROFILE``
    in ``set_session_vars`` for a served turn, while this delivery binds only
    the route key, so reading it here would answer ``""`` for every session.
    No profile name is composed into a path here either: the scope already
    names the directory, so no resolver and no traversal surface.

    A missing scope, a read that failed, and a home that is not a directory
    all answer ``""``, so the caller refuses the attachment rather than
    starting work under a profile nobody selected."""
    try:
        from hermes_constants import get_hermes_home_override
    except ImportError:
        logger.warning(
            "hermes_constants is not importable from the Hermes host; no profile "
            "scope can be resolved for new sessions"
        )
        return ""
    try:
        home = get_hermes_home_override()
    except Exception as exc:  # noqa: BLE001 - a host read that failed is no profile
        logger.warning("the bound Hermes profile scope could not be read: %s", exc)
        return ""
    if not home:
        logger.info(
            "no Hermes profile scope is bound for this session; the profile is unknown"
        )
        return ""
    path = Path(home)
    if not path.is_dir():
        logger.warning("the bound Hermes profile home %s is not a directory", path)
        return ""
    return str(path)


# The core's host-registration metadata entry, the same one-shot read the Pi
# adapter registers its command and tools from: ``python -m orchestra
# tool-info``. It is read with the interpreter the install record pins because
# the host's own interpreter cannot run core — the same rule
# :func:`bridge.default_argv` follows — so the command description and the
# subcommand names have exactly one owner: core.
_TOOL_INFO_ARGS = ("-m", "orchestra", "tool-info")
# Bounded wait for the one-shot metadata read (a hung core must not hang the
# host's plugin load).
_TOOL_INFO_TIMEOUT_S = 10.0
# How much of the core's own output survives in a failure cause.
_CAUSE_CHARS = 400

# The subcommand names this host does not serve yet, filtered out of core's
# list: ``on``/``off`` drive the host's own core lifecycle and core-owned mode,
# and ``liveview`` needs the host's renderer and event stream. All three are
# later slices, so they are refused readably here and kept out of the
# advertised usage rather than presented as working controls.
_UNSERVED_SUBCOMMANDS = frozenset({"liveview"})

# The argument shape of the subcommands whose text this handler splits. The
# names come from core's metadata; only the shapes are host-owned, because this
# handler is what parses them.
_SUBCOMMAND_ARGS = {
    "do": "[--role ROLE] [--task-label LABEL] <goal>",
    "history": "[N]",
    "stop": "<run-id>",
}

# The one subcommand whose name is not the core operation it routes to. Every
# other served name IS its core operation name (session.py READ_OPERATIONS /
# CONTROL_OPERATIONS), so the host keeps no parallel operation catalog.
_SUBCOMMAND_OPERATIONS = {"do": "dispatch", "on": "mode", "off": "mode"}
_TOOL_NAMES = {"dispatch": "orch_dispatch", "status": "orch_status"}

# The core's optional dispatch fields the native dispatch command exposes as
# options. The option names are the repository's existing ones (the core
# command entry's dispatch options); the payload keys are the ones the core's
# dispatch operation reads.
_DISPATCH_OPTIONS = {"--role": "role", "--task-label": "taskLabel"}


class CommandMetadataError(Exception):
    """The core command metadata is unusable; the message is the real cause."""


def core_tool_info() -> dict[str, Any]:
    """The core's command and model-tool metadata.

    Read through the core's own ``tool-info`` entry with the recorded
    interpreter and the environment the core launch uses. Raises
    :class:`CommandMetadataError` with the real cause when the read is
    unusable — the command surface is never guessed, defaulted, or hardcoded.
    """
    try:
        record = install_record()
    except BridgeError as exc:
        raise CommandMetadataError(str(exc)) from exc
    argv = [sys.executable if record is None else record["python"], *_TOOL_INFO_ARGS]
    try:
        completed = subprocess.run(
            argv,
            env=default_env(),
            capture_output=True,
            text=True,
            timeout=_TOOL_INFO_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandMetadataError(f"core tool-info could not run: {exc}") from exc
    if completed.returncode != 0:
        cause = (completed.stderr or completed.stdout).strip()[:_CAUSE_CHARS]
        raise CommandMetadataError(
            f"core tool-info exited {completed.returncode}: {cause or 'no output'}"
        )
    try:
        parsed = json.loads(completed.stdout)
    except ValueError as exc:
        raise CommandMetadataError(
            "core tool-info returned malformed JSON: "
            f"{completed.stdout.strip()[:_CAUSE_CHARS]!r}"
        ) from exc
    command = parsed.get("command") if isinstance(parsed, dict) else None
    if not isinstance(command, dict):
        raise CommandMetadataError("core tool-info carries no 'command' metadata")
    description = command.get("description")
    subcommands = command.get("subcommands")
    if not isinstance(description, str) or not description.strip():
        raise CommandMetadataError(
            "core tool-info command metadata has no description"
        )
    if (
        not isinstance(subcommands, list)
        or not subcommands
        or not all(isinstance(name, str) and name.strip() for name in subcommands)
    ):
        raise CommandMetadataError(
            "core tool-info command metadata has no non-empty 'subcommands' list"
        )
    return {**parsed, "description": description, "subcommands": list(subcommands)}


def _subcommand_hint(subcommands: Sequence[str]) -> str:
    """The argument hint for the served subcommands, e.g.
    ``[help|history [N]|stop <run-id>]``."""
    return "[" + "|".join(
        f"{name} {_SUBCOMMAND_ARGS[name]}" if name in _SUBCOMMAND_ARGS else name
        for name in subcommands
    ) + "]"


def _usage(subcommands: Sequence[str]) -> str:
    """The command's one usage line, built from the same served subcommands."""
    return f"/orch {_subcommand_hint(subcommands)}"


def _native_tool_name(tool: Any) -> str | None:
    if not isinstance(tool, dict):
        return None
    function = tool.get("function")
    name = (function if isinstance(function, dict) else tool).get("name")
    return name if isinstance(name, str) else None


def _append_system_instructions(
    request: dict[str, Any], instructions: str,
) -> dict[str, Any] | None:
    def append(text: str) -> str:
        return f"{text}\n\n{instructions}" if text else instructions

    # Responses and Anthropic have a separate system-layer field.
    for field in ("instructions", "system"):
        value = request.get(field)
        if isinstance(value, str):
            return {**request, field: append(value)}
        if field == "system" and isinstance(value, list):
            return {**request, field: [*value, {"type": "text", "text": instructions}]}

    # Preserve the native role (including developer for reasoning models),
    # its placement, and all ordinary conversation messages.
    messages = request.get("messages")
    if isinstance(messages, list):
        for index, message in enumerate(messages):
            if not isinstance(message, dict) or message.get("role") not in ("system", "developer"):
                continue
            content = message.get("content")
            if isinstance(content, str):
                content = append(content)
            elif isinstance(content, list):
                content = [*content, {"type": "text", "text": instructions}]
            else:
                continue
            return {**request, "messages": [
                *messages[:index], {**message, "content": content}, *messages[index + 1:],
            ]}
    return None


def _dispatch_status_notice(ctx: Any) -> Callable[[dict[str, Any]], None]:
    """Bind one editable notice to the session opening this bridge."""
    session_context = copy_context()
    notice = None
    displayed = None

    def on_status(frame: dict[str, Any]) -> None:
        nonlocal notice, displayed
        limit = frame.get("concurrency_limit")
        roles = frame.get("running_roles")
        if type(limit) is not int or limit <= 0 or not isinstance(roles, dict):
            return
        if any(type(count) is not int or count <= 0 for count in roles.values()):
            return
        running = sum(roles.values())
        if running == 0 and notice is None:
            return
        text = f"{running}/{limit} dispatches running"
        if text == displayed:
            return
        try:
            if notice is None:
                # The bridge reader thread does not inherit the native binding.
                handle = session_context.run(ctx.post_message, text)
                if not (handle.ok or handle.pending):
                    return
                notice = handle
            elif not notice.edit(text).get("ok"):
                return
            displayed = text
        except Exception:  # A display failure must not interrupt report delivery.
            logger.warning("Could not display Orchestra dispatch status", exc_info=True)

    return on_status


class SessionAttacher:
    """One plugin registration's attachments: native session id to bridge,
    with each bridge's report delivery keyed on that session's bound route,
    and the native commands routing each invocation to its originating
    session's bridge."""

    def __init__(self, ctx: Any) -> None:
        # Use the Hermes PluginContext without importing the host runtime.
        self._ctx = ctx
        self._lock = threading.Lock()
        self._bridges: dict[str, SessionBridge] = {}
        self._modes: dict[str, str] = {}
        self._actions: tuple[str, ...] = ()
        # The subcommand names this host forwards, from the core metadata read
        # (see :meth:`serve`). Empty until core's metadata is known, so no
        # subcommand is ever accepted on a guessed surface.
        self._subcommands: tuple[str, ...] = ()

    def serve(self, subcommands: Sequence[str]) -> None:
        """Adopt the served subcommand names from core's metadata: every name
        core lists except the ones this host cannot serve."""
        self._subcommands = tuple(
            name for name in subcommands if name not in _UNSERVED_SUBCOMMANDS
        )

    def register_tools(self, metadata: dict[str, Any]) -> None:
        actions = metadata.get("actions")
        if not isinstance(actions, list) or not all(isinstance(action, str) for action in actions):
            logger.warning("Invalid core management actions; Orchestra model tools were not registered")
            return
        self._actions = tuple(action for action in actions if action not in _UNSERVED_SUBCOMMANDS)
        schemas = []
        for operation, name in _TOOL_NAMES.items():
            info = metadata.get(operation)
            params = info.get("params") if isinstance(info, dict) else None
            required = "goal" if operation == "dispatch" else "action"
            if (not isinstance(params, dict) or required not in params
                    or not all(isinstance(value, str) for value in params.values())
                    or not isinstance(info.get("description"), str)):
                logger.warning("Invalid core metadata for %s; Orchestra model tools were not registered", name)
                return
            properties = {
                key: {"type": "integer" if key == "limit" else "string", "description": description}
                for key, description in params.items() if key != "sessionId"
            }
            if operation == "status":
                properties["action"]["enum"] = list(self._actions)
            schemas.append((operation, name, {
                "name": name, "description": info["description"],
                "parameters": {"type": "object", "properties": properties,
                               "required": [required], "additionalProperties": False},
            }))
        for operation, name, schema in schemas:
            def handler(arguments: dict[str, Any], *, session_id: str = "",
                        _operation: str = operation, **kwargs: Any) -> str:
                return self.on_tool(_operation, arguments, session_id=session_id)
            self._ctx.register_tool(name=name, toolset="orchestra", schema=schema, handler=handler)

    def _enabled_bridge(self, session_id: str) -> SessionBridge | None:
        with self._lock:
            bridge = self._bridges.get(session_id)
            mode = self._modes.get(session_id)
        if bridge is None:
            return None
        if mode is None:
            result = bridge.request("initial-mode", {})
            initial = result.get("mode") if isinstance(result, dict) else None
            if initial not in ("on", "off"):
                raise BridgeError("Orchestra core returned no valid initial mode")
            with self._lock:
                if self._bridges.get(session_id) is not bridge:
                    return None
                mode = self._modes.setdefault(session_id, initial)
        return bridge if mode == "on" else None

    def on_tool(self, operation: str, arguments: dict[str, Any], *, session_id: str) -> str:
        try:
            bridge = self._enabled_bridge(session_id)
            if bridge is None:
                raise BridgeError("Orchestra model tools are not enabled for this session")
            if operation == "dispatch":
                fields = ("goal", "role", "taskLabel", "additionalContext")
            else:
                operation = arguments.get("action")
                if operation not in self._actions:
                    raise BridgeError("Unsupported Orchestra management action")
                fields = ("limit",) if operation == "history" else ("runId",) if operation == "stop" else ()
            payload = {key: arguments[key] for key in fields if key in arguments}
            return json.dumps(bridge.request(operation, payload))
        except BridgeError as exc:
            return json.dumps({"error": str(exc)})

    # -- hooks ---------------------------------------------------------------

    def on_session_open(
        self, session_id: str = "", platform: str = "", reason: str = "",
        **kwargs: Any,
    ) -> None:
        """Attach one opened native session: its host-assigned identity binds
        one core process, with the session-bound injector and context reader.
        The injector's ``session_key`` is the delivery route the gateway bound
        around this hook delivery, read inside the hook — never inferred from
        the hook's ``session_id``, which stays the bridge's scope label and
        the history read's id. The core this attachment launches runs as the
        profile the session belongs to, read from the profile scope Hermes
        delivers this hook under; with no profile scope bound the attachment
        is refused, so no job can start under whatever profile the host
        process happens to run as. That same captured home is the store the
        context reader reads this session's history from, because the bridge
        reads on its own thread, where no Hermes profile scope is bound. The
        no-nesting rule is NOT re-read here: ``register`` refused to register
        these hooks at all when the core-owned rule said this process may not
        attach. A second client opening the same session does not attach twice;
        with no route bound the attachment is refused."""
        if not isinstance(session_id, str) or not session_id.strip():
            return
        route = _bound_route()
        if not route:
            logger.info(
                "no delivery route bound for session %s; refusing the attachment",
                session_id,
            )
            return
        hermes_home = _session_hermes_home()
        if not hermes_home:
            logger.info(
                "no Hermes profile resolved for session %s; refusing the attachment "
                "rather than running this session's jobs under the host process's "
                "own profile",
                session_id,
            )
            return
        with self._lock:
            if session_id in self._bridges:
                return
            ctx = self._ctx
            try:
                bridge = SessionBridge(
                    session_id,
                    injector=lambda text, _route=route: ctx.inject_message(
                        text, role="user", session_key=_route
                    ),
                    # The profile home bound at this open is closed over with
                    # the session id: the bridge's reader thread has no Hermes
                    # profile scope bound, so the home must come with the read.
                    context_reader=lambda _sid=session_id, _home=hermes_home: (
                        native_context_text(_sid, _home)
                    ),
                    env=session_env(hermes_home),
                    on_status=_dispatch_status_notice(ctx),
                )
                bridge.start()
            except BridgeError as exc:
                # A hook that raised would surface inside the host's own command
                # dispatch: the real cause goes to the log and this session
                # simply stays unattached.
                logger.error(
                    "no Orchestra core attached to native session %s: %s",
                    session_id,
                    exc,
                )
                return
            self._bridges[session_id] = bridge

    def on_pre_llm_call(
        self, session_id: Any = "", user_message: Any = "", **kwargs: Any,
    ) -> None:
        """Forward one native message observation to the opened session's bridge.

        The hook's native ``session_id`` and original ``user_message`` are the
        only things that cross, verbatim: the bridge owns the whole verdict
        (whether the text confirms its one armed report receipt), so the host
        rewrites nothing and keeps no delivery state of its own. Answering
        ``None`` is Hermes' no-op for this hook — no injected context and no
        veto — so the observed turn's prompt and context are untouched.

        The lookup is the bridge table, which only an attachment adds to and
        ``on_session_finalize`` removes from, so an unattached, refused, or
        finalized session is ineligible here rather than observed into a
        closed connection. A payload whose two fields are not strings (the
        hook can carry multimodal message content) names no message text and
        forwards nothing."""
        if not isinstance(session_id, str) or not isinstance(user_message, str):
            return
        with self._lock:
            bridge = self._bridges.get(session_id)
        if bridge is None:
            return
        bridge.observe_native_message(session_id=session_id, text=user_message)

    def on_session_finalize(
        self, session_id: str | None = None, platform: str = "",
        **kwargs: Any,
    ) -> None:
        """Close the finalized session's bridge on real session teardown.
        A None id (no active session existed) closes any remaining
        attachments, so a shutdown without ids cannot orphan a core process."""
        with self._lock:
            if session_id is None:
                bridges = list(self._bridges.values())
                self._bridges.clear()
                self._modes.clear()
            else:
                bridge = self._bridges.pop(session_id, None)
                self._modes.pop(session_id, None)
                bridges = [] if bridge is None else [bridge]
        for bridge in bridges:
            bridge.close()

    def on_llm_request(
        self, *, request: dict[str, Any], session_id: str = "", **kwargs: Any,
    ) -> dict[str, Any] | None:
        try:
            bridge = self._enabled_bridge(session_id)
        except BridgeError as exc:
            logger.warning("Could not read Orchestra mode: %s", exc)
            bridge = None
        if bridge is None:
            tools = request.get("tools")
            if not isinstance(tools, list):
                return None
            retained = [tool for tool in tools if _native_tool_name(tool) not in _TOOL_NAMES.values()]
            return {"request": {**request, "tools": retained}} if len(retained) != len(tools) else None
        try:
            result = bridge.request("orchestrator-instructions", {})
        except BridgeError as exc:
            logger.warning("Could not read Orchestra system guidance: %s", exc)
            return None
        instructions = result.get("instructions") if isinstance(result, dict) else None
        if not isinstance(instructions, str) or not instructions:
            return None
        updated = _append_system_instructions(request, instructions)
        if updated is None:
            logger.warning("No supported native system layer for Orchestra guidance")
            return None
        return {"request": updated}

    # -- native command -------------------------------------------------------

    def _dispatch_fields(self, raw_args: str) -> tuple[dict[str, Any], str]:
        """Split the dispatch command's raw text into the core's optional
        dispatch fields and the assignment goal. Options are read ONLY at the
        start: parsing stops at the first token that is not one of the exposed
        options, and everything from there on is the goal exactly as typed —
        literal option words and the text's own spacing included. An option
        needs a following token to be an option; otherwise its text stays part
        of the goal. Text that opens with no option yields no fields and the
        raw text unchanged as the goal, and the goal's own validity stays
        core-owned."""
        fields: dict[str, Any] = {}
        goal = raw_args
        while True:
            parts = goal.split(maxsplit=2)
            key = _DISPATCH_OPTIONS.get(parts[0]) if parts else None
            if key is None or len(parts) < 2:
                return fields, goal
            fields[key] = parts[1]
            goal = parts[2] if len(parts) > 2 else ""

    def on_control_command(self, raw_args: str, *, session_id: str = "") -> str:
        """The native Orchestra command family (``/orch [subcommand]``): one
        request through the ORIGINATING session's attached core, answered with
        the core's own readable text. Bare ``/orch`` is ``help``.

        ``do`` is the core's ``dispatch`` operation: its sub-argument text is
        the assignment goal and the originating identity is the native command
        context's ``session_id`` (never prompt or model text), with only the two
        exposed dispatch options split out when they open the text — core owns
        validation, admission, and the acknowledgement, so a blank goal crosses
        and core's own rejection answers, and an option word inside the
        assignment is assignment text. ``history`` takes one optional limit token: the host
        parses only the syntax boundary (digits to an integer), while the
        value verdict — integer, positive — stays core-owned, so a
        non-integer token is relayed as typed and core's real validation
        answers. ``stop``'s run id is relayed as typed, so the core's
        ownership guard and terminality verdicts answer for the run.

        A name core lists that this host cannot serve, and a name core does not
        list at all, are each refused readably with the usage line and send no
        request: the refusal is the answer, never a success-shaped reply."""
        tokens = raw_args.strip().split()
        subcommand = tokens[0] if tokens else "help"
        usage = _usage(self._subcommands)
        if subcommand not in self._subcommands:
            if subcommand in _UNSERVED_SUBCOMMANDS:
                return (
                    f"/orch {subcommand} is not available on this host. "
                    f"Usage: {usage}"
                )
            return f"Unknown /orch control {subcommand!r}. Usage: {usage}"
        with self._lock:
            bridge = self._bridges.get(session_id)
        if bridge is None:
            return "No Orchestra core is attached to this session."
        arguments: dict[str, Any] = {}
        if subcommand in ("on", "off"):
            arguments["mode"] = subcommand
        elif subcommand == "do":
            # Everything after the subcommand token, as the caller typed it:
            # only options typed before the goal are split off, and whatever
            # text remains (however empty) is the goal core validates.
            fields, goal = self._dispatch_fields(
                raw_args.strip()[len(subcommand):].lstrip()
            )
            arguments = {"goal": goal, **fields}
        elif subcommand == "history" and len(tokens) > 1:
            token = tokens[1]
            try:
                arguments["limit"] = int(token)
            except ValueError:
                # Core owns the value verdict: relay the token as typed.
                arguments["limit"] = token
        elif subcommand == "stop" and len(tokens) > 1:
            # The run id crosses as typed: the core's own queue read decides
            # whether the run exists and is owned by this session.
            arguments["runId"] = tokens[1]
        operation = _SUBCOMMAND_OPERATIONS.get(subcommand, subcommand)
        try:
            result = bridge.request(operation, arguments)
        except BridgeError as exc:
            # The core's real cause, never a success-shaped fallback.
            return f"Orchestra {subcommand} failed: {exc}"
        if operation == "mode":
            if not isinstance(result, dict) or result.get("mode") != subcommand:
                return f"Orchestra {subcommand} got a malformed core mode reply."
            with self._lock:
                if self._bridges.get(session_id) is bridge:
                    self._modes[session_id] = subcommand
        if isinstance(result, dict) and isinstance(result.get("text"), str):
            # The core-rendered readable text (help/doctor/status/history/
            # roles/stop/dispatch all answer with it), presented as-is.
            return result["text"]
        # A core reply carrying no readable text is reported as the malformed
        # reply it is: the raw envelope is never shown to the user.
        return (
            f"Orchestra {subcommand} got a malformed core reply: "
            "the reply carried no result text."
        )


def register(ctx: Any) -> None:
    """Hermes plugin entry: the core-owned no-nesting gate, then the session
    attachment hooks and the one native ``/orch`` command family.

    The no-nesting rule is asked here, once, before ANYTHING is registered: a
    marked Orchestra child (and any process whose core resolution is unusable)
    registers no hook, command, model tool or middleware, so a launched
    subagent neither exposes an orchestration control nor starts a core
    process, and no session can attach afterwards. An unmarked parent
    registers ``/orch`` only on a usable core metadata read, with the
    description and subcommand surface core states."""
    if not _may_attach():
        return
    attacher = SessionAttacher(ctx)
    ctx.register_hook("on_session_open", attacher.on_session_open)
    ctx.register_hook("on_session_finalize", attacher.on_session_finalize)
    ctx.register_hook("pre_llm_call", attacher.on_pre_llm_call)
    try:
        metadata = core_tool_info()
    except CommandMetadataError as exc:
        logger.warning(
            "Orchestra command metadata is unusable; no /orch command was "
            "registered: %s",
            exc,
        )
        return
    attacher.serve(metadata["subcommands"])
    attacher.register_tools(metadata)
    ctx.register_middleware("llm_request", attacher.on_llm_request)
    ctx.register_command(
        "orch",
        attacher.on_control_command,
        description=metadata["description"],
        args_hint=_subcommand_hint(attacher._subcommands),
    )
