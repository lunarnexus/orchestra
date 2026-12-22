import assert from 'node:assert/strict';
import { makeSessionStub, makeCtx } from './helpers/orchestra-session-stub.mjs';
import { loadOrchestraExtension } from './helpers/orchestra-extension-record.mjs';

// Native footer-DISPLAY contract for the Pi translator, driven against the
// controlled `__session` core STUB (no real core, models, live Pi, or install).
//
// Owner-approved RESTORED v1 footer contract. The footer is composed by the
// adapter from the SEMANTIC status frame fields — `mode` (on/off) and
// `running_roles` (role -> positive running-job count) — never by parsing the
// core running-only `text`. These tests prove the DISPLAY/transport contract
// only — they never imply that the stub proves core timing. Actual core→footer
// lifetime visibility is covered by tests/pi-footer-live.test.mjs.
//
// Covers, per the approved thin-adapter contract:
//   - the widget is gated on the semantic mode: mode off (or unknown) HIDES it;
//   - the `(Orchestra:<mode>)` chip renders for any non-off mode;
//   - the active-role suffix is derived from core `running_roles` counts and
//     shown only while roles run (a novel role proves the adapter has no fixed
//     role vocabulary — it renders whatever core reports, it does not invent);
//   - the core running-only `text` (e.g. "no running jobs") is NEVER rendered;
//   - `/orch status` renders the core reply TEXT, not a structured JSON envelope;
//   - `before_agent_start` forwards the native event and asks the core for its
//     orchestrator instructions — it never issues an adapter-side status
//     subprocess/request of its own;
//   - the adapter has no own timer that re-renders the footer; it only follows
//     core pushes;
//   - a session replacement never renders a previous session's core footer;
//   - `session_shutdown` clears the widget and no post-close update/query occurs;
//   - a native `hasUI:false` context is safe (no widget write, no crash).

const stub = makeSessionStub();

// A controlled status push. The reply map keeps `initial-mode`/`status`/
// `orchestrator-instructions` scriptable; `statusFrame` is spread verbatim as
// the pushed status frame (mode / running_roles / native_session_ids).
function scen({ mode = 'on', statusFrame } = {}) {
  return {
    'initial-mode': { result: { mode } },
    'orchestrator-instructions': { result: { instructions: '' } },
    status: { result: { text: 'STATUS_TEXT' } },
    statusFrame: { text: 'Orchestra: running builder×1', mode, ...statusFrame },
  };
}

function footerOf(widgets) {
  for (let i = widgets.length - 1; i >= 0; i -= 1) {
    if (widgets[i].key === 'orchestra') {
      const c = widgets[i].content;
      return c === undefined ? '' : Array.isArray(c) ? c.join('\n') : String(c);
    }
  }
  return '';
}

// Visible role suffix under the passthrough theme (bold/dim stripped): first
// min(count,len) chars uppercased, remainder lowercased, sorted, space-joined.
function roleSuffix(counts) {
  return Object.entries(counts)
    .filter(([, c]) => c > 0)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([role, c]) => {
      const n = Math.min(c, role.length);
      return role.slice(0, n).toUpperCase() + role.slice(n).toLowerCase();
    })
    .join(' ');
}

// Restored v1 ALWAYS renders the usage/cost segment beside the chip. These stub
// scenarios carry no native_session_ids and the stub ctx has no priced model, so
// the segment is the genuine zero totals of a never-dispatched session.
const ZU = '↑0 ↓0 R0 CH0% -$0.000';

async function poll(label, fn, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (fn()) return;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${label}`);
    await new Promise((r) => setTimeout(r, 25));
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const hooks = new Map();
const tools = new Map();
const commands = new Map();
let entries = [];
let active = [];
const steers = [];

try {
  const { activate } = await loadOrchestraExtension({ recordRoot: stub.temp });
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: (t) => { tools.set(t.name, t); active.push(t.name); },
    registerCommand: (name, def) => commands.set(name, def),
    registerEntryRenderer() {},
    appendEntry: (type, data) => entries.push({ type, data }),
    getActiveTools: () => [...active],
    setActiveTools: (list) => { active = [...list]; },
    sendUserMessage: (m) => steers.push(String(m)),
  });
  assert.ok(tools.has('orch_dispatch') && tools.has('orch_status'), 'orch tools registered');
  assert.ok(hooks.has('session_start') && hooks.has('before_agent_start') && hooks.has('session_shutdown'),
    'lifecycle hooks registered');

  const outputText = () => entries.filter((e) => e.type === 'orchestra-output').map((e) => e.data?.text ?? '').join('\n');
  function orch(statusArgs, ctx) { return commands.get('orch').handler(statusArgs, ctx); }

  // Drive one fresh core status push by issuing a handled request; the stub
  // re-pushes its scripted statusFrame after each handled request frame.
  async function pushFooter(ctx, widgets, opts) {
    stub.setScenario(scen(opts));
    entries = [];
    await orch('status', ctx);
    return poll('footer updated', () => true); // handled request round-trips a status push
  }

  // --- the widget is gated on the semantic mode ------------------------------
  const wA = [];
  const ctx1b = makeCtx('display-b', { widgets: wA });
  stub.setScenario(scen({ mode: 'on', statusFrame: { running_roles: { builder: 2 }, concurrency_limit: 3 } }));
  await hooks.get('session_start')({}, ctx1b);
  assert.equal(footerOf(wA), `${ZU} (Orchestra:on) ${roleSuffix({ builder: 2 })}`,
    'the footer shows the genuine zero-usage segment, the mode chip, and the active-role suffix derived from running_roles counts');

  // A novel role proves the adapter renders whatever core reports: no adapter-side
  // role vocabulary could produce "zeta".
  await pushFooter(ctx1b, wA, { mode: 'on', statusFrame: { running_roles: { zeta: 3 } } });
  await poll('footer shows novel role', () => footerOf(wA) === `${ZU} (Orchestra:on) ${roleSuffix({ zeta: 3 })}`);
  assert.equal(footerOf(wA), `${ZU} (Orchestra:on) ${roleSuffix({ zeta: 3 })}`,
    'a novel role from core running_roles is rendered; the adapter does not hard-code role status');

  // --- the core running-only text is NEVER rendered --------------------------
  await pushFooter(ctx1b, wA, { mode: 'on', statusFrame: { text: 'Orchestra: no running jobs' } });
  await poll('idle footer = zero usage + chip', () => footerOf(wA) === `${ZU} (Orchestra:on)`);
  assert.equal(footerOf(wA), `${ZU} (Orchestra:on)`,
    'restored v1: no running roles -> the genuine zero-usage segment beside the chip; the generic "no running jobs" text is dropped, never rendered');
  assert.ok(!/no running jobs|running builder/.test(footerOf(wA)),
    'the core running-only text never appears in the restored footer');

  // --- mode off hides the widget entirely ------------------------------------
  await pushFooter(ctx1b, wA, { mode: 'off', statusFrame: { running_roles: { builder: 2 } } });
  await poll('mode off hides widget', () => footerOf(wA) === '');
  assert.equal(footerOf(wA), '', 'mode off clears/hides the below-editor widget even with running roles reported');

  // --- role suffix present only while roles run ------------------------------
  await pushFooter(ctx1b, wA, { mode: 'on', statusFrame: { running_roles: { verifier: 1 } } });
  await poll('verifier role shown', () => footerOf(wA) === `${ZU} (Orchestra:on) ${roleSuffix({ verifier: 1 })}`);
  assert.equal(footerOf(wA), `${ZU} (Orchestra:on) ${roleSuffix({ verifier: 1 })}`, 'the active-role suffix reflects the current running roles');
  await pushFooter(ctx1b, wA, { mode: 'on', statusFrame: {} }); // roles cleared
  await poll('roles cleared -> zero usage + chip', () => footerOf(wA) === `${ZU} (Orchestra:on)`);
  assert.equal(footerOf(wA), `${ZU} (Orchestra:on)`, 'when no roles run, the suffix disappears and the genuine zero-usage segment + chip remain');

  // --- /orch status renders core reply text, not a structured JSON envelope ---
  stub.setScenario({
    ...scen({ mode: 'on', statusFrame: {} }),
    status: { result: { text: 'Orchestra: on\n\nThis session:\n  #1     builder     running   run deadbeef\n' } },
  });
  entries = [];
  await orch('status', ctx1b);
  const shown = outputText();
  assert.match(shown, /This session:/, 'the detailed core status reply text is displayed by /orch status');
  assert.ok(!shown.trimStart().startsWith('{'), 'no raw JSON is shown for /orch status');
  assert.doesNotMatch(shown, /"session_jobs"/, 'the structured status envelope stays out of user output');

  // --- command errors surface the real core cause ----------------------------
  stub.setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { error: 'status boundary exploded' } });
  entries = [];
  await orch('status', ctx1b);
  assert.match(outputText(), /status boundary exploded/, 'a failing status surfaces the core error verbatim');

  // --- before_agent_start: forwards the event, asks core for its instructions,
  //     and never runs an adapter-side status subprocess of its own ------------
  stub.setScenario(scen({ mode: 'on', statusFrame: {} }));
  stub.reset();
  const statusReqsBefore = stub.requests().filter((r) => r.operation === 'status').length;
  await hooks.get('before_agent_start')(
    { type: 'before_agent_start', messageType: 'user', prompt: 'next turn', systemPrompt: 'NATIVE BASE PROMPT' },
    ctx1b,
  );
  await poll('host_event frame forwarded to core',
    () => stub.frames().some((f) => f.frame === 'host_event' && f.msg.event === 'before_agent_start'));
  const instrReq = stub.requests().find((r) => r.operation === 'orchestrator-instructions');
  assert.ok(instrReq, "before_agent_start must request the core-owned 'orchestrator-instructions' operation");
  assert.deepEqual(instrReq.arguments, {}, 'the orchestrator-instructions request arguments must be exactly {}');
  assert.equal(stub.requests().filter((r) => r.operation === 'status').length, statusReqsBefore,
    'the agent-start event triggers no independent status subprocess of the adapter');

  // --- the adapter has no own timer that re-renders the footer on its own -----
  await pushFooter(ctx1b, wA, { mode: 'on', statusFrame: { running_roles: { builder: 2 } } });
  await poll('builder footer rendered', () => footerOf(wA) === `${ZU} (Orchestra:on) ${roleSuffix({ builder: 2 })}`);
  const rendered = footerOf(wA);
  await sleep(300); // well under the core 10s backstop; no new core request
  assert.equal(footerOf(wA), rendered,
    'the adapter does not self-update the footer (no Pi-side timer); it only follows core pushes');

  // --- session replacement never renders the previous session's footer --------
  const wB = [];
  const ctx2 = makeCtx('display-next', { widgets: wB });
  stub.setScenario(scen({ mode: 'on', statusFrame: { running_roles: { verifier: 1 } } }));
  await hooks.get('session_start')({}, ctx2); // replaces ctx1b's connection
  assert.equal(footerOf(wB), `${ZU} (Orchestra:on) ${roleSuffix({ verifier: 1 })}`, 'the replaced-to session shows its own footer');
  await poll('old session footer is stable', () => footerOf(wA) === rendered);
  assert.equal(footerOf(wA), rendered, 'the replaced-away session widget is untouched (stale footer never re-applied)');

  // --- shutdown clears the widget and no post-close update/query happens ------
  await hooks.get('session_shutdown')({}, ctx2);
  assert.equal(footerOf(wB), '', 'session_shutdown clears the below-editor widget');
  const closedRequests = stub.requests().length;
  await hooks.get('before_agent_start')({ messageType: 'user', prompt: 'after' }, ctx2); // must be a no-op
  const stopResult = await orch('status', ctx2); // not-connected path
  await poll('shutdown cleared connection', () => stub.requests().length === closedRequests);
  assert.equal(stub.requests().length, closedRequests, 'no status query is issued after the connection closed');
  void stopResult;

  // --- hasUI:false is safe: no widget write, no crash -------------------------
  let widgetTouched = false;
  const ctxNoUI = {
    hasUI: false,
    sessionManager: { getSessionId: () => 'no-ui', buildContextEntries: () => [], getBranch: () => [] },
    ui: {
      theme: { fg: (_c, t) => t, bold: (t) => t },
      setWidget: () => { widgetTouched = true; },
      notify: () => {},
    },
  };
  stub.setScenario(scen({ mode: 'on', statusFrame: { running_roles: { builder: 2 } } }));
  await hooks.get('session_start')({}, ctxNoUI);
  entries = [];
  await orch('status', ctxNoUI); // emits to stdout, never a widget
  assert.ok(!widgetTouched, 'a hasUI:false native context must never receive a widget write');
  await hooks.get('session_shutdown')({}, ctxNoUI); // release the open connection

  console.log('Pi footer native-display contract passed');
} finally {
  stub.cleanup();
}
