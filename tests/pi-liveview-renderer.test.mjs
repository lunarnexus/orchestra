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
} from "../extensions/pi/liveview/viewer.mjs";

const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\]133;[A-C]\x07/g;
const CLEAR_FRAME = "\x1b[2J\x1b[H";
const plain = (lines) => lines.join("\n").replace(ANSI, "");
const plainStr = (text) => text.replace(ANSI, "");
// A clear repaints the whole screen, so the CURRENT visible screen is whatever
// was written after the LAST clear. Inspect that (not the raw cumulative stdout)
// to assert one coherent snapshot rather than counting markers across re-emits.
const visibleScreen = (raw) => {
  const i = raw.lastIndexOf(CLEAR_FRAME);
  return plainStr(i >= 0 ? raw.slice(i + CLEAR_FRAME.length) : raw);
};
const count = (haystack, needle) => haystack.split(needle).length - 1;

const VIEWER = fileURLToPath(new URL("../extensions/pi/liveview/viewer.mjs", import.meta.url));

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
        JSON.stringify({ type: "message", id: "a1", parentId: "u1", timestamp: "t", message: { role: "assistant", provider: "p", model: "m", stopReason: "stop", content: [{ type: "text", text: "ASSISTANT_MARKER I will read it." }, { type: "toolCall", id: "tc1", name: "read", arguments: { path: "/x" } }] } }),
        JSON.stringify({ type: "message", id: "r1", parentId: "a1", timestamp: "t", message: { role: "toolResult", toolCallId: "tc1", toolName: "read", isError: false, content: [{ type: "text", text: "TOOLRESULT_MARKER config body line" }] } }),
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
  assert.ok(text.includes("read"), "tool-call name rendered by the native tool component");
  assert.ok(text.includes("TOOLRESULT_MARKER"), "tool result attached and rendered");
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
      width: 80, outputPad: 1, markdownTheme: getMarkdownTheme(),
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

for (const [status, label] of [["succeeded", "Completed successfully"], ["failed", "Failed"], ["cancelled", "Cancelled"]]) {
test(`foreground frames the session and renders ${status} without modifying the log`, async () => {
  const { root, path } = sessionPath();
  const statusFile = join(root, "viewer-status.json");
  writeFileSync(statusFile, JSON.stringify({ session_id: "native-session-1", role: "intern", status: "following" }));
  const bytes = readFileSync(path);
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("TOOLRESULT_MARKER")));
    const initial = plainStr(getOut());
    assert.ok(getOut().startsWith("\x1b[2J\x1b[H"), "clears the startup shell command");
    assert.match(initial, /Orchestra Live View.*intern/);
    assert.match(initial, /native-session-1/);
    assert.ok(!initial.includes(label), "no completion inferred from the final saved message");
    writeFileSync(statusFile, JSON.stringify({ session_id: "native-session-1", role: "intern", status }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes(label)));
    assert.equal(alive(child), true, "completion retains the viewer");
    assert.deepEqual(readFileSync(path), bytes, "no lifecycle data is written into the source session");
    assert.equal(count(visibleScreen(getOut()), "TOOLRESULT_MARKER"), 1, "footer does not duplicate the transcript on the visible screen");
  } finally {
    await terminate(child);
    rmSync(root, { recursive: true, force: true });
  }
});

}

// --- connected regression: a late tool result repaints ONE coherent screen -----
//
// Drives the real viewer subprocess through the production sequence: first
// tool-call observed, then the matching tool result is appended (an earlier
// line changes), then a later message, then a terminal status. The VISIBLE
// screen (content after the last clear) must hold exactly one copy of each
// message plus the footer, with the role and job-suffixed id preserved.
test("late tool result repaints a single visible transcript (no duplicate) with footer retained", async () => {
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
      asst("a1", "u1", "REG_ASSIST working", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/x" } }]),
    ].join("\n") + "\n",
  );
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    // 1. first tool-call observed on screen.
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_ASSIST")), "first assistant tool-call rendered");
    // 2. append the matching tool result: an earlier line now changes.
    appendFileSync(path, toolres("r1", "a1", "tc1", "read", "REG_RESULT body") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_RESULT")), "tool result rendered after append");
    // 3. a later message appends (append-only tail).
    appendFileSync(path, asst("a2", "r1", "REG_NEXT follow-on") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("REG_NEXT")), "later message appended");
    // 4. terminal status -> footer.
    writeFileSync(statusFile, JSON.stringify({ session_id: session, role: "builder", status: "succeeded" }));
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "footer shown");

    // VISIBLE screen holds exactly one coherent copy of everything.
    const screen = visibleScreen(getOut());
    assert.equal(count(screen, "REG_USER"), 1, "user appears once on the visible screen");
    assert.equal(count(screen, "REG_ASSIST"), 1, "assistant appears once (no duplicate from the repaint)");
    assert.equal(count(screen, "REG_RESULT"), 1, "tool result appears once");
    assert.equal(count(screen, "REG_NEXT"), 1, "later message appears once");
    assert.equal(count(screen, "Completed successfully"), 1, "footer shown once");
    assert.match(screen, /builder/, "role preserved on the visible screen");
    assert.match(screen, /-1\b/, "job id suffix preserved in the abbreviated header");
    assert.equal(alive(child), true, "viewer retained foreground after completion");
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
      asst("a1", "u1", "RET_ASSIST working", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/x" } }]),
    ].join("\n") + "\n",
  );
  const { child, getOut } = spawnViewer([path, `--status-file=${statusFile}`]);
  try {
    assert.ok(await waitFor(() => plainStr(getOut()).includes("Completed successfully")), "footer drawn on first paint");
    // A tool result arrives after the footer: this changes an earlier line and
    // forces a repaint, which must redraw the footer too (not leave it hidden).
    appendFileSync(path, toolres("r1", "a1", "tc1", "read", "RET_RESULT body") + "\n");
    assert.ok(await waitFor(() => plainStr(getOut()).includes("RET_RESULT")), "tool result rendered after footer");
    const screen = visibleScreen(getOut());
    assert.equal(count(screen, "RET_ASSIST"), 1, "transcript still one copy after the repaint");
    assert.ok(screen.includes("RET_RESULT"), "tool result visible after repaint");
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
      asst("a1", "u1", "WAIT_ASSISTANT working", [{ type: "toolCall", id: "tc1", name: "read", arguments: { path: "/x" } }]),
      toolres("r1", "a1", "tc1", "read", "WAIT_TOOLRESULT result body"),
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
