import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createJiti } from 'jiti';

// Native usage/cost footer contract for the Pi translator, against a controlled
// `__session` core STUB (no real core, models, live Pi, or install).
//
// Owner-approved RESTORED v1 footer contract. The footer is built from the
// SEMANTIC status frame fields — `mode` (on/off), `running_roles`
// (role -> positive running-job count), and `native_session_ids` — and the live
// Pi transcripts for exactly those ids, priced with the native current-model
// handle captured from the current context/event. The adapter NEVER parses the
// core status `text` for the footer, never renders a "no running jobs"/generic
// filler, and never caches a worker-id set, core snapshot, mtime, or cost.
//
// Restored field order/format (each field dim, space-joined):
//   ↑<input> ↓<output> R<reasoning> CH<round(cacheRead/(cacheRead+cacheWrite)*100)>% -$/
//   then the (Orchestra:<mode>) chip, then the active-role suffix only when
//   running roles exist. Mode off (or unknown) hides the widget.
//
// Proves:
//   - totals (incl. reasoning) are summed across the supplied cross-session ids
//     and rendered in the restored order, beside the mode chip;
//   - ids are NOT cached: a changed id list and a changed transcript file both
//     update on the next push (no file/mtime/id cache);
//   - reasoning comes from the real native Usage.reasoning transcript field;
//   - a never-dispatched idle session (mode on, no ids) renders the GENUINE
//     zero-usage segment (restored v1 always renders usage; no fabricated chip-only);
//   - a retained completed idle session (mode on, completed ids, no running
//     roles) still renders the summed accumulated usage (never a fake zero);
//   - mode off / missing mode -> the widget is hidden;
//   - the active-role suffix is derived from core running_roles counts and is
//     shown only while roles run;
//   - the core status `text` is never rendered into the footer;
//   - session_shutdown owner guard clears the widget with no stale re-add.

// -- fixtures: a session dir with native worker transcripts -------------------

const sessionDir = mkdtempSync(join(tmpdir(), 'orch-usage-sessions-'));

// Transcripts are named `..._<id>.jsonl`; the id is what core supplies. Reasoning
// is the real native per-message `usage.reasoning` field.
const ALPHA = [
  { message: { usage: { input: 1000, output: 200, cacheRead: 50, cacheWrite: 0, reasoning: 0 } } },
  { message: { usage: { input: 500, output: 200, cacheRead: 0, cacheWrite: 0, reasoning: 12 } } },
];
const BETA = [{ message: { usage: { input: 250, output: 50, cacheRead: 0, cacheWrite: 0, reasoning: 0 } } }];
writeFileSync(join(sessionDir, 'pi_alpha.jsonl'), ALPHA.map((o) => JSON.stringify(o)).join('\n'));
writeFileSync(join(sessionDir, 'pi_beta.jsonl'), BETA.map((o) => JSON.stringify(o)).join('\n'));
process.env.PI_CODING_AGENT_SESSION_DIR = sessionDir;

// A priced model handle (per-million-token rates). cacheRead/cacheWrite are 0 so
// cost is input + 2*output, computed here independently of the adapter.
const COST_RATES = { input: 1_000_000, output: 2_000_000, cacheRead: 0, cacheWrite: 0 };
const expectedCost = (input, output) => input + 2 * output; // cache rates are 0

// Independent oracle mirroring the RESTORED v1 field format.
function compact(value) {
  const abs = Math.abs(value);
  const c = (d, s) => {
    const scaled = value / d;
    const decimals = Math.abs(scaled) < 10 ? 1 : 0;
    return `${scaled.toFixed(decimals).replace(/\.0$/, '')}${s}`;
  };
  if (abs >= 1_000_000) return c(1_000_000, 'M');
  if (abs >= 1_000) return c(1_000, 'k');
  return String(value);
}
function usageSegment(u) {
  const cacheTotal = (u.cacheRead || 0) + (u.cacheWrite || 0);
  const hit = cacheTotal > 0 ? Math.round((u.cacheRead / cacheTotal) * 100) : 0;
  return `↑${compact(u.input)} ↓${compact(u.output)} R${compact(u.reasoning || 0)} CH${hit}% -$${expectedCost(u.input, u.output).toFixed(3)}`;
}
// Visible role suffix under the passthrough theme (bold/dim stripped): the first
// min(count, len) chars uppercased, the remainder lowercased, sorted, space-joined.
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
const ALPHA_SUM = { input: 1500, output: 400, cacheRead: 50, cacheWrite: 0, reasoning: 12 };
const BETA_SUM = { input: 250, output: 50, cacheRead: 0, cacheWrite: 0, reasoning: 0 };
const AB_SUM = { input: 1750, output: 450, cacheRead: 50, cacheWrite: 0, reasoning: 12 };

// -- controlled core stub (emits full status frames) --------------------------

const temp = mkdtempSync(join(tmpdir(), 'orch-usage-stub-'));
const replyPath = join(temp, 'scenario.json');
writeFileSync(replyPath, JSON.stringify({}));

const SHIM = `#!${process.execPath}
const fs = require('node:fs');
const args = process.argv.slice(2);
const replyPath = process.env.ORCH_USAGE_REPLY || '';
function scen() { try { return JSON.parse(fs.readFileSync(replyPath, 'utf8')); } catch (e) { return {}; } }
function write(obj) { process.stdout.write(JSON.stringify(obj) + '\\n'); }
function push() { const s = scen().status; if (s && typeof s.text === 'string') write({ kind: 'status', ...s }); }
if (args.includes('tool-info')) {
  process.stdout.write(JSON.stringify({
    dispatch: { label: 'D', description: 'Submit.', params: { goal: 'g.', additionalContext: 'c.', role: 'r.', taskLabel: 'l.' } },
    status: { label: 'S', description: 'Manage.', params: { action: 'a.', limit: 'n.', runId: 'i.' } },
    command: { description: '/orch', subcommands: ['help', 'on', 'off', 'doctor', 'status', 'history', 'stop', 'roles', 'do'] },
    actions: ['status', 'history', 'stop', 'help', 'doctor', 'roles'],
  }));
  process.exit(0);
}
if (args.includes('__session')) {
  push();
  let buf = '';
  process.stdin.setEncoding('utf8');
  process.stdin.on('data', (chunk) => {
    buf += chunk; let nl;
    while ((nl = buf.indexOf('\\n')) >= 0) {
      const line = buf.slice(0, nl); buf = buf.slice(nl + 1);
      if (!line.trim()) continue;
      let msg; try { msg = JSON.parse(line); } catch (e) { continue; }
      if (msg.kind === 'request') {
        const plan = scen()[msg.operation];
        if (plan && typeof plan.error === 'string') write({ kind: 'reply', id: msg.id, error: plan.error });
        else write({ kind: 'reply', id: msg.id, result: (plan && plan.result) || {} });
        push();
      }
    }
  });
  process.stdin.on('end', () => process.exit(0));
  return;
}
process.exit(0);
`;
writeFileSync(join(temp, 'python3'), SHIM, { mode: 0o755 });
process.env.PATH = `${temp}:${process.env.PATH}`;
process.env.ORCHESTRA_CONFIG = temp;
process.env.ORCH_USAGE_REPLY = replyPath;

const setScenario = (s) => writeFileSync(replyPath, JSON.stringify(s));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// -- minimal native context with a priced model + widget capture --------------

function makeCtx(sessionId) {
  const widgets = [];
  const ctx = {
    hasUI: true,
    model: { id: 'priced-test-model', cost: { ...COST_RATES } },
    sessionManager: {
      getSessionId: () => sessionId,
      buildContextEntries: () => [],
      getBranch: () => [],
    },
    ui: {
      theme: { fg: (_c, t) => t, bold: (t) => t },
      setWidget: (key, content, options) => widgets.push({ key, content, options }),
      notify: () => {},
    },
  };
  return {
    ctx,
    widgets,
    footer: () => {
      for (let i = widgets.length - 1; i >= 0; i -= 1) {
        if (widgets[i].key === 'orchestra') {
          const c = widgets[i].content;
          return c === undefined ? '' : Array.isArray(c) ? c.join('\n') : String(c);
        }
      }
      return '';
    },
    touched: () => widgets.filter((w) => w.key === 'orchestra').length,
  };
}

async function poll(label, fn, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (fn()) return;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${label}`);
    await sleep(25);
  }
}

const hooks = new Map();

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool() {},
    registerCommand() {},
    registerEntryRenderer() {},
    appendEntry() {},
    getActiveTools: () => [],
    setActiveTools: () => {},
    sendUserMessage: () => {},
  });

  // --- restored field order: usage totals (incl. reasoning) + mode chip ------
  // The core `text` is a running-only meter string that MUST NOT be rendered.
  const filler = 'Orchestra: running builder×1';
  setScenario({
    'initial-mode': { result: { mode: 'on' } },
    status: { text: filler, mode: 'on', native_session_ids: ['alpha', 'beta'] },
  });
  const h = makeCtx('usage-session');
  await hooks.get('session_start')({}, h.ctx);
  const expectedAB = `${usageSegment(AB_SUM)} (Orchestra:on)`;
  await poll(`footer = ${expectedAB}`, () => h.footer() === expectedAB);
  assert.equal(h.footer(), expectedAB, 'restored ↑ ↓ R CH -$ fields for the supplied cross-session ids, beside the mode chip');
  assert.ok(!h.footer().includes(filler), 'the core running-only text is never rendered into the footer');
  assert.ok(h.footer().includes('R12'), 'reasoning is read from the real native usage.reasoning transcript field');
  assert.ok(h.footer().includes('CH100%'), 'cache hit% = round(cacheRead/(cacheRead+cacheWrite)*100)');

  // --- ids are NOT cached: a changed id list updates immediately --------------
  setScenario({
    'initial-mode': { result: { mode: 'on' } },
    status: { text: filler, mode: 'on', native_session_ids: ['alpha'] },
  });
  const h2 = makeCtx('usage-session-2');
  await hooks.get('session_start')({}, h2.ctx);
  const expectedA = `${usageSegment(ALPHA_SUM)} (Orchestra:on)`;
  await poll(`footer = ${expectedA}`, () => h2.footer() === expectedA);
  assert.equal(h2.footer(), expectedA, 'a new core id list (alpha only) is reflected immediately — beta is not cached');

  // --- no file/mtime cache: editing a transcript updates the NEXT push --------
  writeFileSync(join(sessionDir, 'pi_beta.jsonl'), JSON.stringify({ message: { usage: { input: 50, output: 5, cacheRead: 0, cacheWrite: 0, reasoning: 0 } } }));
  const h3 = makeCtx('usage-session-3');
  setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { text: filler, mode: 'on', native_session_ids: ['beta'] } });
  await hooks.get('session_start')({}, h3.ctx);
  const expectedBetaEdited = `${usageSegment({ input: 50, output: 5, cacheRead: 0, cacheWrite: 0, reasoning: 0 })} (Orchestra:on)`;
  await poll(`footer = ${expectedBetaEdited}`, () => h3.footer() === expectedBetaEdited);
  assert.equal(h3.footer(), expectedBetaEdited, 'the freshly-written transcript value is read (no mtime/file cache); CH0% when no cache');

  // --- never-dispatched idle: genuine zero-usage segment, no fabricated chip-only ----
  const h5 = makeCtx('usage-session-5');
  setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { text: filler, mode: 'on' } });
  await hooks.get('session_start')({}, h5.ctx);
  const zeroSegment = usageSegment({ input: 0, output: 0, cacheRead: 0, cacheWrite: 0, reasoning: 0 });
  const expectedZero = `${zeroSegment} (Orchestra:on)`;
  await poll('restored zero-usage idle footer', () => h5.footer() === expectedZero);
  assert.equal(h5.footer(), expectedZero, 'restored v1: a never-dispatched mode-on session renders genuine zero totals beside the chip, not a bare chip');
  assert.ok(!/×/.test(h5.footer()), 'the idle footer has no running-role filler; no role runs');

  // --- retained completed idle: completed ids with NO running roles still render ----
  // the summed accumulated usage, proving the restored zero segment is never faked
  // OVER completed records (the id baseline is retained even when nothing runs).
  const hR = makeCtx('usage-session-retained');
  setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { text: 'Orchestra: no running jobs', mode: 'on', native_session_ids: ['alpha'] } });
  await hooks.get('session_start')({}, hR.ctx);
  const expectedRetained = `${usageSegment(ALPHA_SUM)} (Orchestra:on)`;
  await poll('retained completed-idle footer', () => hR.footer() === expectedRetained);
  assert.equal(hR.footer(), expectedRetained, 'completed ids while nothing runs retain their summed usage (never zero) with no role suffix');
  assert.notEqual(hR.footer(), expectedZero, 'a retained completed session is distinguishable from a never-dispatched zero session');
  assert.ok(!hR.footer().includes('no running jobs'), 'the core running-only text is never rendered into the retained footer');

  // --- mode off hides the widget ----------------------------------------------
  const h6 = makeCtx('usage-session-6');
  setScenario({ 'initial-mode': { result: { mode: 'off' } }, status: { text: filler, mode: 'off', native_session_ids: ['alpha'] } });
  await hooks.get('session_start')({}, h6.ctx);
  await poll('mode-off hides widget', () => h6.footer() === '');
  assert.equal(h6.footer(), '', 'mode off hides the footer widget entirely');

  // --- active-role suffix from core running_roles, only while roles run ------
  // Deterministic beta so the expected usage segment is independent of ordering.
  writeFileSync(join(sessionDir, 'pi_beta.jsonl'), BETA.map((o) => JSON.stringify(o)).join('\n'));
  const h7 = makeCtx('usage-session-7');
  setScenario({
    'initial-mode': { result: { mode: 'on' } },
    status: { text: filler, mode: 'on', native_session_ids: ['beta'], running_roles: { builder: 2, verifier: 1 } },
  });
  await hooks.get('session_start')({}, h7.ctx);
  const expectedRoles = `${usageSegment(BETA_SUM)} (Orchestra:on) ${roleSuffix({ builder: 2, verifier: 1 })}`;
  await poll(`footer = ${expectedRoles}`, () => h7.footer() === expectedRoles);
  assert.equal(h7.footer(), expectedRoles, 'active-role suffix is derived from running_roles counts (bold-prefix/dim-remainder), sorted, after the chip');

  // --- a mode-on push with no ids still renders the genuine zero-usage segment ---------
  const h4 = makeCtx('usage-session-4');
  setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { text: filler, mode: 'on' } });
  await hooks.get('session_start')({}, h4.ctx);
  await poll('restored zero-usage idle footer', () => h4.footer() === expectedZero);
  assert.equal(h4.footer(), expectedZero, 'a mode-on session with no ids/roles renders the genuine zero-usage segment beside the chip');

  // --- no main model: recorded transcript cost.total is the fallback ----------
  // v1 fell back to accounting.cost_usd when the main model handle was absent.
  // v2 equivalent: sum usage.cost.total from subagent transcript entries (the
  // exact same source core used to compute accounting.cost_usd in supervision.py).
  // When the main model IS present, pricing via calculateCost remains authoritative.
  const GAMMA = [
    { message: { usage: { input: 800, output: 100, cacheRead: 0, cacheWrite: 0, reasoning: 0, cost: { input: 0.016, output: 0.002, cacheRead: 0, cacheWrite: 0, total: 0.018 } } } },
    { message: { usage: { input: 200, output: 50, cacheRead: 0, cacheWrite: 0, reasoning: 0, cost: { input: 0.004, output: 0.001, cacheRead: 0, cacheWrite: 0, total: 0.005 } } } },
  ];
  writeFileSync(join(sessionDir, 'pi_gamma.jsonl'), GAMMA.map((o) => JSON.stringify(o)).join('\n'));
  // Build a context with NO model (undefined) to trigger the recorded-cost fallback.
  const noModelWidgets = [];
  const noModelCtx = {
    hasUI: true,
    model: undefined,
    sessionManager: {
      getSessionId: () => 'no-model-session',
      buildContextEntries: () => [],
      getBranch: () => [],
    },
    ui: {
      theme: { fg: (_c, t) => t, bold: (t) => t },
      setWidget: (key, content, options) => noModelWidgets.push({ key, content, options }),
      notify: () => {},
    },
  };
  const noModelFooter = () => {
    for (let i = noModelWidgets.length - 1; i >= 0; i -= 1) {
      if (noModelWidgets[i].key === 'orchestra') {
        const c = noModelWidgets[i].content;
        return c === undefined ? '' : Array.isArray(c) ? c.join('\n') : String(c);
      }
    }
    return '';
  };
  setScenario({ 'initial-mode': { result: { mode: 'on' } }, status: { text: filler, mode: 'on', native_session_ids: ['gamma'] } });
  await hooks.get('session_start')({}, noModelCtx);
  // gamma sum: input=1000, output=150, cacheRead=0, cacheWrite=0, reasoning=0, cost.total=0.023
  const gammaUsage = { input: 1000, output: 150, cacheRead: 0, cacheWrite: 0, reasoning: 0 };
  const expectedNoModel = `↑1k ↓150 R0 CH0% -$0.023 (Orchestra:on)`;
  await poll(`no-model footer = ${expectedNoModel}`, () => noModelFooter() === expectedNoModel);
  assert.equal(noModelFooter(), expectedNoModel, 'no main model -> uses recorded usage.cost.total sum from transcripts, not fabricated 0');

  // --- shutdown owner guard clears the widget and never re-adds ---------------
  const beforeClose = h3.touched();
  await hooks.get('session_shutdown')({}, h3.ctx);
  assert.equal(h3.footer(), '', 'session_shutdown clears the below-editor widget');
  await hooks.get('agent_settled')({}, h3.ctx);
  await sleep(120);
  assert.equal(h3.footer(), '', 'no stale footer re-appears after the owner context closed');
  assert.ok(beforeClose > 0, 'at least one footer render occurred before shutdown (guard exercised)');

  console.log('Pi native usage/cost footer contract passed');
} finally {
  rmSync(temp, { recursive: true, force: true });
  rmSync(sessionDir, { recursive: true, force: true });
}
