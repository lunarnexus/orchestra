// Focused tests for the Pi LiveView viewer renderer.
//
// These import the REAL viewer module and the installed Pi package, so they
// cover actual native component rendering (AssistantMessageComponent,
// UserMessageComponent, ToolExecutionComponent) and native session parsing —
// not mocks. They exercise only read-only paths and never run an agent or open
// a session. Kept out of the shared Pi extension suites by living in its own
// file. Run with: node --test tests/pi-liveview-renderer.test.mjs

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { appendFileSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { initTheme, getMarkdownTheme } from "@earendil-works/pi-coding-agent";
import { visibleWidth } from "@earendil-works/pi-tui";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  abbreviateSessionId,
  contextMessages,
  parseSessionFile,
  renderItems,
  renderSession,
  screenUpdate,
  sourceRenderFingerprint,
  toolRenderers,
  UnsupportedToolRendererError,
} from "../plugins/pi/liveview/viewer.mjs";

const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\]133;[A-C]\x07|\x1b\]8;;[^\x07\x1b]*(\x07|\x1b\\)/g;
// Truecolour and 256-colour set sequences: foreground vs background.
// A native tool body line carries a foreground run (the toolOutput colour); the
// generic fallback body line carries only the panel background, no foreground.
const FG = /\x1b\[38;(?:2;\d+;\d+;\d+|5;\d+)m/;
const BG = /\x1b\[48;(?:2;\d+;\d+;\d+|5;\d+)m/;
// The viewer's one clear: erase scrollback (CSI 3J), erase the viewport
// (CSI 2J), home the cursor (CSI H). Kept in sync with the CLEAR constant in
// viewer.mjs; the ordering is load-bearing — scrollback must be erased before
// the viewport so a repaint replaces the previous frame instead of stacking a
// stale copy above it in history.
const CLEAR_FRAME = "\x1b[3J\x1b[2J\x1b[H";
const plain = (lines) => lines.join("\n").replace(ANSI, "");
const plainStr = (text) => text.replace(ANSI, "");
// Bytes written since the LAST paint clear (CSI 3J + 2J + home). This is the
// paint frame the viewer emitted to redraw the screen: it holds the most
// recent header+transcript+footer repaint contents, not what a height-bounded
// terminal viewport actually shows. For tall transcripts the terminal scrolls
// and earlier post-clear bytes go into history. Tests using this helper inspect
// the paint frame to assert the viewer's redraw contents (one copy of each
// marker after the last clear) without depending on a VT viewport model. The
// separate vtScrollbackTrace helper below is what proves scrollback replacement.
const lastPaintFrame = (raw) => {
  const i = raw.lastIndexOf(CLEAR_FRAME);
  return plainStr(i >= 0 ? raw.slice(i + CLEAR_FRAME.length) : raw);
};
const count = (haystack, needle) => haystack.split(needle).length - 1;

// Every viewport clear (CSI 2J) the viewer emits must be immediately preceded by
// a scrollback erase (CSI 3J), i.e. it always goes through the single CLEAR
// constant. Returns the number of bare viewport clears (a 2J not preceded by the
// full CLEAR_FRAME) — 0 means no repaint path clears the viewport while leaving
// scrollback intact.
const bareViewportClears = (raw) => {
  let bare = 0;
  let i = 0;
  while ((i = raw.indexOf("\x1b[2J", i)) !== -1) {
    if (!raw.slice(Math.max(0, i - 4), i + 8).includes(CLEAR_FRAME)) bare++;
    i += 4;
  }
  return bare;
};

// Minimal VT emulator — only enough to prove a repaint REPLACES the previous
// frame's scrollback rather than stacking stale copies in history. It models a
// fixed-height viewport and the lines scrolled above it, plus the three escapes
// the viewer emits: CSI 3J erases scrollback, CSI 2J erases the viewport, CSI H
// homes the cursor. OSC sequences (e.g. native OSC 8 hyperlinks) and any other escape are
// ignored. Bounded to exactly those semantics on purpose — this is not a general
// terminal emulator, just enough to observe scrollback replacement for the clear
// the viewer uses.
function vtScrollbackTrace(raw, { height = 12 } = {}) {
  let screen = Array.from({ length: height }, () => "");
  let scrollback = [];
  let row = 0;
  const newline = () => {
    row++;
    if (row >= height) {
      scrollback.push(screen.shift());
      screen.push("");
      row = height - 1;
    }
  };
  let i = 0;
  while (i < raw.length) {
    if (raw[i] === "\x1b") {
      if (raw.startsWith("\x1b[3J", i)) { scrollback = []; i += 4; continue; }
      if (raw.startsWith("\x1b[2J", i)) { screen = Array.from({ length: height }, () => ""); i += 4; continue; }
      if (raw.startsWith("\x1b[H", i)) { row = 0; i += 3; continue; }
      if (raw[i + 1] === "]") {
        // OSC (native OSC 8 hyperlinks) terminated by BEL or ST.
        const bel = raw.indexOf("\x07", i);
        const st = raw.indexOf("\x1b\\", i);
        const end = bel < 0 ? st : st < 0 ? bel : Math.min(bel, st);
        i = end < 0 ? raw.length : (end === st ? end + 2 : end + 1);
        continue;
      }
      let j = i + 2; while (j < raw.length && !/[@-~]/.test(raw[j])) j++; i = j + 1; continue;
    }
    if (raw[i] === "\r") { i++; continue; }
    if (raw[i] === "\n") { newline(); i++; continue; }
    screen[row] += raw[i];
    i++;
  }
  return { viewport: screen.join("\n"), scrollback };
}

const VIEWER = fileURLToPath(new URL("../plugins/pi/liveview/viewer.mjs", import.meta.url));

// --- minimal saved-session line builders (native format v3 entries) ---------
const hdr = (id) => JSON.stringify({ type: "session", version: 3, id, timestamp: "t", cwd: "/tmp" });
const user = (id, text) => JSON.stringify({ type: "message", id, parentId: null, timestamp: "t", message: { role: "user", content: [{ type: "text", text }] } });
const asst = (id, parentId, text, toolCalls = []) => JSON.stringify({ type: "message", id, parentId, timestamp: "t", message: { role: "assistant", provider: "p", model: "m", stopReason: "stop", content: [{ type: "text", text }, ...toolCalls] } });
const toolres = (id, parentId, toolCallId, toolName, text) => JSON.stringify({ type: "message", id, parentId, timestamp: "t", message: { role: "toolResult", toolCallId, toolName, isError: false, content: [{ type: "text", text }] } });

// --- foreground-spawn helpers (exercise the real follower loop) -------------
function spawnViewer(args) {
  const child = spawn(process.execPath, [VIEWER, ...args]);
  let out = "";
  let err = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (c) => { out += c; });
  child.stderr.on("data", (c) => { err += c; });
  return { child, getOut: () => out, getErr: () => err };
}

async function waitFor(pred, ms = 8000) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    if (pred()) return true;
    await new Promise((r) => setTimeout(r, 50));
  }
  return false;
}

const alive = (child) => {
  try { process.kill(child.pid, 0); return true; } catch { return false; }
};

function terminate(child) {
  return new Promise((resolve) => {
    if (child.exitCode !== null) return resolve(child.exitCode);
    child.once("exit", (code) => resolve(code));
    child.kill("SIGTERM");
    setTimeout(() => resolve(child.exitCode ?? "timeout"), 4000);
  });
}

function waitForExit(child, ms = 4000) {
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error("child did not exit in time")), ms);
    child.once("exit", (code) => { clearTimeout(t); resolve(code); });
  });
}

function dir() {
  return mkdtempSync(join(tmpdir(), "pi-liveview-"));
}

function sessionPath(withContent = true) {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-run-1.jsonl");
  if (withContent) {
    writeFileSync(
      path,
      [
        JSON.stringify({ type: "session", version: 3, id: "orchestra-worker-run-1", timestamp: "t", cwd: "/tmp" }),
        JSON.stringify({ type: "message", id: "u1", parentId: null, timestamp: "t", message: { role: "user", content: [{ type: "text", text: "USER_MARKER read the config file" }] } }),
        JSON.stringify({ type: "message", id: "a1", parentId: "u1", timestamp: "t", message: { role: "assistant", provider: "p", model: "m", stopReason: "stop", content: [{ type: "text", text: "ASSISTANT_MARKER I will run it." }, { type: "toolCall", id: "tc1", name: "bash", arguments: { command: "cat /x" } }] } }),
        JSON.stringify({ type: "message", id: "r1", parentId: "a1", timestamp: "t", message: { role: "toolResult", toolCallId: "tc1", toolName: "bash", isError: false, content: [{ type: "text", text: "TOOLRESULT_MARKER config body line" }] } }),
      ].join("\n") + "\n",
    );
  }
  return { root, path };
}

test("module exposes the public viewer API", () => {
  for (const fn of [parseSessionFile, contextMessages, renderItems, renderSession, screenUpdate, abbreviateSessionId]) {
    assert.equal(typeof fn, "function");
  }
});

test("renders saved user, assistant, tool-call and tool-result with native components", () => {
  const { root, path } = sessionPath();
  const { lines, cwd } = renderSession(path);
  const text = plain(lines);
  assert.equal(cwd, "/tmp", "cwd read from the session header");
  assert.ok(text.includes("USER_MARKER"), "user message rendered");
  assert.ok(text.includes("ASSISTANT_MARKER"), "assistant message rendered");
  // The native bash renderer draws its own call provenance ($ <command>) and the
  // attached result inside the tool panel — proving a real tool definition (not
  // the viewer passing `undefined`) drives the component.
  assert.ok(/\$\s*cat \/x/.test(text), "native tool call provenance rendered from the definition");
  assert.ok(text.includes("TOOLRESULT_MARKER"), "tool result attached and rendered inside the native tool block");
  rmSync(root, { recursive: true, force: true });
});

test("uses Pi's configured theme for native message and tool styling", (t) => {
  const { root, path } = sessionPath();
  const previousAgentDir = process.env.PI_CODING_AGENT_DIR;
  process.env.PI_CODING_AGENT_DIR = root;
  // Keep both global and project settings inside the disposable fixture.
  writeFileSync(path, readFileSync(path, "utf8").replace('"cwd":"/tmp"', `"cwd":${JSON.stringify(root)}`));
  t.after(() => {
    if (previousAgentDir === undefined) delete process.env.PI_CODING_AGENT_DIR;
    else process.env.PI_CODING_AGENT_DIR = previousAgentDir;
    rmSync(root, { recursive: true, force: true });
  });
  const outputs = [];
  for (const theme of ["dark", "light"]) {
    writeFileSync(join(root, "settings.json"), JSON.stringify({ theme }));
    initTheme(theme);
    const expected = renderItems(contextMessages(parseSessionFile(path)), {
      width: 80, outputPad: 1, markdownTheme: getMarkdownTheme(), cwd: root,
    });
    const actual = renderSession(path, { width: 80 }).lines;
    assert.deepEqual(actual, expected, `matches native ${theme} theme, including ANSI styling`);
    outputs.push(actual);
  }
  assert.notDeepEqual(outputs[0], outputs[1], "changing the configured theme changes rendered styling");
});

test("uses the current terminal width and respects an explicit width override", (t) => {
  const { root, path } = sessionPath();
  const descriptor = Object.getOwnPropertyDescriptor(process.stdout, "columns");
  t.after(() => {
    if (descriptor) Object.defineProperty(process.stdout, "columns", descriptor);
    else delete process.stdout.columns;
    rmSync(root, { recursive: true, force: true });
  });
  for (const width of [42, 78]) {
    Object.defineProperty(process.stdout, "columns", { configurable: true, value: width });
    const actual = renderSession(path).lines;
    assert.deepEqual(actual, renderSession(path, { width }).lines);
    assert.ok(actual.every((line) => visibleWidth(line) <= width), "native rendering fits the pane");
    assert.ok(actual.some((line) => visibleWidth(line) === width), "message panels fill the pane");
    const override = renderSession(path, { width: 60 }).lines;
    assert.ok(override.every((line) => visibleWidth(line) <= 60));
    assert.ok(override.some((line) => visibleWidth(line) === 60), "explicit width overrides terminal width");
  }
});

test("follows appended saved messages", () => {
  const { root, path } = sessionPath();
  const before = renderSession(path);
  appendFileSync(
    path,
    JSON.stringify({ type: "message", id: "a2", parentId: "r1", timestamp: "t", message: { role: "assistant", provider: "p", model: "m", stopReason: "stop", content: [{ type: "text", text: "APPENDED_MARKER follow-on turn" }] } }) + "\n",
  );
  const after = renderSession(path);
  assert.ok(plain(after.lines).includes("APPENDED_MARKER"), "appended message rendered on re-read");
  assert.ok(after.lines.length > before.lines.length, "rendered output grew by the append");
  rmSync(root, { recursive: true, force: true });
});

test("is read-only: rendering never modifies the source", () => {
  const { root, path } = sessionPath();
  const bytes = readFileSync(path);
  const mtimeMs = statSync(path).mtimeMs;
  renderSession(path);
  renderSession(path);
  assert.deepEqual(readFileSync(path), bytes, "source bytes unchanged");
  assert.equal(statSync(path).mtimeMs, mtimeMs, "source mtime unchanged");
  rmSync(root, { recursive: true, force: true });
});

test("missing source fails promptly (read API, no wait)", () => {
  // The arbitrary on-demand render API throws on a missing source; this is the
  // parse/render contract, deliberately separate from the foreground waiting mode.
  assert.throws(() => renderSession("/tmp/definitely-absent-pi-liveview.jsonl"), /ENOENT|no such file/);
});

test("malformed source parses to nothing without throwing", () => {
  const root = dir();
  const path = join(root, "bad_orchestra-worker-x.jsonl");
  writeFileSync(path, "not json\n{broken\n");
  const { lines } = renderSession(path);
  assert.equal(lines.length, 0, "malformed lines are skipped by the native parser");
  rmSync(root, { recursive: true, force: true });
});

test("native parsing projects entries to context messages", () => {
  const { root, path } = sessionPath();
  const items = contextMessages(parseSessionFile(path));
  const roles = items.map((i) => i.message.role);
  for (const role of ["user", "assistant", "toolResult"]) {
    assert.ok(roles.includes(role), `context messages include ${role}`);
  }
  rmSync(root, { recursive: true, force: true });
});

// --- screen-update decisions: append-only fast path vs coherent repaint -------

test("screenUpdate appends only the new tail when the render only grew (append-only)", () => {
  assert.deepEqual(screenUpdate(["U", "A"], 80, ["U", "A", "X", "Y"], 80, true), { action: "append", tail: ["X", "Y"] });
});

test("screenUpdate does nothing when the render is unchanged", () => {
  assert.deepEqual(screenUpdate(["U", "A"], 80, ["U", "A"], 80, true), { action: "none" });
});

test("screenUpdate repaints (not appends) when an earlier line changed", () => {
  // A late tool result re-renders an earlier tool row: the line at index 2 no
  // longer matches what is on screen. Append-only stdout cannot reposition it,
  // so the screen is repainted (clear + redraw) instead of appending a second
  // copy of the transcript — no update is lost or left stale.
  assert.deepEqual(screenUpdate(["U", "A", "TC1"], 80, ["U", "A", "TC1 -> result", "NEXT"], 80, true), { action: "repaint" });
});

test("screenUpdate repaints on resize and paints on the first render", () => {
  assert.deepEqual(screenUpdate(["U", "A"], 80, ["U", "A"], 60, true), { action: "repaint" }, "a width change repaints every line");
  assert.deepEqual(screenUpdate([], undefined, ["U"], 80, false), { action: "repaint" }, "first paint establishes the screen");
});

test("abbreviateSessionId keeps the job suffix so a run's builder and verifier differ", () => {
  const run = "7645f7f6797f432ea337d3e6a126bf68"; // 32 hex — a naive leading slice drops the suffix
  const builder = abbreviateSessionId(`orchestra-worker-${run}-1`);
  const verifier = abbreviateSessionId(`orchestra-worker-${run}-2`);
  assert.ok(builder.endsWith("-1"), "builder job suffix preserved");
  assert.ok(verifier.endsWith("-2"), "verifier job suffix preserved");
  assert.notEqual(builder, verifier, "same run's builder and verifier are distinguishable");
  assert.ok(builder.length <= 24, "abbreviated id fits the header budget");
  assert.ok(abbreviateSessionId("native-session-7").endsWith("-7"), "non-worker ids keep their suffix");
  assert.equal(abbreviateSessionId("short-id"), "short-id", "short ids are unchanged");
});

for (const [status, label] of [["succeeded", "Completed successfully"], ["reported_failure", "Reported failure"], ["failed", "Failed"], ["cancelled", "Cancelled"]]) {
test(`foreground frames the session and renders ${status} without modifying the log`, async () => {
  const { root, path } = sessionPath();
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "native-session-1", role: "intern", status: "following" }));
  const bytes = readFileSync(path);
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("TOOLRESULT_MARKER")));
    const initial = plainStr(getOut());
    assert.ok(getOut().startsWith(CLEAR_FRAME), "startup wipe erases scrollback then the viewport (CSI 3J 2J H)");
    assert.ok(getOut().indexOf("\x1b[3J") < getOut().indexOf("\x1b[2J"), "scrollback clear precedes the viewport clear");
    assert.equal(bareViewportClears(getOut()), 0, "no repaint clears the viewport while leaving scrollback");
    assert.match(initial, /Orchestra Live View.*intern/);
    assert.match(initial, /native-session-1/);
    assert.ok(!initial.includes(label), "no completion inferred from the final saved message");
    writeFileSync(statusFile, JSON.stringify({ session_id: "native-session-1", role: "intern", status }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes(label)));
    assert.equal(alive(child), true, "completion retains the viewer");
    assert.deepEqual(readFileSync(path), bytes, "no lifecycle data is written into the source session");
    assert.equal(count(lastPaintFrame(getOut()), "TOOLRESULT_MARKER"), 1, "footer does not duplicate the transcript in the last paint frame");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

}

// --- connected regression: a late tool result repaints ONE coherent paint -----
//
// Drives the real viewer subprocess through the production sequence: first
// tool-call observed, then the matching tool result is appended (an earlier
// line changes), then a later message, then a terminal status. The last paint
// frame (post-clear contents) must hold exactly one copy of each message plus
// the footer, with the role and job-suffixed id preserved. Tall transcripts
// can scroll the real viewport; these assertions hold for the fixture's short
// content, where the paint frame fits any pane.
test("late tool result repaints a single paint frame (no duplicate) with footer retained", async () => {
  const run = "7645f7f6797f432ea337d3e6a126bf68";
  const session = `orchestra-worker-${run}-1`;
  const root = dir();
  const path = join(root, `2026-01-01T00-00-00-000Z_${session}.jsonl`);
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: session, role: "builder", status: "following" }));
  // First render: user + assistant tool-call, but NO tool result yet.
  writeFileSync(
    path,
    [
      hdr(session),
      user("u1", "REG_USER hello"),
      asst("a1", "u1", "REG_ASSIST working", [{ type: "toolCall", id: "tc1", name: "bash", arguments: { command: "ls" } }]),
    ].join("\n") + "\n",
  );
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    // 1. first tool-call observed on screen.
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_ASSIST")), "first assistant tool-call rendered");
    // 2. append the matching tool result: an earlier line now changes.
    appendFileSync(path, toolres("r1", "a1", "tc1", "bash", "REG_RESULT body") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_RESULT")), "tool result rendered after append");
    // 3. a later message appends (append-only tail).
    appendFileSync(path, asst("a2", "r1", "REG_NEXT follow-on") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_NEXT")), "later message appended");
    // 4. terminal status -> footer.
    writeFileSync(statusFile, JSON.stringify({ session_id: session, role: "builder", status: "succeeded" }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "footer shown");

    // The last paint frame holds exactly one coherent copy of everything.
    const screen = lastPaintFrame(getOut());
    assert.equal(count(screen, "REG_USER"), 1, "user appears once in the last paint frame");
    assert.equal(count(screen, "REG_ASSIST"), 1, "assistant appears once (no duplicate from the repaint)");
    assert.equal(count(screen, "REG_RESULT"), 1, "tool result appears once");
    assert.equal(count(screen, "REG_NEXT"), 1, "later message appears once");
    assert.equal(count(screen, "Completed successfully"), 1, "footer shown once");
    assert.match(screen, /builder/, "role preserved in the last paint frame");
    assert.match(screen, /-1\b/, "job id suffix preserved in the abbreviated header");
    assert.equal(alive(child), true, "viewer retained foreground after completion");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

// --- scrollback replacement (the proven cmux duplication): a repaint must ERASE
// the terminal's scrollback (CSI 3J) before clearing the viewport, so a stale
// frame is not left stacked above the current one in history. lastPaintFrame only
// inspects bytes after the last clear, so it cannot see scrollback — these tests
// feed the real viewer subprocess through a height-bounded VT model that does.

test("a late tool result repaint erases scrollback instead of stacking a stale copy (VT model)", async () => {
  const run = "7f85d556a1c94f8f9f2a3b4c5d6e7f80";
  const session = `orchestra-worker-${run}-1`;
  const root = dir();
  const path = join(root, `2026-01-01T00-00-00-000Z_${session}.jsonl`);
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: session, role: "builder", status: "following" }));
  // A tall frame (header + user + assistant tool-call + many filler messages) so
  // the top user marker scrolls into history at a small viewport height.
  const fillers = Array.from({ length: 12 }, (_, i) =>
    asst(`f${i}`, i === 0 ? "a1" : `f${i - 1}`, `FILLER_${i} padding line that forces the top to scroll off`),
  );
  writeFileSync(
    path,
    [hdr(session), user("u1", "VT_TOP first line"), asst("a1", "u1", "VT_ASSIST call", [{ type: "toolCall", id: "tc1", name: "bash", arguments: { command: "ls" } }]), ...fillers].join("\n") + "\n",
  );
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => getOut().includes("VT_TOP")), "tall frame painted");
    // Append the tool result: an EARLIER line (the tool row) changes, forcing a
    // coherent repaint, not an append.
    appendFileSync(path, toolres("r1", "a1", "tc1", "bash", "VT_RESULT body") + "\n");
    assert.ok(await waitFor(() => getOut().includes("VT_RESULT")), "tool result repaints an earlier line");
    const raw = getOut();

    const repaints = count(raw, CLEAR_FRAME);
    assert.ok(repaints >= 2, `at least two repaint clears for the first paint + tool-result repaint (got ${repaints})`);
    assert.equal(bareViewportClears(raw), 0, "every repaint clears scrollback before the viewport");

    // Model a small viewport: the top user line must scroll into scrollback once,
    // not once per repaint. Without the scrollback erase the first frame's copy
    // would persist AND the repaint would scroll another copy above it.
    const { viewport, scrollback } = vtScrollbackTrace(raw, { height: 8 });
    const scrolledTop = count(scrollback.join("\n"), "VT_TOP");
    assert.equal(scrolledTop, 1, `scrollback holds exactly one copy of the scrolled top across ${repaints} repaints`);
    assert.equal(count(viewport, "VT_TOP"), 0, "the top line is scrolled off the bounded viewport (so scrollback is the only place it can live)");

    // The final painted frame still holds one coherent copy of everything.
    const frame = lastPaintFrame(raw);
    assert.equal(count(frame, "VT_TOP"), 1, "user top appears once in the final frame");
    assert.equal(count(frame, "VT_RESULT"), 1, "tool result appears once in the final frame");
    assert.equal(alive(child), true, "viewer retained foreground");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("waiting → ready repaint erases scrollback and drops the stale Waiting notice (VT model)", async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-w2r-1.jsonl");
  const { child, getOut } = spawnViewer([path, "--wait"]);
  try {
    assert.ok(await waitFor(() => getOut().includes("Waiting for session output")), "waiting announced");
    // Create a tall source: the waiting → ready transition must repaint (drop the
    // Waiting line) rather than append, and must clear scrollback first.
    const fillers = Array.from({ length: 12 }, (_, i) => asst(`f${i}`, i === 0 ? "u1" : `f${i - 1}`, `W2R_FILLER_${i} line to force scroll`));
    writeFileSync(path, [hdr("orchestra-worker-w2r-1"), user("u1", "W2R_TOP top line"), ...fillers].join("\n") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("W2R_TOP")), "renders after creation");
    const raw = getOut();
    assert.equal(bareViewportClears(raw), 0, "the ready repaint erases scrollback before the viewport");
    assert.ok(!lastPaintFrame(raw).includes("Waiting for session output"), "stale Waiting dropped from the final frame");
    // The Waiting notice painted before creation must not linger in scrollback.
    const { scrollback, viewport } = vtScrollbackTrace(raw, { height: 8 });
    assert.equal(count(scrollback.join("\n") + "\n" + viewport, "Waiting for session output"), 0, "no stale Waiting retained in scrollback");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("a repaint after a terminal footer redraws the footer (latch does not hide it)", async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-ret-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  // Job already terminal at open: the footer is drawn with the first paint.
  writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-ret-1", role: "intern", status: "succeeded" }));
  writeFileSync(
    path,
    [
      hdr("orchestra-worker-ret-1"),
      user("u1", "RET_USER hello"),
      asst("a1", "u1", "RET_ASSIST working", [{ type: "toolCall", id: "tc1", name: "bash", arguments: { command: "ls" } }]),
    ].join("\n") + "\n",
  );
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "footer drawn on first paint");
    // A tool result arrives after the footer: this changes an earlier line and
    // forces a repaint, which must redraw the footer too (not leave it hidden).
    appendFileSync(path, toolres("r1", "a1", "tc1", "bash", "RET_RESULT body") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("RET_RESULT")), "tool result rendered after footer");
    const screen = lastPaintFrame(getOut());
    assert.equal(count(screen, "RET_ASSIST"), 1, "transcript still one copy after the repaint");
    assert.ok(screen.includes("RET_RESULT"), "tool result visible in the last paint frame");
    assert.ok(screen.includes("Completed successfully"), "footer redrawn by the repaint, not hidden by the latch");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

// --- foreground waiting mode (confirmed source whose file may not exist yet) ---

test("default mode fails fast on a missing source (no wait)", async () => {
  const root = dir();
  const path = join(root, "absent_orchestra-worker-x.jsonl");
  const { child, getErr } = spawnViewer([path]);
  const code = await waitForExit(child);
  assert.equal(code, 1, "exits non-zero when the on-demand source is missing");
  assert.match(getErr(), /not readable/, "reports the unreadable source on stderr");
  rmSync(root, { recursive: true, force: true });
});

test("--wait with no source and no sidecar seeds a factual header (never prints undefined), then shows the real session header", async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-hdr-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  // No source file and no status sidecar exist yet.
  const { child, getOut } = spawnViewer([path, "--wait", `--status-file=${statusFile}`]);
  try {
    assert.ok(
      await waitFor(() => plainStr(getOut()).includes("Waiting for session output")),
      "announces waiting while the confirmed source is absent",
    );
    const frame = lastPaintFrame(getOut());
    assert.match(frame, /Orchestra Live View/, "a header frame is painted even with no source and no status");
    assert.ok(!plainStr(getOut()).includes("undefined"), "never renders an undefined header");
    assert.match(frame, /Session:.*-1\b/, "header derives a job-suffixed id from the source basename");

    // Later the real session and a status sidecar appear: the header must
    // update to the actual session id + role on the next paint.
    writeFileSync(
      path,
      [hdr("native-hdr-session"), user("u1", "HDR_USER hi"), asst("a1", "u1", "HDR_ASSIST work")].join("\n") + "\n",
    );
    writeFileSync(statusFile, JSON.stringify({ session_id: "native-hdr-session", role: "builder", status: "following" }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes("HDR_USER")), "renders once the source exists");
    assert.ok(
      await waitFor(() => {
        const f = lastPaintFrame(getOut());
        return f.includes("builder") && f.includes("native-hdr-session");
      }),
      "the real session id + role header becomes visible once available",
    );
    assert.ok(!plainStr(getOut()).includes("undefined"), "still never renders an undefined header");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("--wait: waits for the confirmed source, then renders append + tool result, retained, exits on SIGTERM", async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-wait-1.jsonl");
  const { child, getOut } = spawnViewer([path, "--wait"]);
  try {
    assert.ok(
      await waitFor(() => getOut().includes("Waiting for session output")),
      "announces waiting while the confirmed source is absent",
    );
    const bytes = [
      hdr("orchestra-worker-wait-1"),
      user("u1", "WAIT_USER start"),
      asst("a1", "u1", "WAIT_ASSISTANT working", [{ type: "toolCall", id: "tc1", name: "bash", arguments: { command: "ls" } }]),
      toolres("r1", "a1", "tc1", "bash", "WAIT_TOOLRESULT result body"),
    ].join("\n") + "\n";
    writeFileSync(path, bytes);
    assert.ok(
      await waitFor(() => plainStr(getOut()).includes("WAIT_TOOLRESULT")),
      "renders the created session including its tool result",
    );
    assert.ok(plainStr(getOut()).includes("WAIT_ASSISTANT"), "assistant rendered after creation");
    assert.ok(!plainStr(getOut()).includes("Waiting for session output\nWaiting"), "waiting announced once");

    // Append a follow-on turn: the existing follow loop keeps appending.
    appendFileSync(path, asst("a2", "r1", "WAIT_APPENDED follow-on") + "\n");
    assert.ok(
      await waitFor(() => plainStr(getOut()).includes("WAIT_APPENDED")),
      "keeps following appended messages after creation",
    );

    // Read-only: rendering never altered the source we wrote.
    assert.deepEqual(readFileSync(path), Buffer.from(bytes + asst("a2", "r1", "WAIT_APPENDED follow-on") + "\n"), "source unchanged by the viewer");

    // Retained foreground: still alive after all output rendered.
    assert.equal(alive(child), true, "viewer stays foreground (retained output) after the subagent finishes");
  } finally {
        const code = await terminate(child);
    assert.equal(code, 0, "exits 0 on SIGTERM (surface closed)");
    rmSync(root, { recursive: true, force: true });
  }
});

// --- render cache: skip expensive native parse+render when nothing changed ----
//
// The follower used to call renderSession(path) on every 1s tick, even when
// neither the source bytes nor the terminal width changed, and even after the
// job reached a terminal status. On a real production log (~2.4 MB / 119
// entries) one render is ~290ms of CPU; a retained terminal session therefore
// burned ~29% of a core per tab indefinitely. The viewer now caches rendered
// lines keyed by sourceRenderFingerprint(stat, width); a tick re-renders only
// on a real change (creation, append, rewrite, resize) or on the first paint.

test("sourceRenderFingerprint is stable for unchanged bytes/width and changes when any input changes", () => {
  const a = sourceRenderFingerprint({ size: 1000, mtimeMs: 1700000000000 }, 80);
  const same = sourceRenderFingerprint({ size: 1000, mtimeMs: 1700000000000 }, 80);
  const sizeChanged = sourceRenderFingerprint({ size: 1001, mtimeMs: 1700000000000 }, 80);
  const mtimeChanged = sourceRenderFingerprint({ size: 1000, mtimeMs: 1700000000001 }, 80);
  const widthChanged = sourceRenderFingerprint({ size: 1000, mtimeMs: 1700000000000 }, 60);
  assert.equal(a, same, "same inputs produce the same fingerprint");
  assert.notEqual(a, sizeChanged, "size change invalidates the cache");
  assert.notEqual(a, mtimeChanged, "mtime change invalidates the cache");
  assert.notEqual(a, widthChanged, "width change invalidates the cache");
});

test("follower re-paints nothing while the source and width are unchanged (cache hit observable via stdout)", async () => {
  const { root, path } = sessionPath();
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "cache-probe", role: "intern", status: "following" }));
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("TOOLRESULT_MARKER")), "initial paint emitted");
    // Snapshot the bytes after the initial render settles (one tick + slack).
    await new Promise((r) => setTimeout(r, 200));
    const baseline = getOut().length;
    // Several poll intervals with NO file or status change: the cache must
    // suppress every re-render and every repaint, so no further bytes flow.
    await new Promise((r) => setTimeout(r, 2500));
    assert.equal(getOut().length, baseline, "no stdout produced while source fingerprint and width are unchanged");
    // A real append must invalidate the cache and emit the new tail.
    appendFileSync(path, asst("a9", "r1", "CACHE_APPEND follow-on") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("CACHE_APPEND")), "append invalidates the cache and renders");
    assert.ok(getOut().length > baseline, "appended content reaches stdout");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("status-only transition still publishes the footer when the source fingerprint is unchanged", async () => {
  const { root, path } = sessionPath();
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "cache-status", role: "intern", status: "following" }));
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("TOOLRESULT_MARKER")), "source rendered");
    // No file change at all; only the status sidecar transitions to terminal.
    writeFileSync(statusFile, JSON.stringify({ session_id: "cache-status", role: "intern", status: "succeeded" }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "footer published on status-only change with cached transcript");
    assert.equal(count(lastPaintFrame(getOut()), "TOOLRESULT_MARKER"), 1, "transcript not duplicated on status-only footer publish");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

// --- waiting mode: truthful terminal outcome when the source is never created ---
//
// The existing repaint branch painted header + "Waiting for session output"
// for an absent source and *then* set footerDrawn = footer, which latched the
// footer as drawn even though nothing drew it. A confirmed-but-never-written
// source whose core status reached Failed/Cancelled/Completed therefore sat on
// "Waiting" forever, masking the real outcome. The viewer now paints the
// truthful terminal footer instead of the waiting notice, both when already
// terminal at open and when transitioning terminal after waiting began.

for (const [status, label] of [["succeeded", "Completed successfully"], ["reported_failure", "Reported failure"], ["failed", "Failed"], ["cancelled", "Cancelled"]]) {
test(`--wait: source never created, sidecar already ${status} → truthful footer (no perpetual Waiting)`, async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-never-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-never-1", role: "builder", status }));
  const { child, getOut } = spawnViewer([path, "--wait", `--status-file=${statusFile}`]);
  try {
    assert.ok(
      await waitFor(() => plainStr(getOut()).includes(label)),
      `terminal ${status} label appears even though the source was never written`,
    );
    assert.ok(!plainStr(getOut()).includes("Waiting for session output"), "no perpetual Waiting line when already terminal");
    assert.match(lastPaintFrame(getOut()), /Orchestra Live View/, "header frame preserved");
    assert.equal(alive(child), true, "viewer retained foreground after truthful terminal outcome");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});
}

test("--wait: Waiting announced, then sidecar transitions terminal → Waiting dropped, footer painted", async () => {
  const root = dir();
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-w2t-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-w2t-1", role: "builder", status: "following" }));
  const { child, getOut } = spawnViewer([path, "--wait", `--status-file=${statusFile}`]);
  try {
    // 1. Waiting announced while absent and not yet terminal.
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Waiting for session output")), "Waiting announced while job is still running");
    // 2. Core reports a terminal outcome without ever creating the source.
    writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-w2t-1", role: "builder", status: "failed" }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Failed")), "footer published after waiting → failed transition");
    // The last paint frame holds the truthful outcome and no longer carries
    // the Waiting notice (waiting line is dropped by the repaint).
    const frame = lastPaintFrame(getOut());
    assert.ok(frame.includes("Failed"), "Failed visible in last paint frame");
    assert.ok(!frame.includes("Waiting for session output"), "Waiting line removed by the terminal repaint");
    assert.equal(alive(child), true, "viewer retained after terminal outcome");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("non-ENOENT stat failure surfaces loudly (no silent perpetual waiting)", async () => {
  const root = dir();
  // A regular file under a directory path that stat can reach but read will
  // not see as a regular file: replace the source path with a directory whose
  // name looks like a session file. statSync returns a directory (not ENOENT),
  // so the stat guard treats it as "not a regular file" and fails loudly.
  const path = join(root, "2026-01-01T00-00-00-000Z_orchestra-worker-notfile-1.jsonl");
  // Create a directory at that exact path → stat succeeds, isFile() is false.
  const { mkdirSync } = await import("node:fs");
  mkdirSync(path);
  const { child, getErr } = spawnViewer([path, "--wait"]);
  try {
    const code = await waitForExit(child, 4000);
    assert.equal(code, 1, "viewer exits non-zero on a permanent non-ENOENT source problem");
    assert.match(getErr(), /not a regular file|unreadable/, "stderr names the concrete source problem");
  } finally {
    if (alive(child)) await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

// --- native tool-renderer registry + render state (confirmed-bug coverage) -----
//
// These cover the confirmed omission: the viewer previously passed `undefined`
// for every tool's definition and a hard-coded "." cwd, so ToolExecutionComponent
// fell into its generic raw dump (full args JSON + every body line, no collapse,
// no toolOutput colour). The viewer now builds one shared render-only registry
// from Pi's PUBLIC create*ToolDefinition factories, threads the session header
// cwd through renderItems/appendItem, and passes the actual definition/cwd to
// every tool component. Built-ins render natively; an unregistered tool raises an
// actionable error instead of the generic dump; a per-tool render failure is
// isolated into its own inline error block while the rest of the transcript and
// the viewer keep running. A permanent registry-setup failure (a built-in
// renderer that cannot be constructed at all) still fails the viewer loudly.

test("toolRenderers builds the native registry from Pi's public tool-definition factories", () => {
  const registry = toolRenderers(process.cwd());
  for (const name of ["read", "bash", "edit", "write", "grep", "find", "ls", "powershell"]) {
    const def = registry.get(name);
    assert.ok(def, `registry carries a definition for built-in tool "${name}"`);
    assert.equal(typeof def.renderCall, "function", `${name} definition exposes a call renderer`);
    assert.equal(typeof def.renderResult, "function", `${name} definition exposes a result renderer`);
  }
});

test("renderSession surfaces an unsupported tool as a loud inline renderer error, not a throw or a generic dump", () => {
  const root = dir();
  const path = join(root, "x_orchestra-worker-x-1.jsonl");
  writeFileSync(
    path,
    [
      hdr("orchestra-worker-x-1"),
      user("u1", "call a custom tool"),
      asst("a1", "u1", "working", [{ type: "toolCall", id: "tc1", name: "orch_status", arguments: { action: "liveview", SECRET_ARGS: "NOPE_SHOULD_NOT_APPEAR" } }]),
      toolres("r1", "a1", "tc1", "orch_status", "ORCHSTATUS_RESULT_SHOULD_NOT_APPEAR"),
    ].join("\n") + "\n",
  );
  // The read API must NOT abort the whole render on one unregistered tool: it
  // renders a loud inline error block naming the tool, and neither the raw
  // arguments nor the associated tool result leak as ordinary chat.
  let lines;
  assert.doesNotThrow(() => {
    ({ lines } = renderSession(path));
  }, "one unsupported tool no longer aborts the whole render");
  const text = plain(lines);
  assert.match(text, /renderer error/i, "renders an explicit renderer-error block");
  assert.match(text, /orch_status/, "names the tool that has no renderer");
  assert.ok(!text.includes("NOPE_SHOULD_NOT_APPEAR"), "raw tool arguments are never dumped");
  assert.ok(!text.includes("ORCHSTATUS_RESULT_SHOULD_NOT_APPEAR"), "the unsupported tool's result is not leaked as chat");
  rmSync(root, { recursive: true, force: true });
});

test("UnsupportedToolRendererError is the typed signal raised by the unregistered-tool lookup", () => {
  // The typed error still backs the inline error block: the lookup path raises
  // it, and appendItem renders it as an explicit per-tool failure, not a guess.
  assert.ok(new UnsupportedToolRendererError("my_tool") instanceof Error);
  assert.match(new UnsupportedToolRendererError("my_tool").message, /my_tool/);
});

test("native default collapse keeps a long read tool block compact and shows provenance", () => {
  const root = dir();
  const path = join(root, "r_orchestra-worker-r-1.jsonl");
  const body = Array.from({ length: 20 }, (_, i) => `RBODY_LINE_${i + 1}`).join("\n");
  writeFileSync(
    path,
    [
      hdr("orchestra-worker-r-1"),
      user("u1", "read the file"),
      asst("a1", "u1", "reading", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/data/file" } }]),
      toolres("r1", "a1", "tc1", "read", body),
    ].join("\n") + "\n",
  );
  const { lines } = renderSession(path, { width: 80 });
  const text = plain(lines);
  const bodyShown = lines.filter((l) => plainStr(l).includes("RBODY_LINE_")).length;
  assert.equal(bodyShown, 0, "collapsed native read projects no body lines inline (not the raw dump the undefined definition produced)");
  assert.ok(text.includes("read"), "the tool name provenance is shown");
  assert.ok(text.includes("/data/file"), "the read path provenance is shown");
  rmSync(root, { recursive: true, force: true });
});

test("expanded native rendering colours the tool body inside the tool panel and never as chat", () => {
  const root = dir();
  const path = join(root, "e_orchestra-worker-e-1.jsonl");
  // renderItems is the lower-level render pass (renderSession initialises the
  // theme before calling it); seed the theme like the foreground path does.
  initTheme("dark");
  const body = Array.from({ length: 12 }, (_, i) => `EBODY_LINE_${i + 1}`).join("\n");
  writeFileSync(
    path,
    [
      hdr("orchestra-worker-e-1"),
      user("u1", "read it"),
      asst("a1", "u1", "reading", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/f" } }]),
      toolres("r1", "a1", "tc1", "read", body),
    ].join("\n") + "\n",
  );
  const items = contextMessages(parseSessionFile(path));
  const lines = renderItems(items, { width: 80, outputPad: 1, markdownTheme: getMarkdownTheme(), cwd: root, expanded: true });
  // Use the highest-numbered body line: it is not a prefix of any other, so the
  // occurrence count is unambiguous (EBODY_LINE_1 is a prefix of ..._10/_11/_12).
  const bodyLine = lines.find((l) => l.includes("EBODY_LINE_12"));
  assert.ok(bodyLine, "expanded native read renders the body inline");
  assert.match(bodyLine, FG, "the body line carries a foreground colour (native toolOutput)");
  assert.match(bodyLine, BG, "the body line sits inside the coloured tool panel");
  assert.equal(plain(lines).split("EBODY_LINE_12").length - 1, 1, "tool body appears once, not duplicated as a chat message");
  rmSync(root, { recursive: true, force: true });
});

test("foreground renders an actionable inline renderer error and keeps running (no exit, no raw dump, footer intact)", async () => {
  const root = dir();
  const path = join(root, "u_orchestra-worker-u-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-u-1", role: "builder", status: "succeeded" }));
  const bytes = [
    hdr("orchestra-worker-u-1"),
    user("u1", "hi"),
    asst("a1", "u1", "run", [{ type: "toolCall", id: "tcX", name: "orch_dispatch", arguments: { job: "SENTINEL_ARGS_SHOULD_NOT_APPEAR" } }]),
    toolres("rX", "a1", "tcX", "orch_dispatch", "SENTINEL_RESULT_SHOULD_NOT_APPEAR"),
    asst("a2", "rX", "AFTER_OK continues", [{ type: "toolCall", id: "tc1", name: "bash", arguments: { command: "echo hi" } }]),
    toolres("r1", "a2", "tc1", "bash", "AFTER_TOOLRESULT visible"),
  ].join("\n") + "\n";
  writeFileSync(path, bytes);
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    // A missing renderer for one tool must NOT abort the follower: it stays
    // foreground with the diagnostic visible, and the rest of the session
    // (later supported tools + the terminal footer) still renders.
    assert.ok(await waitFor(() => {
      const screen = lastPaintFrame(getOut());
      return /renderer error/i.test(screen) && screen.includes("Completed successfully");
    }), "viewer paints the inline error and completion footer");
    assert.equal(alive(child), true, "an unknown tool no longer aborts the viewer (stays alive) ");
    assert.equal(child.exitCode, null, "the viewer process did not exit on the unknown tool");
    const screen = lastPaintFrame(getOut());
    assert.match(screen, /renderer error/i, "loud renderer-error block rendered inline");
    assert.match(screen, /orch_dispatch/, "the renderer error names the tool with no renderer");
    assert.ok(!screen.includes("SENTINEL_ARGS_SHOULD_NOT_APPEAR"), "does not dump the raw tool arguments");
    assert.ok(!screen.includes("SENTINEL_RESULT_SHOULD_NOT_APPEAR"), "the unsupported tool's result does not leak as chat");
    assert.match(screen, /AFTER_OK/, "content after the failed tool still renders");
    assert.match(screen, /AFTER_TOOLRESULT/, "a later supported tool result still renders");
    assert.match(screen, /Completed successfully/, "the terminal footer still shows");
    assert.deepEqual(readFileSync(path), Buffer.from(bytes), "the failing renderer never mutates the source session");
  } finally {
    if (alive(child)) await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

test("foreground keeps long read/bash output inside the native tool region (collapsed) with footer, source intact", async () => {
  const root = dir();
  const path = join(root, "c_orchestra-worker-c-1.jsonl");
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "orchestra-worker-c-1", role: "builder", status: "succeeded" }));
  const readBody = Array.from({ length: 40 }, (_, i) => `CBODY_LINE_${i + 1}`).join("\n");
  const bashBody = Array.from({ length: 40 }, (_, i) => `CLINE_${i + 1}`).join("\n");
  const bytes = [
    hdr("orchestra-worker-c-1"),
    user("u1", "run"),
    asst("a1", "u1", "a read call", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/bigfile" } }]),
    toolres("r1", "a1", "tc1", "read", readBody),
    asst("a2", "r1", "a bash call", [{ type: "toolCall", id: "tc2", name: "bash", arguments: { command: "ls -R" } }]),
    toolres("r2", "a2", "tc2", "bash", bashBody),
  ].join("\n") + "\n";
  writeFileSync(path, bytes);
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "completed footer drawn despite tool renderer updates");
    const screen = lastPaintFrame(getOut());
    // read collapsed: the whole long body stays inside the tool block, not inline.
    assert.ok(!/CBODY_LINE_/.test(screen), "long read body stays collapsed (never projected inline)");
    assert.ok(screen.includes("/bigfile"), "read provenance (the file path) still shown");
    // bash collapsed: a bounded tail of the output, inside the tool region.
    assert.ok(screen.includes("CLINE_40"), "bash shows a bounded tail of its long output");
    assert.ok(!/\bCLINE_1\b/.test(screen), "bash output is collapsed to a tail (head not in last paint frame)");
    assert.match(screen, /earlier|expand/i, "native collapse hint present");
    // no duplicate chat projection of any tool body line, footer drawn once.
    assert.equal(count(screen, "CLINE_40"), 1, "bash body line appears once (not duplicated as chat)");
    assert.equal(count(screen, "Completed successfully"), 1, "footer shown once");
    assert.deepEqual(readFileSync(path), Buffer.from(bytes), "source session unchanged by the viewer");
    assert.equal(alive(child), true, "viewer retained foreground after completion");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});
