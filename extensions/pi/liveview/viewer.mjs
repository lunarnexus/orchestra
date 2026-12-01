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
  initTheme,
  getMarkdownTheme,
  parseSessionEntries,
  sessionEntryToContextMessages,
} from "@earendil-works/pi-coding-agent";
import { Container, Text } from "@earendil-works/pi-tui";

const DEFAULT_WIDTH = 100;
const DEFAULT_OUTPUT_PAD = 1;
const POLL_MS = 1000;

// A headless stand-in for the live TUI: the read-only fallback renderers used
// when no live tool definition is supplied never touch it, and the call sites
// that would (updateArgs/setArgsComplete) only ask to re-paint, which is a
// no-op while printing a settled saved session to stdout.
const HEADLESS_UI = { requestRender() {} };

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
    lines: renderItems(contextMessages(entries), { width, outputPad, markdownTheme }),
  };
}

/** Build native components for projected items and return the rendered lines. */
export function renderItems(items, options) {
  const { width, outputPad, markdownTheme } = options;
  const chat = new Container();
  const pendingTools = new Map();
  for (const { message, meta } of items) {
    appendItem(chat, pendingTools, message, meta, { width, outputPad, markdownTheme });
  }
  return chat.render(width);
}

// One entry projected onto the right native component, mirroring the
// interactive mode's saved-entry rendering. Tool results attach to the tool
// component created for their matching assistant tool-call.
function appendItem(chat, pendingTools, message, meta, options) {
  const { outputPad, markdownTheme } = options;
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
        const component = new ToolExecutionComponent(
          content.name,
          content.id,
          content.arguments,
          { outputPad },
          undefined,
          HEADLESS_UI,
          ".",
        );
        chat.addChild(component);
        pendingTools.set(content.id, component);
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

function isReadable(path) {
  try {
    return statSync(path).isFile();
  } catch {
    return false;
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
  failed: "Failed",
  cancelled: "Cancelled",
  skipped: "Skipped",
};

// Foreground follow loop. In waiting mode a not-yet-created file is expected:
// announce once and keep following until it appears, then render and follow
// appended entries. Without waiting mode a missing source fails fast. Read-only;
// stays foreground after the subagent finishes until the surface is closed.
const CLEAR = "\x1b[2J\x1b[H";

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
  let footerDrawn;
  let state;
  process.stdout.write(CLEAR); // wipe the shell command line that opened the surface
  initTheme(SettingsManager.create(process.cwd()).getTheme());
  const tick = () => {
    state = readStatus(statusFile) ?? state;
    const width = options.width ?? process.stdout.columns ?? DEFAULT_WIDTH;
    const readable = isReadable(path);
    if (!readable && !wait) fail(`session source is not readable: ${path}`);
    try {
      // Render first so the header uses the session's configured Pi theme too.
      const lines = readable ? renderSession(path, options).lines : [];
      if (header === undefined) {
        const role = state?.role ? ` · ${state.role}` : "";
        const id = abbreviateSessionId(state?.session_id ?? basename(path, ".jsonl"));
        header = `Orchestra Live View${role}\nSession: ${id}`;
      }
      const footer = TERMINAL_LABELS[state?.status];
      let update = screenUpdate(prev, prevWidth, lines, width, painted);
      // The waiting notice is on screen but is not part of `lines`, so switching
      // to real content repaints to drop it; likewise, growing the transcript
      // once a footer is already drawn repaints so the footer stays last.
      const ready = readable && announcedWaiting;
      if ((update.action === "append" && footerDrawn) || ready) update = { action: "repaint" };
      if (update.action === "repaint") {
        if (!readable && wait) {
          process.stdout.write(CLEAR);
          printFrame(header, width);
          if (!announcedWaiting) {
            process.stdout.write(WAITING_MESSAGE + "\n");
            announcedWaiting = true;
          }
        } else {
          paintScreen(header, lines, width, footer);
          if (ready) announcedWaiting = false;
        }
        footerDrawn = footer;
      } else if (update.action === "append") {
        process.stdout.write(update.tail.join("\n") + "\n");
        if (footer && footer !== footerDrawn) {
          printFrame(footer, width);
          footerDrawn = footer;
        }
      } else if (footer && footer !== footerDrawn) {
        // Status-only change: publish the footer once, without repeating the
        // transcript (nothing on screen changed otherwise).
        printFrame(footer, width);
        footerDrawn = footer;
      }
      prev = lines;
      prevWidth = width;
      painted = true;
    } catch {
      // A partial append may be readable on the next follower tick.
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
