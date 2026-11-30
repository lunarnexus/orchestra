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
 * session's current context (stable, append-only, so a follower prints only
 * the tail that grew since the last render).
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

// Decide what to print given the lines already on screen (prev) and the newest
// full render (lines). The saved session is append-only, so the common case is
// that the on-screen lines are an exact prefix and only the tail grew — print
// just that tail. A saved tool result, however, re-attaches to an earlier tool
// component, so a later render can change lines before the tail (an earlier
// line no longer matches). Append-only stdout cannot reposition already-printed
// lines, so in that case re-emit the whole current render: no update is lost or
// left stale, at the cost of one re-render in the rare middle-change case.
export function tailToPrint(prev, lines) {
  let common = 0;
  const n = Math.min(prev.length, lines.length);
  while (common < n && prev[common] === lines[common]) common++;
  if (common === prev.length) {
    return lines.slice(common); // append-only fast path: only the new tail
  }
  return lines; // an earlier line changed: re-emit the full render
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
function runFollower(path, options, { wait = false, statusFile } = {}) {
  let prev = [];
  let announcedWaiting = false;
  let framed = false;
  let outcome;
  let state;
  process.stdout.write("\x1b[2J\x1b[H");
  initTheme(SettingsManager.create(process.cwd()).getTheme());
  const tick = () => {
    state = readStatus(statusFile) ?? state;
    const width = options.width ?? process.stdout.columns ?? DEFAULT_WIDTH;
    const readable = isReadable(path);
    if (!readable && !wait) fail(`session source is not readable: ${path}`);
    try {
      // Render first so the header uses the session's configured Pi theme too.
      const lines = readable ? renderSession(path, options).lines : [];
      if (!framed) {
        const role = state?.role ? ` · ${state.role}` : "";
        const id = (state?.session_id ?? basename(path, ".jsonl")).replace(/^orchestra-worker-/, "").slice(0, 24);
        printFrame(`Orchestra Live View${role}\nSession: ${id}`, width);
        framed = true;
      }
      if (!readable && !announcedWaiting) {
        process.stdout.write(WAITING_MESSAGE + "\n");
        announcedWaiting = true;
      }
      const out = tailToPrint(prev, lines);
      if (out.length) process.stdout.write(out.join("\n") + "\n");
      prev = lines;
      const label = TERMINAL_LABELS[state?.status];
      if (label && outcome !== state.status) {
        printFrame(label, width);
        outcome = state.status;
      }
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
