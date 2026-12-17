import assert from 'node:assert/strict';
import { readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createLiveCoreHost, makeContext } from './helpers/pi-live-core-host.mjs';
import { loadOrchestraExtension } from './helpers/orchestra-extension-record.mjs';

// One connected slash-to-successful-open journey: the user's bare
// `/orch liveview` control opens a viewer for the latest subagent launch
// confirmed for THIS attachment, with the whole transport in between running for
// real and AUTOMATIC VIEWING DISABLED.
//
// Every boundary that this journey must prove is real:
//   - the REAL Pi extension command forwards the id-less default-target request
//     over a real `__session` connection to the REAL Python core;
//   - the launch it defaults to is confirmed by a REAL worker transport: the
//     core dispatches a real detached `__run` worker whose REAL Pi harness
//     queries the (scripted) Pi child for `get_state` and carries the confirmed
//     native identity back over the real notify channel as a `session_identity`
//     frame — nothing here injects the identity into the runtime;
//   - `liveview_enabled: false` is the live configuration, so the identity frame
//     must confirm the default target WITHOUT opening anything automatically;
//   - the open itself runs the REAL renderer and the REAL cmux presentation
//     adapter, so success is only reachable if the native source resolves and a
//     real `cmux new-surface` control succeeds — answered exclusively by a
//     scripted fake `cmux`, so a real cmux is never consulted and no real tab,
//     pane, or focus is ever touched.
//
// `pi-liveview-controls.test.mjs` already pins the id-less forwarding and the
// core's no-confirmed-launch reason; this file owns the one journey it cannot
// reach: an actual successful open through the worker-transport-confirmed
// default. No live model, Pi session, or global install is involved.

// Clear the ambient markers this journey owns before anything loads or starts.
// The suite runs inside an Orchestra dispatch child in a cmux terminal, so an
// inherited ORCHESTRA_DISPATCH_BUDGET would make the core refuse the dispatch
// closed and PI_SESSION_* / CMUX_* would make the adapter and core adopt a
// caller this test never chose. The caller context is injected explicitly below.
delete process.env.ORCHESTRA_DISPATCH_BUDGET;
delete process.env.PI_SESSION_ID;
delete process.env.PI_SESSION_FILE;
delete process.env.CMUX_WORKSPACE_ID;
delete process.env.CMUX_SURFACE_ID;

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });

const SESSION = 'pi:OPEN1';
const CALLER_WORKSPACE = 'ws-liveview-open';
const CALLER_SURFACE = 'surface-liveview-open';
const TASK_LABEL = 'liveview-open-journey-label';
const CONTROLLED_ANSWER = 'ZZTEST-CONTROLLED-LIVEVIEW-ANSWER';

// The created surface identity the scripted fake cmux reports for a new tab.
const CREATED_SURFACE_ID = '7a1b2c3d-4e5f-4a1b-8c2d-3e4f5a6b7c8d';

// --- scripted fake `cmux` (host.temp is first on PATH) ----------------------
// Answers only the controls this journey needs and logs every invocation, so
// the test can tell a probe from an actual open. Any other subcommand exits
// nonzero: a real cmux is never a fallback.
const cmuxCalls = join(host.temp, 'cmux-calls.log');
writeFileSync(cmuxCalls, '');
writeFileSync(
  join(host.temp, 'cmux'),
  `#!${process.execPath}\n`
  + 'const fs = require("node:fs");\n'
  + `fs.appendFileSync(${JSON.stringify(cmuxCalls)}, process.argv.slice(2).join(" ") + "\\n");\n`
  + 'const a = process.argv.slice(2);\n'
  + "const flag = (n) => { const i = a.indexOf(n); return i >= 0 ? a[i + 1] : ''; };\n"
  + 'const say = (o) => { process.stdout.write(JSON.stringify(o)); process.exit(0); };\n'
  + "if (a.includes('identify')) {\n"
  + "  const w = flag('--workspace'), s = flag('--surface');\n"
  + "  say({ caller: { workspace_id: w, surface_id: s, pane_id: 'pane-' + s } });\n"
  + '}\n'
  + `if (a.includes('new-surface')) say({ surface_id: ${JSON.stringify(CREATED_SURFACE_ID)}, surface_ref: 'surface:77' });\n`
  + "if (a.includes('tab-action') || a.includes('close-surface')) say({ ok: true });\n"
  + 'process.exit(2);\n',
  { mode: 0o755 },
);
const cmuxLog = () => readFileSync(cmuxCalls, 'utf8');
const cmuxCallsOf = (subcommand) =>
  cmuxLog().split('\n').filter((line) => line.split(' ').includes(subcommand));

// --- scripted fake Pi harness ----------------------------------------------
// Speaks the Pi RPC protocol the REAL PiHarness drives: it accepts the prompt,
// reports its native session identity through the correlated `get_state` reply,
// and creates the saved session source the on-demand viewer resolves. It settles
// only AFTER answering `get_state` (with a bounded fallback) so the confirmed
// identity always precedes the terminal outcome, exactly as a real Pi child's
// does. `--session-id` is the worker session id the harness launched it under,
// so the reported native id and the source file name are the child's own facts.
const fakePi = join(host.temp, 'fake-pi-identity');
writeFileSync(
  fakePi,
  `#!${process.execPath}\n`
  + 'const fs = require("node:fs");\n'
  + 'const path = require("node:path");\n'
  + 'const readline = require("node:readline");\n'
  + 'const argv = process.argv.slice(2);\n'
  + "const sid = argv[argv.indexOf('--session-id') + 1];\n"
  + 'const root = process.env.PI_CODING_AGENT_SESSION_DIR || "";\n'
  + "const source = root ? path.join(root, '2030-01-01T00-00-00-000Z_' + sid + '.jsonl') : '';\n"
  + `const answer = ${JSON.stringify(CONTROLLED_ANSWER)} + '\\nTask status: succeeded';\n`
  + 'function send(o) { process.stdout.write(JSON.stringify(o) + "\\n"); }\n'
  + 'function settle() {\n'
  + "  send({ type: 'message_end', message: { role: 'assistant', stopReason: 'stop',\n"
  + "        content: [{ type: 'text', text: answer }] } });\n"
  + "  send({ type: 'agent_settled', aborted: false });\n"
  + '}\n'
  + 'let states = 0, prompted = false, settled = false, timer = null;\n'
  + 'function maybeSettle() {\n'
  + '  if (settled || !prompted || states < 1) return;\n'
  + '  settled = true;\n'
  + '  if (timer) { clearTimeout(timer); timer = null; }\n'
  + '  settle();\n'
  + '}\n'
  + 'readline.createInterface({ input: process.stdin }).on("line", (line) => {\n'
  + '  let msg; try { msg = JSON.parse(line); } catch { return; }\n'
  + "  if (msg.type === 'prompt') {\n"
  + '    if (source) fs.writeFileSync(source, JSON.stringify({ type: "session", session: sid }) + "\\n");\n'
  + '    prompted = true;\n'
  + '    send({ id: msg.id, type: "response", success: true });\n'
  + '    timer = setTimeout(() => { states = 1; maybeSettle(); }, 1500);\n'
  + '    maybeSettle();\n'
  + "  } else if (msg.type === 'get_state') {\n"
  + '    send({ id: msg.id, type: "response", success: true,\n'
  + '           data: { sessionId: sid, sessionFile: source } });\n'
  + '    states += 1;\n'
  + '    maybeSettle();\n'
  + "  } else if (msg.type === 'get_last_assistant_text') {\n"
  + "    send({ id: msg.id, type: 'response', command: 'get_last_assistant_text', data: { text: answer } });\n"
  + '  }\n'
  + '});\n',
  { mode: 0o755 },
);
// Point the discovered `pi` harness at this child instead of the fixture's
// model-only fake (which never answers `get_state`, so it can confirm no
// identity). Same harness, same harness name; only the scripted child differs.
writeFileSync(join(host.configDir, 'harnesses.yaml'), `pi:\n  harness: pi\n  command: ["${fakePi}"]\n`);

// Automatic viewing off — the setting under test. On-demand live view is
// documented to remain available regardless of it, and the default target is
// confirmed independently of automatic opening, so this journey must succeed
// while nothing opens by itself.
writeFileSync(
  join(host.configDir, 'config.yaml'),
  `${readFileSync(join(host.configDir, 'config.yaml'), 'utf8')}liveview_enabled: false\n`,
);

const hooks = new Map();
const tools = new Map();
const commands = new Map();
const entries = [];
let active = ['orch_dispatch', 'orch_status'];

try {
  const { activate } = await loadOrchestraExtension({ recordRoot: repoRoot });
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: (tool) => tools.set(tool.name, tool),
    registerCommand: (name, definition) => commands.set(name, definition),
    registerEntryRenderer() {},
    appendEntry: (type, data) => entries.push({ type, data }),
    getActiveTools: () => [...active],
    setActiveTools: (value) => { active = [...value]; },
    sendUserMessage: () => {},
  });

  const dispatchTool = tools.get('orch_dispatch');
  const command = commands.get('orch');
  assert.ok(dispatchTool, 'orch_dispatch must be registered for the journey');
  assert.ok(command, '/orch must be registered');

  const outputs = () =>
    entries.filter((e) => e.type === 'orchestra-output').map((e) => e.data?.text ?? '').join('\n');

  // The caller the core must open the viewer IN: the fake cmux resolves exactly
  // these ids, and the probe proves the availability check ran against the fake.
  process.env.CMUX_WORKSPACE_ID = CALLER_WORKSPACE;
  process.env.CMUX_SURFACE_ID = CALLER_SURFACE;
  host.trackSession(SESSION);
  const ctx = makeContext('OPEN1');
  await hooks.get('session_start')({}, ctx);

  // Automatic viewing is off in the live configuration, yet on-demand live view
  // is still offered to the model and the native control: the setting gates
  // automatic opening only.
  const actions = host.frames()
    .filter((f) => f.dir === 'out' && f.frame.kind === 'reply'
      && f.frame.result && f.frame.result.tools)
    .map((f) => f.frame.result.tools.actions)
    .at(-1);
  assert.ok(actions && actions.includes('liveview'),
    `an automatic-viewing-off core still offers on-demand live view (actions: ${actions})`);

  // --- 1: a real dispatch confirms the launch through the real transport -----
  const ack = await dispatchTool.execute('t1', {
    goal: 'journey goal for the id-less live view default',
    role: 'plain',
    taskLabel: TASK_LABEL,
  }, undefined, undefined, ctx);
  assert.equal(ack.isError, false, `dispatch must be accepted: ${JSON.stringify(ack)}`);
  const ackText = (ack.content ?? []).map((p) => p.text ?? '').join('\n');
  const runId = host.trackRun(ackText);
  assert.ok(runId, `the acknowledgement carries a real run id (got: ${ackText})`);
  const jobNative = `orchestra-worker-${runId.replace(':', '-')}-1`;

  // The run reaching a delivered report is the ordering barrier: the identity
  // frame rides the SAME notify channel ahead of the terminal frame, so once the
  // core has delivered the report it has already handled the confirmed identity.
  await host.poll('dispatched run delivered its report', () =>
    host.nativeRequests('deliver_report').length >= 1, 30000);
  const report = host.nativeRequests('deliver_report').at(-1).arguments?.text ?? '';
  assert.match(report, /succeeded/, 'the dispatched job really ran to a succeeded end');
  assert.equal(host.activeJobs(SESSION).length, 0, 'the dispatched run drained in the durable queue');

  // Automatic viewing stayed off: the availability probe reached the scripted
  // fake cmux, but no viewer was opened for the confirmed launch.
  assert.match(cmuxLog(), /identify --workspace ws-liveview-open --surface surface-liveview-open/,
    'availability resolved the caller through the scripted fake cmux (no real cmux consulted)');
  assert.equal(cmuxCallsOf('new-surface').length, 0,
    'automatic viewing disabled: the confirmed launch opened no viewer by itself');

  // --- 2: bare /orch liveview opens the confirmed launch ---------------------
  entries.length = 0;
  await command.handler('liveview', ctx);
  const opened = outputs();

  // The core's own success text, naming the CHILD's native session (the job's
  // mapped worker session) — never the parent/attachment session, and never the
  // no-confirmed-launch reason the id-less request gets before any launch.
  assert.ok(opened.length > 0 && !opened.trimStart().startsWith('{'),
    `/orch liveview renders readable core text (got: ${opened})`);
  assert.ok(!/has been confirmed/i.test(opened),
    `the confirmed launch is the default target, not the no-target reason (got: ${opened})`);
  assert.ok(opened.includes(jobNative),
    `/orch liveview opened the dispatched job's own native session ${jobNative} (got: ${opened})`);
  assert.ok(!opened.includes(SESSION),
    'the opened session is the subagent, never the originating attachment');

  // The open is a real cmux control against the caller's own pane, running the
  // real Pi viewer on the saved source the child actually created.
  const surfaces = cmuxCallsOf('new-surface');
  assert.equal(surfaces.length, 1, 'the slash opened exactly one cmux surface');
  assert.match(surfaces[0], /--pane pane-surface-liveview-open/,
    'the viewer opens in the caller pane the fake cmux resolved');
  assert.match(surfaces[0], /--workspace ws-liveview-open/,
    'the open is scoped to the caller workspace');
  assert.match(surfaces[0], /viewer\.mjs/,
    'the opened command is the real bundled Pi LiveView viewer');
  assert.ok(surfaces[0].includes(`${jobNative}.jsonl`),
    `the viewer is launched on the child's own saved session source (got: ${surfaces[0]})`);

  // The tab is titled from this run's dispatch label, on the created surface.
  const renames = cmuxCallsOf('tab-action');
  assert.equal(renames.length, 1, 'the created surface is titled once');
  assert.match(renames[0], /--action rename/, 'the title is set through the rename action');
  assert.ok(renames[0].includes(`--surface ${CREATED_SURFACE_ID}`),
    'the title rename targets the created surface identity, never an ambient tab');
  assert.ok(renames[0].includes(TASK_LABEL),
    `the tab title carries the dispatched task label (got: ${renames[0]})`);

  console.log('Pi live-view id-less slash to successful open passed');
} finally {
  delete process.env.CMUX_WORKSPACE_ID;
  delete process.env.CMUX_SURFACE_ID;
  try { hooks.get('session_shutdown')({}, makeContext('OPEN1')); } catch { /* best-effort */ }
  try { await host.waitForCompletedEndState(); } catch { /* bounded teardown below */ }
  await host.teardown();
  try { rmSync(host.temp, { recursive: true, force: true }); } catch { /* already removed */ }
}
