// Read-only Pi LiveView viewer.
//
// Renders one saved Pi session (its append-only session JSONL) using Pi's own
// public components — AssistantMessageComponent, UserMessageComponent,
// ToolExecutionComponent — and Pi's native session parsing
// (parseSessionEntries / buildContextEntries / sessionEntryToContextMessages).
//
// It is a foreground follower, not an agent or a session:
//   * it never executes an agent, never resumes/opens a session, never writes
//     the source file — it only reads it;
//   * it needs no token stream — it renders completed saved messages/tool
//     results, then re-reads to follow newly appended entries;
//   * it stays in the foreground after the subagent finishes so the rendered
//     output stays on screen (retained output) until the surface is closed.
//
// Two foreground modes, chosen by a flag the renderer adapter appends to argv:
//   * default — an arbitrary on-demand view of an existing session: a missing
//     source fails fast because there is nothing to show;
//   * --wait — an automatic open on a native-confirmed source whose log file
//     may not be created yet: print "Waiting for session output" and follow the
//     path until the subagent creates it, then render and keep following. Only
//     the local file is polled; no control-plane retry or readiness callback.
//
// Used as the argv target of RendererAdapter.viewer_command(...). Rendering is
// exported so the real native renderer is covered without a live terminal:
// renderSession(path) returns the same lines the foreground loop prints.

import { readFileSync } from "node:fs";
import { statSync } from "node:fs";
import { basename } from "node:path";

import {
  AssistantMessageComponent,
  ToolExecutionComponent,
  UserMessageComponent,
  SettingsManager,
  buildContextEntries,
  createBashToolDefinition,
  createEditToolDefinition,
  createFindToolDefinition,
  createGrepToolDefinition,
  createLsToolDefinition,
  createPowerShellToolDefinition,
  createReadToolDefinition,
  createWriteToolDefinition,
  initTheme,
  getMarkdownTheme,
  parseSessionEntries,
  sessionEntryToContextMessages,
} from "@earendil-works/pi-coding-agent";
import { Container, Text } from "@earendil-works/pi-tui";

const DEFAULT_WIDTH = 100;
const DEFAULT_OUTPUT_PAD = 1;
const POLL_MS = 1000;

// The native saved-session default expansion. The interactive mode renders a
// loaded session through the same ToolExecutionComponent public API and seeds
// every tool with setExpanded(toolOutputExpanded), whose initial value is false
// (collapsed). The viewer adopts that same default — it neither forces a tool
// body inline nor adds any interactive expand/collapse feature.
const NATIVE_SAVED_EXPANDED = false;

// A headless stand-in for the live TUI. The public ToolExecutionComponent only
// reaches for `ui` to ask for a repaint (invalidate) during an interactive
// update — for example an image transcoder finishing — which a settled saved
// session rendered to stdout never triggers, so the repaint request is a no-op.
const HEADLESS_UI = { requestRender() {} };

// Public, render-only factories for Pi's built-in tools, keyed by the exact
// tool names the native components receive on a saved tool-call. These exported
// factories return a ToolDefinition that carries the renderCall/renderResult
// renderers ToolExecutionComponent needs. The viewer reads only those render
// fields; it never invokes a definition's executor.
const TOOL_FACTORIES = {
  bash: createBashToolDefinition,
  edit: createEditToolDefinition,
  find: createFindToolDefinition,
  grep: createGrepToolDefinition,
  ls: createLsToolDefinition,
  powershell: createPowerShellToolDefinition,
  read: createReadToolDefinition,
  write: createWriteToolDefinition,
};

// Raised when a saved tool-call names a tool the live view has no native
// renderer for (a custom/extension tool). Rather than silently dumping a
// generic raw block — which presents an un-rendered tool as if it were normal
// output — the viewer fails loudly with the tool name and a concrete cause.
export class UnsupportedToolRendererError extends Error {
  constructor(toolName) {
    super(
      `no live renderer for tool "${toolName}"; the read-only live view renders only Pi's built-in tools ` +
        `(${Object.keys(TOOL_FACTORIES).join(", ")}). This session called a custom/extension tool with no ` +
        `registered renderer, so its call is not shown as a generic substitute.`,
    );
    this.name = "UnsupportedToolRendererError";
    this.toolName = toolName;
  }
}

// Build the shared render-only definition registry once, from Pi's public
// tool-definition factories, with the session's cwd so path/provenance rendering
// matches the interactive mode (which builds each tool from sessionManager
// .getCwd()). A factory throwing means the renderer for that built-in tool is
// genuinely unavailable; surface the tool and cause instead of falling back to a
// generic render.
export function toolRenderers(cwd) {
  const registry = new Map();
  for (const [name, factory] of Object.entries(TOOL_FACTORIES)) {
    let definition;
    try {
      definition = factory(cwd);
    } catch (cause) {
      throw new Error(`renderer setup unavailable for built-in tool "${name}": ${cause?.message ?? cause}`);
    }
    registry.set(definition?.name ?? name, definition);
  }
  return registry;
}

// Resolve the actual definition for a saved tool-call. A known built-in returns
// its definition; anything unregistered raises the typed UnsupportedToolRenderer
// error. appendItem catches it per tool and renders an inline error block, so a
// single unregistered tool never aborts the whole render.
function lookupToolDefinition(registry, toolName) {
  const definition = registry.get(toolName);
  if (definition === undefined) throw new UnsupportedToolRendererError(toolName);
  return definition;
}

/** Read a saved session file and parse it with Pi's native parser. */
export function parseSessionFile(path) {
  const text = readFileSync(path, "utf8");
  return parseSessionEntries(text);
}

/**
 * Project the active session entries into context messages, keeping the
 * originating entry's id/timestamp as display metadata (the same mapping the
 * interactive mode builds when it renders saved entries).
 */
export function contextMessages(entries) {
  const context = buildContextEntries(entries);
  const items = [];
  for (const entry of context) {
    if (entry.type === "custom" || (entry.type === "usage" && entry.kind === "cache_warm")) {
      continue;
    }
    for (const message of sessionEntryToContextMessages(entry)) {
      items.push({ message, meta: { id: entry.id, timestamp: entry.timestamp } });
    }
  }
  return items;
}

/**
 * Render a session's saved messages and tool results into terminal lines using
 * Pi's public native components. Returns the full rendered block for the
 * session's current context. The follower diffs this against what is on screen
 * (see {@link screenUpdate}): appending only the new tail when the render merely
 * grew, and clearing + repainting the whole screen when an earlier line changed
 * or the terminal width changed.
 */
export function renderSession(path, options = {}) {
  const width = options.width ?? process.stdout.columns ?? DEFAULT_WIDTH;
  const outputPad = options.outputPad ?? DEFAULT_OUTPUT_PAD;
  const entries = parseSessionFile(path);
  let cwd = ".";
  const header = entries.find((entry) => entry.type === "session");
  if (header && typeof header.cwd === "string") cwd = header.cwd;
  initTheme(SettingsManager.create(cwd).getTheme());
  const markdownTheme = getMarkdownTheme();
  return {
    cwd,
    lines: renderItems(contextMessages(entries), { width, outputPad, markdownTheme, cwd }),
  };
}

/** Build native components for projected items and return the rendered lines. */
export function renderItems(items, options) {
  const { width, outputPad, markdownTheme, cwd } = options;
  // Render-only expand override for verifying native expanded toolOutput styling.
  // It defaults to the native saved-session state, so the foreground follower
  // (which never passes it) keeps rendering exactly as a loaded Pi session does —
  // no interactive expand/collapse feature is added to the viewer.
  const expanded = options.expanded ?? NATIVE_SAVED_EXPANDED;
  // One shared, render-only registry per render, built from the session cwd so
  // every tool component renders the same way the interactive mode would.
  const registry = toolRenderers(cwd);
  const chat = new Container();
  const pendingTools = new Map();
  for (const { message, meta } of items) {
    appendItem(chat, pendingTools, message, meta, { width, outputPad, markdownTheme, cwd, registry, expanded });
  }
  return chat.render(width);
}

// One entry projected onto the right native component, mirroring the
// interactive mode's saved-entry rendering. Tool results attach to the tool
// component created for their matching assistant tool-call.
function appendItem(chat, pendingTools, message, meta, options) {
  const { outputPad, markdownTheme, cwd, registry, expanded } = options;
  switch (message.role) {
    case "user": {
      const text = userText(message);
      if (text) chat.addChild(new UserMessageComponent(text, markdownTheme, outputPad, [], meta?.id, meta?.timestamp));
      break;
    }
    case "assistant": {
      chat.addChild(
        new AssistantMessageComponent(
          message,
          false,
          markdownTheme,
          undefined,
          outputPad,
          [],
          meta?.id,
          meta?.timestamp,
        ),
      );
      for (const content of message.content || []) {
        if (content.type !== "toolCall") continue;
        // Pass the ACTUAL registered definition and the session cwd, exactly as
        // the interactive saved-session path does (getRegisteredToolDefinition +
        // sessionManager.getCwd()). Rendering one tool is isolated so a tool the
        // live view has no renderer for (or whose render-only definition fails
        // to build) shows a loud inline error block instead of aborting the
        // whole transcript. The error is explicit, never a generic raw dump or
        // a guessed substitute renderer; the failed tool is not registered in
        // pendingTools, so its associated result is dropped, not leaked as chat.
        try {
          const definition = lookupToolDefinition(registry, content.name);
          const component = new ToolExecutionComponent(
            content.name,
            content.id,
            content.arguments,
            { outputPad },
            definition,
            HEADLESS_UI,
            cwd,
          );
          component.setExpanded(expanded);
          chat.addChild(component);
          pendingTools.set(content.id, component);
        } catch (error) {
          chat.addChild(rendererErrorBlock(markdownTheme, content.name, error));
        }
      }
      break;
    }
    case "toolResult": {
      const component = pendingTools.get(message.toolCallId);
      if (component) {
        component.updateResult(message);
        pendingTools.delete(message.toolCallId);
      }
      break;
    }
    default:
      // system and other display/state roles carry no readable body; the
      // interactive mode likewise renders nothing for them.
      break;
  }
}

function userText(message) {
  if (typeof message.content === "string") return message.content;
  if (Array.isArray(message.content)) {
    return message.content.filter((c) => c.type === "text").map((c) => c.text).join("");
  }
  return "";
}

// A loud, actionable inline block rendered in place of a single tool the live
// view cannot render. It uses the native markdown theme's own emphasis so it is
// visually distinct, names the tool and the concrete cause, and states plainly
// that no raw arguments or result are substituted — the transcript and the
// viewer both keep running. The public API exposes no error-coloured text
// helper, so the block is made loud with the theme's heading/bold/code/quote
// styling rather than an invented colour.
function rendererErrorBlock(markdownTheme, toolName, error) {
  const unsupported = error instanceof UnsupportedToolRendererError;
  const headline = markdownTheme.heading("LIVE VIEW RENDERER ERROR");
  const detail = markdownTheme.bold(
    unsupported
      ? `no live renderer for tool "${toolName}"`
      : `live renderer failed for tool "${toolName}"`,
  );
  const cause = error?.message ? markdownTheme.code(String(error.message)) : "";
  const guidance = markdownTheme.quote(
    "This tool call could not be rendered and is shown only as this error; no raw arguments or result are substituted. The rest of the session continues below.",
  );
  return new Text([headline, detail, cause, guidance].filter(Boolean).join("\n"), 1, 1);
}

// --- foreground follower (runtime entry) ---

const WAITING_MESSAGE = "Waiting for session output";

function fail(message) {
  process.stderr.write(`liveview: ${message}\n`);
  process.exit(1);
}

// The visible update to make given what is already on screen (prev at prevWidth)
// and the newest full render (lines at the current width). The saved session is
// append-only, so the common case is an exact on-screen prefix with only a new
// tail — return "append" with just that tail (no clear, no reprint). Two cases
// cannot be expressed by appending and instead need a coherent full repaint:
// an earlier line changed (a late tool result re-renders its tool row, so a
// line before the tail no longer matches) or the width changed (every wrapped
// line and the header rule re-flow). Append-only stdout cannot reposition
// already-printed lines, so those must clear + redraw the whole screen rather
// than append a second copy of the transcript. "none" means nothing changed.
// `painted` is false only before the first paint (no header drawn yet).
export function screenUpdate(prev, prevWidth, lines, width, painted) {
  if (!painted) return { action: "repaint" };
  if (width !== prevWidth) return { action: "repaint" };
  let common = 0;
  const n = Math.min(prev.length, lines.length);
  while (common < n && prev[common] === lines[common]) common++;
  if (common === prev.length) {
    const tail = lines.slice(common);
    return tail.length ? { action: "append", tail } : { action: "none" };
  }
  return { action: "repaint" };
}

// Shorten a session id for the header to at most `max` columns while always
// keeping the trailing job suffix (the `-1` / `-2` that distinguishes a run's
// builder from its verifier). A plain leading slice would truncate a 32-hex run
// id straight through that suffix and render two tabs of the same run identical.
export function abbreviateSessionId(raw, max = 24) {
  const id = String(raw).replace(/^orchestra-worker-/, "");
  const suffix = id.match(/-\d+$/)?.[0] ?? "";
  const core = suffix ? id.slice(0, id.length - suffix.length) : id;
  if (id.length <= max) return id;
  const budget = Math.max(1, max - suffix.length - 1); // room for the ellipsis + suffix
  return `${core.slice(0, budget)}\u2026${suffix}`;
}

// The one header the viewer paints, derived only from facts already known: the
// status sidecar's session id/role when present, otherwise the source basename,
// with the job-suffixed id preserved. It is always a string — never undefined —
// so the very first waiting paint (no source, no sidecar) shows a neutral,
// factual header, and the same path later reflects the real session id/role once
// the sidecar arrives. The role is only included when it is actually known; no
// placeholder role is ever invented.
function liveViewHeader(state, path) {
  const role = state?.role ? ` · ${state.role}` : "";
  const id = abbreviateSessionId(state?.session_id ?? basename(path, ".jsonl"));
  return `Orchestra Live View${role}\nSession: ${id}`;
}

// Pure key for the rendered-source cache. Two ticks share a key only when the
// source bytes and the render width are identical, so the cached lines are
// still what renderSession(path) would produce. A change in either dimension
// (creation, append, rewrite, resize) invalidates the cache and forces a fresh
// parse+render. Theme is intentionally excluded: it is derived from the
// session's stable cwd via the cheap SettingsManager read inside renderSession,
// and Pi's configured theme does not change for a saved session.
export function sourceRenderFingerprint(stat, width) {
  return `${stat.size}:${Math.round(stat.mtimeMs)}:${width}`;
}

// Stat the source once per tick. ENOENT is the only expected miss (the
// --wait path for a confirmed-but-not-yet-created file); any other failure is
// a permanent problem (permission, broken symlink, transport) and is surfaced
// loudly rather than masked as "still waiting." Returns a stat object when
// readable, null when ENOENT (waiting), otherwise calls fail() and exits.
function statSource(path) {
  try {
    const stat = statSync(path);
    if (!stat.isFile()) fail(`session source is not a regular file: ${path}`);
    return stat;
  } catch (error) {
    if (error.code === "ENOENT") return null;
    fail(`session source is unreadable: ${path}: ${error.code || error.message}`);
  }
}

function readStatus(path) {
  if (!path) return undefined;
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return undefined;
  }
}

function printFrame(text, width) {
  const theme = getMarkdownTheme();
  const lines = [theme.hr("─".repeat(width)), ...new Text(theme.heading(text), 1, 0).render(width), theme.hr("─".repeat(width)), ""];
  process.stdout.write(lines.join("\n") + "\n");
}

const TERMINAL_LABELS = {
  succeeded: "Completed successfully",
  reported_failure: "Reported failure",
  failed: "Failed",
  cancelled: "Cancelled",
  skipped: "Skipped",
};

// Foreground follow loop. In waiting mode a not-yet-created file is expected:
// announce once and keep following until it appears, then render and follow
// appended entries. Without waiting mode a missing source fails fast. Read-only;
// stays foreground after the subagent finishes until the surface is closed.
//
// The one clear every startup and repaint path emits, in this exact order:
//   ESC[3J erase scrollback, ESC[2J erase the viewport, ESC[H home the cursor.
// Clearing only the viewport (2J) leaves the previous frame in the terminal's
// scrollback, so a repaint stacked another full copy of the transcript above the
// current one — a retained viewer accumulated stale repaints in its history.
// Erasing scrollback (3J) first makes each repaint REPLACE the prior frame rather
// than pile beneath it. Every repaint and the startup wipe reuse this single
// constant; there is no per-role clear path. It only affects the terminal the
// viewer runs in: no focused/ambient cmux tab is cleared and nothing is sent to
// the source.
const CLEAR = "\x1b[3J\x1b[2J\x1b[H";

// Paint the entire visible screen in one coherent snapshot: header rule + the
// current transcript + (when known) the terminal outcome footer. Used for the
// first paint and for every repaint, so the on-screen result is always exactly
// one copy of the session with the footer last.
function paintScreen(header, lines, width, footer) {
  process.stdout.write(CLEAR);
  printFrame(header, width);
  if (lines.length) process.stdout.write(lines.join("\n") + "\n");
  if (footer) printFrame(footer, width);
}

// Foreground follow loop. In waiting mode a not-yet-created file is expected:
// announce once and keep following until it appears, then render and follow
// appended entries. Without waiting mode a missing source fails fast. Updates
// are made via screenUpdate: append the new tail when the render only grew, and
// clear + repaint the whole screen (header, transcript, footer together) when an
// earlier line changed or the width changed. A status-only change publishes the
// footer once without repeating the transcript. Read-only; stays foreground
// after the subagent finishes until the surface is closed.
function runFollower(path, options, { wait = false, statusFile } = {}) {
  let prev = [];
  let prevWidth;
  let painted = false;
  let announcedWaiting = false;
  let header;
  let paintedHeader;
  let footerDrawn;
  let state;
  // Render cache: skip the expensive parse+native-render path when neither the
  // source file's bytes (size + mtimeMs) nor the terminal width changed. The
  // status sidecar is still read every tick so a status-only transition still
  // publishes the footer. A retained terminal session therefore stops paying
  // ~290ms of native render work per tick indefinitely.
  let srcFingerprint;
  let cachedLines = [];
  process.stdout.write(CLEAR); // wipe the shell command line that opened the surface
  initTheme(SettingsManager.create(process.cwd()).getTheme());
  const tick = () => {
    state = readStatus(statusFile) ?? state;
    const width = options.width ?? process.stdout.columns ?? DEFAULT_WIDTH;
    const stat = statSource(path);
    const readable = stat !== null;
    if (!readable && !wait) fail(`session source is not readable: ${path}`);
    try {
      // Re-render only on a real change; reuse the cached render otherwise.
      let lines;
      if (readable) {
        const fingerprint = sourceRenderFingerprint(stat, width);
        if (fingerprint === srcFingerprint) lines = cachedLines;
        else {
          lines = renderSession(path, options).lines;
          cachedLines = lines;
          srcFingerprint = fingerprint;
        }
      } else {
        lines = [];
        srcFingerprint = undefined;
      }
      // One header path, recomputed from current facts each tick (never
      // undefined): a neutral basename-derived header while waiting, upgraded to
      // the real session id/role once the sidecar is read.
      header = liveViewHeader(state, path);
      const footer = TERMINAL_LABELS[state?.status];
      let update = screenUpdate(prev, prevWidth, lines, width, painted);
      // Three transitions need a coherent repaint instead of an append:
      //   * the source switched from absent to present (drop "Waiting")
      //   * the transcript grew after a footer was already drawn (footer stays last)
      //   * a waiting source just became terminal (drop "Waiting", draw footer)
      //   * the header text changed (role/session id became known from the
      //     sidecar) so a "later real session header" is repainted even when the
      //     cached transcript itself did not change
      const ready = readable && announcedWaiting;
      const waitingToTerminal = !readable && wait && announcedWaiting && footer && footer !== footerDrawn;
      const headerChanged = painted && header !== paintedHeader;
      if ((update.action === "append" && footerDrawn) || ready || waitingToTerminal || headerChanged) {
        update = { action: "repaint" };
      }
      if (update.action === "repaint") {
        if (!readable && wait) {
          process.stdout.write(CLEAR);
          printFrame(header, width);
          if (footer) {
            // Core reported a terminal outcome for a source that was never
            // written: show the truthful outcome instead of a perpetual
            // "Waiting" line. Set the latch now so a later tick does not
            // redraw the footer.
            printFrame(footer, width);
            footerDrawn = footer;
            announcedWaiting = false;
          } else if (!announcedWaiting) {
            process.stdout.write(WAITING_MESSAGE + "\n");
            announcedWaiting = true;
          }
        } else {
          paintScreen(header, lines, width, footer);
          if (ready) announcedWaiting = false;
          if (footer) footerDrawn = footer;
        }
      } else if (update.action === "append") {
        process.stdout.write(update.tail.join("\n") + "\n");
        if (footer && footer !== footerDrawn) {
          printFrame(footer, width);
          footerDrawn = footer;
        }
      } else if (footer && footer !== footerDrawn) {
        // Status-only change with the transcript unchanged: publish the footer
        // once, without repeating the rendered source.
        printFrame(footer, width);
        footerDrawn = footer;
      }
      prev = lines;
      prevWidth = width;
      painted = true;
      // After any tick the header on screen equals the current header: every
      // header change forces a repaint above, so append/none imply unchanged.
      paintedHeader = header;
    } catch (error) {
      // Surface a PERMANENT source/setup/render failure loudly and stop, instead
      // of silently redrawing a blank screen forever. A single tool the live view
      // cannot render never reaches here: appendItem isolates it into an inline
      // renderer-error block. Only whole-render failures arrive — a not-yet-read
      // source in default mode, a built-in renderer whose definition cannot be
      // constructed (registry setup), or a native renderer that throws during
      // render. Report the concrete cause and fail rather than substitute a blank
      // or a generic dump. The viewer is read-only: failing it leaves the source
      // and the job untouched.
      fail(`renderer error: ${error?.message ?? error}`);
    }
  };
  tick(); // initial render, waiting announcement, or fail-fast
  const timer = setInterval(tick, POLL_MS);
  const stop = () => {
    clearInterval(timer);
    process.exit(0);
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
}

function parseArgs(argv) {
  const source = argv.find((a) => !a.startsWith("-"));
  const widthArg = argv.find((a) => a.startsWith("--width="));
  const width = widthArg ? Number.parseInt(widthArg.split("=")[1], 10) : undefined;
  const wait = argv.includes("--wait");
  const statusFile = argv.find((a) => a.startsWith("--status-file="))?.slice("--status-file=".length);
  return {
    source,
    options: { width: Number.isFinite(width) ? width : undefined },
    wait,
    statusFile,
  };
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const { source, options, wait, statusFile } = parseArgs(process.argv.slice(2));
  if (!source) fail("usage: viewer.mjs <session.jsonl> [--wait]");
  runFollower(source, options, { wait, statusFile });
}
