import assert from 'node:assert/strict';
import { existsSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';
import { createLiveCoreHost, makeContext, text } from './helpers/pi-live-core-host.mjs';

// ACTUAL core<->footer LIFETIME visibility against the REAL Python core (real
// queue/SQLite, real detached __run worker, real transport frames). Only the
// model (fake-Pi) and the native Pi transcripts are controlled boundaries. This
// is the counterpart to the controlled session-stub display test
// (pi-footer.test.mjs): the stub proves the adapter's display/transport contract
// (including bold/dim role styling), but it CANNOT prove core timing — this file
// does.
//
// Owner-approved RESTORED v1 footer contract (mirrors pi-footer.test.mjs). The
// footer widget is composed by the adapter from the SEMANTIC core status-frame
// fields — `mode` (on/off), `running_roles` (role -> positive running count),
// and `native_session_ids` (opaque native worker session ids whose live Pi
// transcripts the adapter re-reads for usage) — NEVER by parsing the core
// running-only `text`. The core running-only meter text ("... no running jobs",
// "running builder×1") is kept on the frame and is the owner-approved literal,
// but it is no longer rendered in the widget.
//
// What this connected journey proves from REAL core pushes:
//   - session attach: the idle widget is the genuine zero-usage segment + mode
//     chip (restored v1 always renders usage; no meter text, no filler); the
//     frame still carries the exact owner-approved old footer text
//     "Orchestra: no running jobs";
//   - builder running: the active-role suffix is rendered with the core-styled
//     case transform (count-sized uppercase prefix, lowercase remainder) driven
//     by core `running_roles`, alongside the `(Orchestra:on)` chip; durable queue
//     confirms builder running / auto_verify verifier pending;
//   - verifier running: the suffix names verifier and NOT the completed builder
//     (terminal excluded) — the observable equivalent of the old "completed
//     builder absent from the running meter";
//   - idle (progress-bridge driven, within the 10s backstop): the widget retains
//     GENUINE cumulative COMPLETED SUBAGENT transcript usage (nonzero, summed
//     across both finished Pi subagents — never a fake zero, never the parent
//     session's usage), plus the mode chip and NO idle filler;
//   - /orch off (a real core shutdown that closes the connection, so no further
//     status frame is ever pushed) hides the widget entirely; /orch on
//     reconnects and its fresh mode-on frame restores chip + retained usage;
//   - a same-session REATTACH keeps the completed run as the baseline yet its
//     finished SUBAGENT usage still renders — baseline suppresses report replay,
//     it must never erase accounting (no extra model execution added);
//   - exactly one native report delivery and one accepted steer; run reaches a
//     persisted completed end-state.
//
// Progress bridge: __run passes lifecycle transitions through an inherited
// notification pipe to the connection observer, which calls request_evaluation()
// on the SAME shared evaluator; every evaluate() emits one status frame. No
// adapter-side timer derives status.

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });
const S = 'pi:footer-live';
host.trackSession(S);

const hooks = new Map();
const tools = new Map();
const commands = new Map();
const steers = [];

function statusFrames() {
  return host.frames()
    .filter((f) => f.dir === 'out' && f.frame && f.frame.kind === 'status')
    .map((f) => f.frame);
}
const lastFrame = () => { const f = statusFrames(); return f[f.length - 1]; };
const lastStatusText = () => { const f = lastFrame(); return f && f.text; };

// All native worker session ids core has named in any status frame so far.
function observedNativeIds() {
  const ids = new Set();
  for (const f of statusFrames()) for (const id of f.native_session_ids ?? []) ids.add(id);
  return [...ids];
}

// Write a controlled native Pi transcript for one worker session id, so the
// adapter's readWorkerUsage sees genuine token usage for that subagent. The file
// name encodes the id as `<prefix>_<id>.jsonl` (the adapter splits on the first
// underscore to recover the id). Usage is the controlled native-transcript
// boundary; the live read/aggregation and id->usage mapping are the real code.
function writeWorkerUsage(sessionRoot, id, usage) {
  writeFileSync(
    join(sessionRoot, `worker_${id}.jsonl`),
    JSON.stringify({ message: { usage } }) + '\n',
  );
}

// The restored v1 active-role suffix under a pass-through theme (bold/dim
// stripped to case only): roles sorted, first min(count,len) chars UPPERCASED,
// remainder lowercased, space-joined. Mirrors renderRoleSuffix in index.ts.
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

// Controlled cumulative SUBAGENT usage. The two finished Pi subagents carry
// distinct usage; the idle footer must show their SUM (cumulative), not either
// alone and never zero. Distinct per-file values also prove real summation:
//   input 1000+500=1500 -> "1.5k"; output 100+100=200; reasoning 0 -> "0";
//   cacheRead 0+4000, cacheWrite 0+1000 -> cacheHit round(4000/5000*100)=80% ;
//   no native model handle in this fixture -> cost "-$0.000".
const SUBAGENT_USAGE = [
  { input: 1000, output: 100, cacheRead: 0, cacheWrite: 0, reasoning: 0 },
  { input: 500, output: 100, cacheRead: 4000, cacheWrite: 1000, reasoning: 0 },
];
// A decoy transcript whose id core never names (the parent/foreign session):
// input 1_000_000 would render "1M" if wrongly included. Its presence proves the
// widget counts ONLY core-supplied SUBAGENT ids, never the parent session.
const DECOY_USAGE = { input: 1000000, output: 1000000, cacheRead: 0, cacheWrite: 0, reasoning: 0 };
const IDLE_USAGE_FOOTER = '↑1.5k ↓200 R0 CH80% -$0.000 (Orchestra:on)';
// Restored v1: a never-dispatched session renders the GENUINE zero-usage segment
// beside the chip (no priced model handle here -> "-$0.000"), never a bare chip.
const IDLE_ZERO_FOOTER = '↑0 ↓0 R0 CH0% -$0.000 (Orchestra:on)';

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: (t) => tools.set(t.name, t),
    registerCommand: (name, def) => commands.set(name, def),
    registerEntryRenderer() {}, appendEntry() {},
    getActiveTools: () => [...tools.keys()],
    setActiveTools() {},
    sendUserMessage: (m) => steers.push(String(m)),
  });
  assert.ok(tools.has('orch_dispatch'), 'orch_dispatch must be registered');
  assert.ok(commands.has('orch'), 'the /orch command must be registered');

  const sessionRoot = process.env.PI_CODING_AGENT_SESSION_DIR;
  assert.ok(sessionRoot && existsSync(sessionRoot), 'the live host must export a Pi session dir');

  // The parent/foreign decoy transcript is placed up front so it is present for
  // every footer render: the widget must never fold its usage in.
  writeWorkerUsage(sessionRoot, 'parent-decoy-session', DECOY_USAGE);

  const footers = [];
  const liveCtx = makeContext('footer-live', { footers });
  const lastFooter = () => footers[footers.length - 1] ?? '';

  // --- session attach: idle widget shows the genuine zero-usage segment, no meter/filler --
  await hooks.get('session_start')({}, liveCtx);
  await host.poll('initial idle status pushed by the real core',
    () => statusFrames().some((f) => f.mode === 'on'));
  await host.poll('idle widget rendered with the zero-usage segment',
    () => lastFooter() === IDLE_ZERO_FOOTER);
  assert.equal(lastFooter(), IDLE_ZERO_FOOTER,
    'restored v1: the never-dispatched idle widget is the genuine zero-usage segment + mode chip — the running-only meter text is never rendered');
  assert.equal(lastStatusText(), 'Orchestra: no running jobs',
    'the frame still carries the exact owner-approved running-only footer literal (kept on the frame)');
  assert.ok(!/no running jobs|running|idle|waiting/i.test(lastFooter()),
    'the idle widget carries no idle filler and no core meter text');

  // --- progress bridge: builder→verifier→idle, observed without any wake ------
  host.setScenario([
    { match: 'build the meter', text: 'builder done', delayMs: 2000 },
    { match: 'Verify', text: 'verifier confirmed', delayMs: 1000 },
    { match: '*', text: 'live core answer' },
  ]);
  const t0 = Date.now();
  const ack = await tools.get('orch_dispatch').execute('c1',
    { goal: 'build the meter', role: 'builder' }, undefined, undefined, liveCtx);
  assert.equal(ack.isError, false, `dispatch ack failed: ${JSON.stringify(ack)}`);
  const runId = host.trackRun(text(ack));
  assert.ok(runId, 'dispatch acknowledgement contains a trackable run id');

  // ---- builder running (progress bridge, NO agent_start wake) ----------------
  await host.poll('builder running status pushed via progress bridge',
    () => statusFrames().some((f) => (f.running_roles ?? {}).builder > 0), 8000);
  const tBuilderRunning = Date.now();

  // Durable queue confirms builder genuinely running at this observation.
  const activeAtBuilder = host.activeJobs(S);
  assert.ok(activeAtBuilder.some((j) => j.role === 'builder' && j.status === 'running'),
    'builder job is running in the durable queue when the builder-running frame was observed');
  assert.ok(activeAtBuilder.some((j) => j.role === 'verifier' && j.status === 'pending'),
    'auto_verify verifier is pending in the durable queue while builder runs');

  const builderFrame = statusFrames().find((f) => (f.running_roles ?? {}).builder > 0);
  assert.ok(builderFrame, 'builder-running status is a genuine core push with running_roles');
  assert.equal(builderFrame.mode, 'on', 'the builder-running frame reports semantic mode on');
  assert.ok(!('verifier' in (builderFrame.running_roles ?? {})),
    'a pending verifier never appears in running_roles (only running roles are reported)');
  // The active-role suffix is the core-styled case transform (count=1 -> "B"
  // uppercased, remainder lowercased), driven by core running_roles — an
  // observable equivalent of the old "running builder" meter, now rendered as a
  // styled role suffix instead of meter text. (bold vs dim split is covered by
  // pi-footer.test.mjs; the live fixture uses a pass-through theme.)
  await host.poll('active-role suffix rendered for builder',
    () => lastFooter().includes(roleSuffix({ builder: builderFrame.running_roles.builder })));
  assert.ok(lastFooter().includes('(Orchestra:on)'), 'builder-running widget keeps the mode chip');
  assert.ok(!/running builder|builder×|no running jobs/i.test(lastFooter()),
    'the core running-only meter text is not rendered; only the styled role suffix is');

  // ---- verifier running (completed builder must drop out) --------------------
  const idxAfterBuilder = statusFrames().findIndex((f) => (f.running_roles ?? {}).builder > 0);
  await host.poll('verifier running status pushed via progress bridge',
    () => statusFrames().slice(idxAfterBuilder + 1).some((f) => (f.running_roles ?? {}).verifier > 0), 8000);
  const tVerifierRunning = Date.now();

  // Both subagent ids are now known (completed builder is included alongside the
  // running verifier). Write their controlled transcripts BEFORE the idle push so
  // the idle footer reads genuine cumulative SUBAGENT usage on its first render.
  const subagentIds = observedNativeIds();
  assert.ok(subagentIds.length >= 1, 'core names at least one native worker session id by now');
  subagentIds.forEach((id, i) => writeWorkerUsage(sessionRoot, id, SUBAGENT_USAGE[i % SUBAGENT_USAGE.length]));

  const activeAtVerifier = host.activeJobs(S);
  assert.ok(activeAtVerifier.some((j) => j.role === 'verifier' && j.status === 'running'),
    'verifier job is running in the durable queue when the verifier-running frame was observed');
  assert.ok(!activeAtVerifier.some((j) => j.role === 'builder' && j.status === 'running'),
    'builder is no longer running in the durable queue during verifier');

  const verifierFrame = statusFrames().slice(idxAfterBuilder + 1).find((f) => (f.running_roles ?? {}).verifier > 0);
  assert.ok(verifierFrame, 'verifier-running status is a distinct core push');
  assert.ok(!('builder' in (verifierFrame.running_roles ?? {})),
    'the completed builder is excluded from verifier running_roles');
  await host.poll('verifier role suffix rendered without builder',
    () => lastFooter().includes(roleSuffix({ verifier: verifierFrame.running_roles.verifier })));
  assert.ok(!/Builder/i.test(lastFooter()),
    'the completed builder is absent from the active-role suffix during verifier');

  // ---- still active overall during verifier (no delivery yet) ----------------
  assert.equal(host.nativeRequests('deliver_report').length, 0,
    'no report delivery request during verifier phase — run is still active');

  // ---- idle: cumulative completed SUBAGENT usage retained (progress bridge) ---
  // Defensive re-write (idempotent) so both subagent transcripts exist before the
  // progress-bridge idle push renders them.
  for (const [i, id] of observedNativeIds().entries()) {
    writeWorkerUsage(sessionRoot, id, SUBAGENT_USAGE[i % SUBAGENT_USAGE.length]);
  }
  const idxAfterVerifier = statusFrames().findIndex((f) => (f.running_roles ?? {}).verifier > 0);
  await host.poll('idle status pushed after verifier via progress bridge',
    () => statusFrames().slice(idxAfterVerifier + 1).some((f) => Object.keys(f.running_roles ?? {}).length === 0),
    8000);
  const tIdle = Date.now();

  // The idle widget retains the genuine cumulative SUBAGENT usage + chip, with no
  // filler. Exact-equality proves summation across both finished subagents
  // (1.5k/200/CH80%) AND parent exclusion (the decoy "1M" is never folded in).
  await host.poll('idle widget shows cumulative subagent usage + chip',
    () => lastFooter() === IDLE_USAGE_FOOTER);
  assert.equal(lastFooter(), IDLE_USAGE_FOOTER,
    'idle retains genuine cumulative completed SUBAGENT transcript usage (nonzero, summed) beside the mode chip');
  assert.ok(!/1M|999M|no running jobs|running|idle|waiting/i.test(lastFooter()),
    'the idle widget is not a fake zero, never folds in the parent session, and has no idle filler');
  assert.equal(lastStatusText(), 'Orchestra: no running jobs',
    'the idle frame still carries the exact owner-approved running-only footer literal on the frame');
  // Both completed subagent ids remain named so finished usage keeps rendering.
  const idleIds = new Set(lastFrame().native_session_ids ?? []);
  assert.ok(subagentIds.every((id) => idleIds.has(id)),
    'completed subagent native ids persist at idle so finished usage keeps rendering');

  // Active jobs drained.
  assert.equal(host.activeJobs(S).length, 0,
    'no active jobs remain in the durable queue at idle');

  // ---- timing: all transitions observed well before the 10s backstop ----------
  const totalMs = tIdle - t0;
  assert.ok(totalMs < 10000,
    `builder→verifier→idle lifecycle completed in ${totalMs}ms, well under the 10s backstop`);
  void tBuilderRunning; void tVerifierRunning;

  // ---- exactly one native report delivery with real content -------------------
  await host.poll('report delivery requested via native round-trip',
    () => host.nativeRequests('deliver_report').length >= 1, 10000);
  const deliverReqs = host.nativeRequests('deliver_report');
  assert.equal(deliverReqs.length, 1, 'exactly one deliver_report native_request — no duplicate delivery');
  const reportText = deliverReqs[0].arguments?.text;
  assert.ok(typeof reportText === 'string' && reportText.length > 20,
    'the delivered report carries real assembled content, not a stub');

  await host.poll('report steer received', () => steers.length >= 1, 5000);
  assert.equal(steers.length, 1, 'exactly one native receipt (steer) — the report was accepted once');
  assert.ok(steers[0].length > 20, 'the steer carries the real report body, not a unit stub');

  // ---- /orch off hides the widget entirely ------------------------------------
  // A real core SHUTDOWN closes the connection instead of pushing a status frame,
  // so the frame count is snapshotted here: the mode-on wait below then has to
  // see a genuinely NEW frame from the reconnect, never the last idle one.
  const framesBeforeOff = statusFrames().length;
  await commands.get('orch').handler('off', liveCtx);
  await host.poll('mode-off hides the widget', () => lastFooter() === '');
  assert.equal(lastFooter(), '',
    'a real core shutdown hides the below-editor widget entirely');

  // ---- mode on reconnects and restores the chip + retained subagent usage -----
  await commands.get('orch').handler('on', liveCtx);
  await host.poll('reconnected core pushes a fresh mode-on status frame',
    () => statusFrames().slice(framesBeforeOff).some((f) => f.mode === 'on'));
  await host.poll('mode-on restores chip + retained usage', () => lastFooter() === IDLE_USAGE_FOOTER);
  assert.ok(lastFooter().includes('(Orchestra:on)'), 'mode-on re-renders the mode chip');

  // ---- reattach: baseline run still yields its finished SUBAGENT usage --------
  // A fresh connection to the SAME session adopts the completed run as the
  // attachment baseline. Baseline suppresses report replay only — it must never
  // erase accounting, so the baseline run's native id still renders usage.
  const footersReattach = [];
  const reattachCtx = makeContext('footer-live', { footers: footersReattach });
  await hooks.get('session_start')({}, reattachCtx); // same session id → baseline adopts the run
  await host.poll('reattach status pushed with mode on',
    () => statusFrames().some((f) => f.mode === 'on'));
  const reattachFooter = () => footersReattach[footersReattach.length - 1] ?? '';
  await host.poll('reattached baseline run still renders finished usage',
    () => reattachFooter() === IDLE_USAGE_FOOTER);
  assert.ok(subagentIds.every((id) => new Set(lastFrame().native_session_ids ?? []).has(id)),
    'the baseline run still yields its native ids (baseline never erases accounting)');

  // ---- run reaches persisted terminal end-state -------------------------------
  await host.waitForCompletedEndState(15000);

  console.log('Pi live-core footer lifetime visibility passed');
} finally {
  if (hooks.has('session_shutdown')) hooks.get('session_shutdown')({}, makeContext('footer-live'));
  await host.teardown();
}
