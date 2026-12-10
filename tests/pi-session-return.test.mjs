import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { mock } from 'node:test';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';
import { createLiveCoreHost, makeContext, text } from './helpers/pi-live-core-host.mjs';

// Connected session-return consolidation, against the REAL Python core
// (real queue/SQLite, real per-run detached __run workers, real native report
// delivery) with the only controlled boundary being the fake-Pi model binary.
// Covers: an automatic verifier follow-up consolidated into ONE return with
// both answers; a later run that does not repeat earlier delivered results;
// overlapping runs that produce no premature/duplicate report; failure stays
// visible with the child's actual error; and session isolation. Delivery
// acknowledgement is host-driven: the call returning is not a receipt, an
// unacknowledged report expires as delivery not confirmed, and a replaced or
// closed attachment acknowledges nothing. The native host (fake) is the real
// delivery recipient, so a delivered report plus the persisted terminal
// end-state are both proven.

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });

function realStatus(sessionId) {
  return host.activeJobs(sessionId);
}

// Read a configured return hint straight from the controlled fixture config the
// real core loads (ORCHESTRA_CONFIG=host.configDir), so the test asserts the
// CURRENT configured guidance is forwarded verbatim instead of pinning editable
// default prose. This is core-config-to-core-outbound correlation, not a loose
// regex that would match any message.
function configuredHint(key) {
  const r = spawnSync(host.realPython, [
    '-c',
    'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))[sys.argv[2]])',
    join(host.configDir, 'prompts.yaml'),
    key,
  ], { encoding: 'utf8' });
  assert.equal(r.status, 0, `must read configured hint ${key}: ${r.stderr}`);
  return r.stdout.replace(/\n$/, '');
}

const hooks = new Map();
const tools = new Map();

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../plugins/pi/orchestra/index.ts');
  const steers = [];
  const notifications = [];

  // The fake native host. A test may take admission over (`hostAdmitsMessages`
  // false) to drive the host's own user-message events itself; otherwise the
  // host admits every message the adapter sends.
  let hostAdmitsMessages = true;
  let attachedCtx = null;

  /** Attach one native session as the host's current session. */
  async function attachSession(sessionId) {
    const ctx = makeContext(sessionId);
    attachedCtx = ctx;
    await hooks.get('session_start')({}, ctx);
    return ctx;
  }

  /** The host admitting one queued user message: the public `message_start`
   * event it emits for a message it accepted. The event carries no id or
   * source, so the only correlation key is role `user` plus exact text
   * equality with the string that was sent. */
  function admitUserMessage(body, ctx = attachedCtx, role = 'user') {
    const handler = hooks.get('message_start');
    assert.ok(handler, 'the adapter must subscribe to the public message_start event');
    return handler(
      { type: 'message_start', message: { role, content: [{ type: 'text', text: body }], timestamp: Date.now() } },
      ctx,
    );
  }

  /** Every native receipt the adapter answered for one native_request id. */
  const receiptsFor = (requestId) => host.nativeResults().filter((r) => r.id === requestId);

  // ---- delivery-observation helpers ---------------------------------------
  // A receipt is written fire-and-forget by the adapter and captured by the
  // core-connection shim, so a handler returning is never the observation:
  // positive observations poll the CAPTURED frames and negative ones get a
  // bounded quiet window first, so an absent receipt is not merely an
  // unflushed one. Nothing here depends on the adapter's internal settle delay.

  /** Real timer, captured before any controlled clock is installed. */
  const realWait = globalThis.setTimeout;
  const wait = (ms) => new Promise((resolve) => realWait(resolve, ms));

  /** Bounded quiet window before a negative observation of captured frames. */
  const quiet = (ms = 300) => wait(ms);

  /** Advance the controlled clock by `stepMs` per step, giving real I/O room to
   * land the frames it writes, until `pred` sees the captured frame. */
  async function tickUntil(pred, label, { stepMs = 100, maxSteps = 600 } = {}) {
    for (let step = 0; step < maxSteps; step += 1) {
      mock.timers.tick(stepMs);
      await wait(10);
      if (pred()) return;
    }
    throw new Error(`timed out waiting for ${label} on the controlled clock`);
  }

  /** Advance the controlled clock and real I/O by `ms` without asserting, so a
   * fire-and-forget frame can be observed as absent rather than merely late. */
  async function advanceControlledClock(ms, { stepMs = 50 } = {}) {
    for (let done = 0; done < ms; done += stepMs) {
      mock.timers.tick(stepMs);
      await wait(10);
    }
  }

  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: (t) => tools.set(t.name, t),
    registerCommand() {}, registerEntryRenderer() {},
    getActiveTools: () => [...tools.keys()],
    setActiveTools() {},
    sendUserMessage: (message) => {
      const body = String(message);
      steers.push(body);
      // The host admits the message only after the call returns, and emits its
      // event then; the call itself is not a receipt.
      if (hostAdmitsMessages && hooks.has('message_start')) {
        setTimeout(() => admitUserMessage(body), 0);
      }
    },
  });
  assert.ok(tools.has('orch_dispatch'), 'orch_dispatch tool must be registered');

  // The owning parent session is normalized to `pi:<raw>` by the adapter from
  // native session_start; durable status queries must use that bound identity.
  const S1 = 'pi:S1', S2 = 'pi:S2', S3 = 'pi:S3';
  host.trackSession(S1); host.trackSession(S2); host.trackSession(S3);
  await attachSession('S1');

  // --- journey 1: one run with an automatic verifier follow-up ----------
  host.setScenario([
    { match: 'one task', text: 'one builder answer' },
    { match: 'two task', text: 'two builder answer' },
    { match: '*', text: 'verifier: confirmed' },
  ]);
  const ack1 = await tools.get('orch_dispatch').execute('c1', { goal: 'one task', role: 'builder' }, undefined, undefined, makeContext('S1'));
  assert.equal(ack1.isError, false, `dispatch 1 ack failed: ${JSON.stringify(ack1)}`);
  const ackText1 = text(ack1);
  host.trackRun(ackText1);
  assert.match(ackText1, /builder/i, 'ack must name the role');
  assert.match(ackText1, /poll/i, 'ack must tell the orchestrator not to poll (asserted by concept so rewording is allowed)');
  assert.match(ackText1, /own(s|ed)?\b|delegat/i, 'ack must convey the subagent owns the delegated scope');
  assert.match(ackText1, /edit|independent|verify/i, 'ack must forbid parent edits or independent verification of the delegated scope');
  assert.match(ackText1, /sleep/i, 'ack must forbid sleeping, not only polling');
  assert.match(ackText1, /end (your|the) (response|turn)|your own|independent work|continue/i, 'ack must tell the orchestrator to continue independent work or end its response');

  await host.poll('consolidated S1 return', () => steers.length > 0);
  assert.equal(steers.length, 1, 'exactly one return prompt after all session jobs (builder + verifier) finish');
  const first = steers[0];
  assert.match(first, /one builder answer/, 'actual child response is delivered');
  assert.match(first, /verifier: confirmed/, 'follow-up verifier answer is delivered in the same prompt');
  const allSucceededHint = configuredHint('return_hint_all_succeeded');
  assert.ok(allSucceededHint.trim().length > 0, 'a configured all_succeeded hint exists');
  assert.ok(
    first.includes(allSucceededHint),
    'the configured all_succeeded core hint is forwarded verbatim into the native report',
  );
  assert.equal(
    first.split(allSucceededHint).length - 1,
    1,
    'the configured core hint is included exactly once (no duplicated return guidance)',
  );
  assert.doesNotMatch(first, /Jobs:/, 'redundant Jobs heading is absent');
  assert.doesNotMatch(first, /finished \(/, 'duplicate per-run summary line is absent');
  // Scope-limitation is now an owner-approved core note, present and singular:
  // the report states the runs it covers exactly once.
  assert.match(first, /Runs:/, 'the report lists the run(s) it covers');
  assert.equal(first.match(/This return /g)?.length, 1, 'exactly one scope note is included');
  // Structural separation is a core-owned property: each delivered job renders
  // as its own delimited `#N role [status] job-id` header block, so a builder ->
  // verifier chain is separable without inferring boundaries from prose.
  const stepHeaders = first.match(/^\s*#\d+ /gm) || [];
  assert.ok(
    stepHeaders.length >= 2,
    `each delivered job must render as a separately delimited header (got ${stepHeaders.length})`,
  );
  const stepBlocks = first.split(/^\s*#\d+ /m);
  const builderBlock = stepBlocks.find((b) => b.includes('one builder answer'));
  const verifierBlock = stepBlocks.find((b) => b.includes('verifier: confirmed'));
  assert.ok(builderBlock, 'builder response is delivered inside a header block');
  assert.ok(verifierBlock, 'verifier response is delivered inside a header block');
  assert.notEqual(builderBlock, verifierBlock, 'builder and verifier render in different blocks');
  assert.equal(realStatus(S1).length, 0, 'no session jobs remain running after the return');

  // --- journey 2: a later run must not repeat earlier delivered results --
  const steerCountBefore = steers.length;
  const ack2 = await tools.get('orch_dispatch').execute('c2', { goal: 'two task', role: 'builder' }, undefined, undefined, makeContext('S1'));
  assert.equal(ack2.isError, false);
  host.trackRun(text(ack2));
  await host.poll('second S1 return', () => steers.length > steerCountBefore);
  assert.equal(steers.length, steerCountBefore + 1, 'one return for the second run');
  assert.match(steers[steers.length - 1], /two builder answer/);
  assert.doesNotMatch(steers[steers.length - 1], /one builder answer/, 'earlier delivered results are not repeated');

  // --- journey 3: overlapping runs, one completing early -----------------
  // Overlap is driven by the controlled model boundary (beta answers late), not
  // a transport launch delay: alpha reaches a terminal end-state while beta is
  // still active, and only then does ONE consolidated report go out.
  // Bind the adapter's single connection to the S2 native session before
  // dispatching S2 jobs: the ownership guard only honors a tool request from
  // the session that currently owns the core connection.
  const ctx2 = await attachSession('S2');
  host.setScenario([
    { match: 'alpha task', text: 'alpha actual answer' },
    { match: 'beta task', text: 'beta actual answer', delayMs: 900 },
    { match: '*', text: 'verifier: confirmed' },
  ]);
  const s2Baseline = steers.length;
  const ackA = await tools.get('orch_dispatch').execute('c3', { goal: 'alpha task', role: 'plain' }, undefined, undefined, ctx2);
  assert.equal(ackA.isError, false, `alpha ack failed: ${JSON.stringify(ackA)}`);
  const alphaRun = host.trackRun(text(ackA));
  const ackB = await tools.get('orch_dispatch').execute('c4', { goal: 'beta task', role: 'plain' }, undefined, undefined, ctx2);
  assert.equal(ackB.isError, false, `beta ack failed: ${JSON.stringify(ackB)}`);
  const betaRun = host.trackRun(text(ackB));
  // Overlap window: beta is genuinely running while alpha has already reached a
  // terminal end-state. Read the durable queue by run id so the early-completing
  // run is proven drained WHILE a live sibling is still active. (The previous
  // `every(job.status !== 'running')` predicate was trivially true for pending
  // jobs and only became true once every job finished — i.e. after the report
  // had already fired — so it could not observe the overlap it claimed to prove.)
  await host.poll('beta running while alpha drained (overlap window)', () => {
    const jobs = realStatus(S2);
    return jobs.some((j) => j.run_id === betaRun && j.status === 'running')
      && !jobs.some((j) => j.run_id === alphaRun);
  });
  assert.equal(steers.length, s2Baseline,
    'no early wake while a live sibling run is still active');
  assert.doesNotMatch(steers.join('\n'), /alpha actual answer|beta actual answer/, 'neither answer delivered before all runs finish');

  await host.poll('consolidated S2 return', () => steers.some((s) => s.includes('alpha actual answer')));
  const s2Steer = steers.find((s) => s.includes('alpha actual answer'));
  assert.ok(s2Steer, 'one wake after both runs finish');
  assert.match(s2Steer, /beta actual answer/, 'both actual child answers in one prompt');
  assert.equal(steers.filter((s) => s === s2Steer).length, 1, 'single wake, not repeated');
  assert.doesNotMatch(s2Steer, /Jobs:/);
  assert.ok(
    s2Steer.includes(allSucceededHint),
    'the consolidated S2 report forwards the configured all_succeeded core hint verbatim',
  );
  // Separation is generic, not verifier-specific: a plain two-job chain (no
  // verifier) also renders as two separately delimited header blocks.
  const s2Headers = s2Steer.match(/^\s*#\d+ /gm) || [];
  assert.ok(s2Headers.length >= 2, 'plain two-job chain renders as delimited blocks');
  const s2Blocks = s2Steer.split(/^\s*#\d+ /m);
  const alphaBlock = s2Blocks.find((b) => b.includes('alpha actual answer'));
  const betaBlock = s2Blocks.find((b) => b.includes('beta actual answer'));
  assert.ok(alphaBlock && betaBlock && alphaBlock !== betaBlock, 'alpha and beta render in different blocks');

  // --- journey 4: other sessions are isolated; failures stay visible ----
  // Rebind the connection to the S3 native session for the isolation/failure run.
  const ctx3 = await attachSession('S3');
  host.setScenario([
    { match: 'gamma task', fail: true },
    { match: '*', text: 'verifier: confirmed' },
  ]);
  const s3Baseline = steers.length;
  const ack3 = await tools.get('orch_dispatch').execute('c5', { goal: 'gamma task', role: 'plain' }, undefined, undefined, ctx3);
  assert.equal(ack3.isError, false, 'gamma ack failed');
  host.trackRun(text(ack3));
  await host.poll('S3 failure return', () => steers.some((s) => s.includes('failed')));
  const s3Steer = steers.find((s) => s.includes('failed'));
  assert.match(s3Steer, /failed/, 'failure stays visible');
  assert.match(s3Steer, /prompt rejected: fake failure/, 'actual failure detail from the child is preserved');
  assert.match(s3Steer, /hard_failure/, 'the report classifies the rejected prompt as a hard failure');
  assert.ok(s3Steer.includes(configuredHint('return_hint_hard_failure')), 'the configured hard-failure hint is included');
  assert.doesNotMatch(s3Steer, /one builder answer|alpha actual answer/, 'other sessions are excluded');
  assert.equal(steers.length, s3Baseline + 1, 'failure delivers once');

  // --- journey 5: compaction defers delivery, then ONE consolidated report --
  // The plugin translates the native compaction lifecycle into core host events
  // (`session_before_compact` -> `compaction_start`, `session_compact` ->
  // `compaction_end`); core owns the lifecycle authority to defer a *prepared*
  // report while the native session is compacting and to release exactly one
  // consolidated report when compaction ends. The plugin interprets nothing.
  // This is the connected counterpart to the core-only unit test
  // `test_compaction_defers_then_release_delivers`: here the deferral is driven
  // by the real native event translation through the adapter, against the real
  // dispatcher workers / SQLite / native delivery, and acknowledgements are
  // honored in the attached session (later reports omit the deferred runs).
  const S4 = 'pi:S4';
  host.trackSession(S4);
  const ctx4 = await attachSession('S4');
  host.resetFrames(); // isolate journey-5 delivery frames from journeys 1-4

  // Compaction begins BEFORE the work is dispatched, so a ready/terminal report
  // can only ever be withheld by the compaction gate, never by a startup race.
  await hooks.get('session_before_compact')({}, ctx4);

  host.setScenario([
    { match: 'delta task', text: 'delta actual answer' },
    { match: 'epsilon task', text: 'epsilon actual answer' },
    { match: 'zeta task', text: 'zeta actual answer' },
    { match: '*', text: 'verifier: confirmed' },
  ]);
  const s5Baseline = steers.length;
  const ackD = await tools.get('orch_dispatch').execute('c6', { goal: 'delta task', role: 'plain' }, undefined, undefined, ctx4);
  assert.equal(ackD.isError, false, `delta ack failed: ${JSON.stringify(ackD)}`);
  const deltaRun = host.trackRun(text(ackD));
  const ackE = await tools.get('orch_dispatch').execute('c7', { goal: 'epsilon task', role: 'plain' }, undefined, undefined, ctx4);
  assert.equal(ackE.isError, false, `epsilon ack failed: ${JSON.stringify(ackE)}`);
  const epsilonRun = host.trackRun(text(ackE));

  // Real overlap: BOTH runs reach a durable completed end-state WHILE the native
  // session is still compacting (compaction_end has not been forwarded). Read the
  // durable queue by run id, never the transport, so the completed/ready overlap
  // with active compaction is proven by persisted state.
  await host.poll('delta+epsilon completed during compaction', () => {
    const seen = new Set(host.historyRuns(S4));
    return seen.has(deltaRun) && seen.has(epsilonRun);
  });
  // No native delivery/ack while compacting: core prepared the report but the
  // adapter was never asked to deliver, so nothing reached origin.
  assert.equal(
    host.nativeRequests('deliver_report').length,
    0,
    'no deliver_report native_request while the native session is compacting',
  );
  assert.equal(steers.length, s5Baseline, 'no native delivery while compacting');
  assert.doesNotMatch(steers.join('\n'), /delta actual answer|epsilon actual answer/, 'deferred answers do not reach origin while compacting');

  // Compaction ends -> core releases ONE consolidated report through the adapter.
  await hooks.get('session_compact')({}, ctx4);
  await host.poll('consolidated S4 return after compaction', () => steers.some((s) => s.includes('delta actual answer')));
  const s5Steer = steers.find((s) => s.includes('delta actual answer'));
  assert.equal(steers.length, s5Baseline + 1, 'exactly ONE consolidated report after compaction ends');
  assert.match(s5Steer, /delta actual answer/, 'the deferred delta answer reaches origin');
  assert.match(s5Steer, /epsilon actual answer/, 'the deferred epsilon answer is consolidated into the SAME report');
  assert.equal(
    host.nativeRequests('deliver_report').length,
    1,
    'compaction release emits exactly one deliver_report native_request (no premature/duplicate)',
  );

  // Acknowledgement within the attached session: a NEW later run must NOT
  // replay the compaction-deferred results. If the native receipt had not
  // advanced the reporting watermark, this report would re-include delta/epsilon.
  const ackZ = await tools.get('orch_dispatch').execute('c8', { goal: 'zeta task', role: 'plain' }, undefined, undefined, ctx4);
  assert.equal(ackZ.isError, false, `zeta ack failed: ${JSON.stringify(ackZ)}`);
  host.trackRun(text(ackZ));
  await host.poll('S4 later return after compaction', () => steers.some((s) => s.includes('zeta actual answer')));
  const zetaSteer = steers.find((s) => s.includes('zeta actual answer'));
  assert.match(zetaSteer, /zeta actual answer/, 'the later run reaches origin');
  assert.doesNotMatch(zetaSteer, /delta actual answer|epsilon actual answer/, 'compaction-deferred results acknowledged after release are never re-delivered');

  // --- journey 6: the receipt comes from the host, not from the call -------
  // A delivery request is one transaction with one final reply. `sendUserMessage`
  // returning only means the host took the message, so it must not acknowledge
  // anything; the delivery is acknowledged only when the host admits that exact
  // user message through its public `message_start` event. Admission is driven
  // by the test here so the correlation itself is what is under test.
  hostAdmitsMessages = false;
  host.resetFrames(); // isolate journey-6 delivery frames from journeys 1-5
  const s6Baseline = steers.length;
  const ackH = await tools.get('orch_dispatch').execute('c9', { goal: 'eta task', role: 'plain' }, undefined, undefined, ctx4);
  assert.equal(ackH.isError, false, `eta ack failed: ${JSON.stringify(ackH)}`);
  host.trackRun(text(ackH));
  await host.poll('S4 return with host-driven admission', () => steers.length > s6Baseline);
  const reportText = steers[steers.length - 1];
  const delivery = host.nativeRequests('deliver_report').pop();
  assert.ok(delivery, 'core issued a deliver_report native_request for the report');
  assert.equal(delivery.arguments.text, reportText, 'the delivered report is the text handed to the host');

  // The call returning is not a receipt.
  assert.equal(
    receiptsFor(delivery.id).length,
    0,
    'sendUserMessage returning does not acknowledge the delivery request',
  );

  // An unrelated user admission must not acknowledge this delivery.
  await admitUserMessage('an unrelated host message', ctx4);
  await quiet();
  assert.equal(
    receiptsFor(delivery.id).length,
    0,
    'an unrelated user message_start does not acknowledge the delivery',
  );

  // Only a USER admission counts: the same text on an assistant message is a
  // different event and must not acknowledge the delivery.
  await admitUserMessage(reportText, ctx4, 'assistant');
  await quiet();
  assert.equal(
    receiptsFor(delivery.id).length,
    0,
    'an assistant message_start carrying the report text does not acknowledge the delivery',
  );

  // The exact owning admission acknowledges the delivery, once, successfully.
  // Polled against the captured frames rather than read off the handler return.
  await admitUserMessage(reportText, ctx4);
  await host.poll('the owning admission receipt', () => receiptsFor(delivery.id).length > 0);
  assert.equal(
    receiptsFor(delivery.id).length,
    1,
    'the owning user message_start acknowledges the delivery exactly once',
  );
  assert.equal(receiptsFor(delivery.id)[0].accepted, true, 'the owning admission is a successful receipt');

  // A repeat of the same admission must not acknowledge it a second time.
  await admitUserMessage(reportText, ctx4);
  await quiet();
  assert.equal(
    receiptsFor(delivery.id).length,
    1,
    'a duplicate user message_start does not acknowledge the delivery again',
  );

  // --- journey 7: an unacknowledged pending report expires, once ----------
  // The host never admits the message, so the armed receipt can only complete
  // at the adapter's bounded deadline. A controlled clock drives that deadline
  // instead of a real wait: expiry must answer the delivery as NOT accepted
  // with a real cause, must not be acknowledged by an admission arriving late,
  // and must not resend the report (core records the rejection instead of
  // retrying, so one delivery request is the whole transaction).
  host.resetFrames();
  hostAdmitsMessages = false;
  const S5 = 'pi:S5';
  host.trackSession(S5);
  const ctx5 = await attachSession('S5');
  const s7Baseline = steers.length;
  mock.timers.enable({ apis: ['setTimeout'] });
  try {
    const ackI = await tools.get('orch_dispatch').execute('c10', { goal: 'theta task', role: 'plain' }, undefined, undefined, ctx5);
    assert.equal(ackI.isError, false, `theta ack failed: ${JSON.stringify(ackI)}`);
    host.trackRun(text(ackI));
    await tickUntil(() => steers.length > s7Baseline, 'the S5 report to reach the host');
    const expiringReport = steers[steers.length - 1];
    const expiring = host.nativeRequests('deliver_report').pop();
    assert.ok(expiring, 'core issued a deliver_report native_request for the expiring report');
    assert.equal(expiring.arguments.text, expiringReport, 'the pending delivery carries the report handed to the host');

    // Expiry answers the pending receipt as delivery not confirmed: not accepted.
    // The cause is asserted for presence, not wording, so rewording is allowed.
    await tickUntil(() => receiptsFor(expiring.id).length > 0, 'the expired delivery receipt', { stepMs: 5_000, maxSteps: 72 });
    const expiringReceipts = receiptsFor(expiring.id);
    assert.equal(expiringReceipts.length, 1, 'the deadline answers the pending delivery exactly once');
    assert.equal(expiringReceipts[0].accepted, false, 'an unadmitted report expires as delivery not confirmed, not accepted');
    assert.ok(
      typeof expiringReceipts[0].error === 'string' && expiringReceipts[0].error.trim().length > 0,
      'the expired delivery carries a real cause (presence asserted, wording free)',
    );

    // No resend: expiry alone delivers nothing further.
    assert.equal(steers.length, s7Baseline + 1, 'expiry does not resend the report to the host');
    assert.equal(host.nativeRequests('deliver_report').length, 1, 'expiry does not re-issue a deliver_report request');

    // No late ack: the admission that finally arrives completes nothing.
    await admitUserMessage(expiringReport, ctx5);
    await advanceControlledClock(1_000);
    assert.equal(
      receiptsFor(expiring.id).length,
      1,
      'a late host admission does not acknowledge an expired delivery',
    );
  } finally {
    mock.timers.reset();
  }

  // --- journey 8: a replaced or closed attachment acknowledges nothing ------
  // The pending receipt belongs to the attachment that armed it. Each phase
  // isolates its own frames: a replacement retires the armed receipt so neither
  // the retired attachment nor the replacement's own admission acknowledges it,
  // the replacement's delivery stands alone, and a shutdown connection answers
  // nothing at all.
  host.resetFrames();
  hostAdmitsMessages = false;
  const S6 = 'pi:S6';
  host.trackSession(S6);
  const ctx6 = await attachSession('S6');
  const s8Baseline = steers.length;
  const ackJ = await tools.get('orch_dispatch').execute('c11', { goal: 'iota task', role: 'plain' }, undefined, undefined, ctx6);
  assert.equal(ackJ.isError, false, `iota ack failed: ${JSON.stringify(ackJ)}`);
  host.trackRun(text(ackJ));
  await host.poll('the S6 report to reach the host', () => steers.length > s8Baseline);
  const replacedReport = steers[steers.length - 1];
  const replaced = host.nativeRequests('deliver_report').pop();
  assert.ok(replaced, 'core issued a deliver_report native_request for the armed attachment');
  assert.equal(replaced.arguments.text, replacedReport, 'the armed delivery carries the report handed to the host');

  // Replaced: a switch retires the armed receipt, then a fresh native session
  // attaches. The retired delivery is never acknowledged.
  await hooks.get('session_before_switch')({}, ctx6);
  const S7 = 'pi:S7';
  host.trackSession(S7);
  const ctx7 = await attachSession('S7');
  await admitUserMessage(replacedReport, ctx6);
  await quiet();
  assert.equal(
    receiptsFor(replaced.id).filter((r) => r.accepted === true).length,
    0,
    'a replaced attachment does not acknowledge the delivery it was armed for',
  );

  // The replacement stands alone: its own delivery, acknowledged by its own
  // admission exactly once (also proves the observation can see a receipt).
  host.resetFrames();
  const ackK = await tools.get('orch_dispatch').execute('c12', { goal: 'kappa task', role: 'plain' }, undefined, undefined, ctx7);
  assert.equal(ackK.isError, false, `kappa ack failed: ${JSON.stringify(ackK)}`);
  host.trackRun(text(ackK));
  await host.poll('the S7 report to reach the host', () => steers.length > s8Baseline + 1);
  const replacementReport = steers[steers.length - 1];
  const replacement = host.nativeRequests('deliver_report').pop();
  assert.ok(replacement, 'core issued a deliver_report native_request for the replacement session');
  await admitUserMessage(replacementReport, ctx7);
  await host.poll('the replacement receipt', () => receiptsFor(replacement.id).length > 0);
  assert.equal(receiptsFor(replacement.id).length, 1, 'the replacement delivery acknowledges exactly once');
  assert.equal(receiptsFor(replacement.id)[0].accepted, true, 'the replacement admission is a successful receipt');

  // Closed: shutting the session down leaves no attachment able to answer, so
  // the armed report is not acknowledged by the admission that follows.
  host.resetFrames();
  const ackL = await tools.get('orch_dispatch').execute('c13', { goal: 'lambda task', role: 'plain' }, undefined, undefined, ctx7);
  assert.equal(ackL.isError, false, `lambda ack failed: ${JSON.stringify(ackL)}`);
  host.trackRun(text(ackL));
  await host.poll('the closed-session report to reach the host', () => steers.length > s8Baseline + 2);
  const closedReport = steers[steers.length - 1];
  const closed = host.nativeRequests('deliver_report').pop();
  assert.ok(closed, 'core issued a deliver_report native_request before the session closed');
  await hooks.get('session_shutdown')({}, ctx7);
  await admitUserMessage(closedReport, ctx7);
  await quiet();
  assert.equal(
    receiptsFor(closed.id).filter((r) => r.accepted === true).length,
    0,
    'a closed attachment does not acknowledge its armed delivery',
  );
  hostAdmitsMessages = true;

  // Success proof: every dispatched run reached a persisted terminal end-state.
  await host.waitForCompletedEndState();

  console.log('Pi session-return consolidation passed');
} finally {
  // Shut the core CONNECTION down first (session_shutdown: signals session_end
  // and closes the persistent connection), then stop only this test's own
  // still-active runs. Independent workers are never killed by the shutdown.
  try { hooks.get('session_shutdown')({}, makeContext('S1')); } catch { /* best-effort */ }
  await host.teardown();
  try { rmSync(host.temp, { recursive: true, force: true }); } catch { /* already removed */ }
}
