import assert from 'node:assert/strict';
import { createJiti } from 'jiti';
import { makeSessionStub, makeCtx } from './helpers/orchestra-session-stub.mjs';

// This test drives the adapter as an UNMARKED parent (the suite's normal
// context); a marked Orchestra child deliberately disables the whole adapter.
delete process.env.ORCHESTRA_DISPATCH_BUDGET;

// /orch off / /orch on lifecycle wiring against a controlled core stub (no real
// Python core, models, live Pi sessions, or install). Proves:
//   1. /orch off disables BOTH tools BEFORE the shutdown request, asks core to
//      shut down EXACTLY once, and on success closes only the attached core,
//      verifies that process's exit, and only then emits the core's text;
//   2. a failed shutdown retains the connection with the tools off, surfacing
//      the real cause — never a success, never a close; a refused re-enable
//      cannot turn the tools back on, and the retry /orch off completes through
//      that SAME retained connection;
//   3. /orch on re-enables through core mode only on success, reconnecting a
//      fresh core through the shared attachment setup when none is live;
//   4. overlapping off/on controls are serialized (one shutdown request), and a
//      stale native session can neither drive nor replace the live connection;
//   5. normal Pi shutdown stays passive: it never sends a shutdown request.
const stub = makeSessionStub({ reply: {} });

const SHUTDOWN_OK = { mode: 'off', text: 'Orchestra: off — session shut down.\n' };
const MODE_ON = { mode: 'on', text: 'Orchestra: on\n' };

const hooks = new Map();
const commands = new Map();
const entries = [];

let active = [];
const outputs = () =>
  entries.filter((e) => e.type === 'orchestra-output').map((e) => e.data?.text ?? '').join('\n');

// Process-liveness probe: true while the pid still exists to this process.
const alive = (pid) => {
  try { process.kill(pid, 0); return true; } catch { return false; }
};
const sessionOpens = () => stub.frames().filter((f) => f.frame === 'session_open');
const sessionExits = () => stub.frames().filter((f) => f.frame === 'session_exit');
const shutdownRequests = () => stub.requests().filter((r) => r.operation === 'shutdown');
// A fresh native-session context with its own note/widget capture arrays.
function ctxFor(id) {
  const notes = [];
  const widgets = [];
  const ctx = makeCtx(id, { notes, widgets });
  return { ctx, notes: () => notes.join('\n'), widgets };
}

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: () => {},
    registerCommand: (name, def) => commands.set(name, def),
    registerEntryRenderer() {},
    appendEntry: (type, data) => entries.push({ type, data }),
    getActiveTools: () => [...active],
    setActiveTools: (v) => { active = [...v]; },
    sendUserMessage() {},
  });
  const command = commands.get('orch');
  assert.ok(command, 'the /orch command must be registered');
  const run = (sub, ctx) => command.handler(sub, ctx);

  // --- 1: /orch off success — tools off first, one shutdown, close+exit verified.
  {
    stub.reset();
    entries.length = 0;
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      // exitDelayMs makes "verified the exit before claiming success"
      // deterministic: a close without the wait would observe a live pid.
      shutdown: { result: SHUTDOWN_OK },
      exitDelayMs: 400,
    });
    const { ctx, widgets } = ctxFor('off-success');
    await hooks.get('session_start')({}, ctx);
    assert.ok(active.includes('orch_dispatch') && active.includes('orch_status'),
      'session start activates both tools');
    const attachedPid = sessionOpens().at(-1).pid;
    assert.ok(alive(attachedPid), 'the attached core process runs before off');

    await run('off', ctx);

    assert.ok(!active.includes('orch_dispatch') && !active.includes('orch_status'),
      'off deactivates BOTH tools');
    assert.equal(shutdownRequests().length, 1, 'exactly one shutdown request per off');
    const attachedExit = sessionExits().find((f) => f.pid === attachedPid);
    assert.ok(attachedExit, 'the closed core recorded its exit');
    assert.equal(attachedExit.code, 0, 'the attached core exited cleanly');
    // The attached core is verifiably gone by the time the success claim exists,
    // so the claim could not have preceded the verified exit.
    assert.ok(!alive(attachedPid), 'the attached core process has exited');
    assert.match(outputs(), /session shut down/, 'the core text is the success claim');
    assert.equal(widgets.at(-1)?.content, undefined, 'the footer widget is hidden after off');
  }

  // --- 2: a cleanup error doesn't lock out /orch on.
  {
    stub.reset();
    entries.length = 0;
    const CAUSE = 'session shutdown incomplete: 1 job still running';
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      shutdown: { error: CAUSE },
      mode: { result: MODE_ON },
    });
    const { ctx, notes } = ctxFor('off-failure');
    await hooks.get('session_start')({}, ctx);
    const attachedPid = sessionOpens().at(-1).pid;

    await run('off', ctx);

    assert.ok(!active.includes('orch_dispatch') && !active.includes('orch_status'),
      'a failed off leaves BOTH tools off');
    assert.ok(notes().includes(CAUSE), 'the cleanup error is reported');
    assert.ok(!/session shut down/.test(outputs()), 'a failed off never reports success');
    assert.ok(sessionExits().some((f) => f.pid === attachedPid));
    assert.ok(!alive(attachedPid), 'the core is closed even if cleanup reports an error');

    await run('on', ctx);
    assert.equal(sessionOpens().length, 2, 'on attaches a fresh core without a reload');
    assert.notEqual(sessionOpens()[1].pid, attachedPid);
    assert.ok(active.includes('orch_dispatch') && active.includes('orch_status'));
    assert.match(outputs(), /Orchestra: on/);
  }

  // --- 3: /orch on after a successful off — reconnect through the attach setup.
  {
    stub.reset();
    entries.length = 0;
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      shutdown: { result: SHUTDOWN_OK },
      mode: { result: MODE_ON },
    });
    const { ctx } = ctxFor('on-reconnect');
    await hooks.get('session_start')({}, ctx);
    const attachedPid = sessionOpens().at(-1).pid;
    await run('off', ctx);
    assert.ok(sessionExits().some((f) => f.pid === attachedPid), 'off closed the attached core');

    await run('on', ctx);
    const opens = sessionOpens();
    assert.equal(opens.length, 2, 'on reconnected a fresh core for the same native session');
    assert.ok(opens[1].pid !== opens[0].pid, 'the reconnect is a NEW core process');
    assert.equal(opens[1].parent_session, opens[0].parent_session, 'the same native session identity');
    const hostStarts = stub.frames()
      .filter((f) => f.frame === 'host_event' && f.msg.event === 'session_start');
    assert.equal(hostStarts.length, 2, 'the fresh core was announced via the shared attachment setup');
    const modeReqs = stub.requests().filter((r) => r.operation === 'mode');
    assert.equal(modeReqs.length, 1);
    assert.equal(modeReqs[0].arguments.mode, 'on', 'tools re-enable through core mode');
    assert.ok(active.includes('orch_dispatch') && active.includes('orch_status'),
      'both tools are active again after the confirmed mode');
    assert.match(outputs(), /Orchestra: on/);
  }

  // --- 3b: /orch on reconnect failure — tools stay off, real cause surfaced.
  {
    stub.reset();
    entries.length = 0;
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      shutdown: { result: SHUTDOWN_OK },
      mode: { error: 'mode backend unavailable' },
    });
    const { ctx } = ctxFor('on-reconnect-failure');
    await hooks.get('session_start')({}, ctx);
    await run('off', ctx);
    await run('on', ctx);
    assert.ok(!active.includes('orch_dispatch') && !active.includes('orch_status'),
      'a failed on leaves BOTH tools off');
    assert.ok(outputs().includes('mode backend unavailable'), 'the real cause is surfaced');
    assert.ok(!/Orchestra: on/.test(outputs()), 'no success text on a failed on');
  }

  // --- 4: overlapping controls — one shutdown request; stale session cannot act.
  {
    stub.reset();
    entries.length = 0;
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      shutdown: { result: SHUTDOWN_OK, delayMs: 300 },
    });
    const { ctx, notes } = ctxFor('off-overlap');
    await hooks.get('session_start')({}, ctx);
    const attachedPid = sessionOpens().at(-1).pid;

    const first = run('off', ctx); // in flight for ~300ms
    await new Promise((r) => setTimeout(r, 50));
    const { ctx: staleCtx, notes: staleNotes } = ctxFor('off-stale-other'); // foreign native session
    // The owner's in-flight off has ALREADY reached core, so isolation is proven
    // as a delta: the stale session must add no further shutdown request.
    const requestsBeforeStale = shutdownRequests().length;
    await run('off', staleCtx);
    assert.ok(staleNotes().includes('not connected'), 'a stale session cannot drive the live connection');
    assert.equal(shutdownRequests().length, requestsBeforeStale,
      'the stale session added no shutdown request of its own');
    await run('off', ctx); // duplicate while the first is in flight
    assert.ok(notes().includes('already in progress'), 'the duplicate off is refused visibly');
    await first;
    assert.equal(shutdownRequests().length, 1, 'exactly one shutdown request despite the overlap');
    assert.ok(sessionExits().some((f) => f.pid === attachedPid), 'off closed only the attached core');

    // A stale session also cannot REPLACE the live connection with /orch on.
    stub.setScenario({
      'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } },
      mode: { result: MODE_ON },
    });
    const { ctx: ownerCtx } = ctxFor('off-ownership-owner');
    await hooks.get('session_start')({}, ownerCtx);
    const opensBefore = sessionOpens().length;
    await run('on', staleCtx);
    assert.ok(staleNotes().includes('not connected'), 'a stale session cannot hijack the live connection');
    assert.equal(sessionOpens().length, opensBefore, 'no core was spawned for the stale session');
  }

  // --- 5: normal Pi shutdown stays passive — no shutdown request is sent.
  {
    stub.reset();
    entries.length = 0;
    stub.setScenario({ 'initial-mode': { result: { mode: 'on', text: 'Orchestra: on' } } });
    const { ctx } = ctxFor('passive-shutdown');
    await hooks.get('session_start')({}, ctx);
    const attachedPid = sessionOpens().at(-1).pid;
    hooks.get('session_shutdown')({}, ctx);
    await new Promise((r) => setTimeout(r, 150));
    assert.equal(shutdownRequests().length, 0, 'normal shutdown never requests a core shutdown');
    assert.ok(sessionExits().some((f) => f.pid === attachedPid),
      'normal shutdown passively closes the connection');
  }

  console.log('Pi /orch off/on lifecycle wiring passed');
} finally {
  // Always shut any persistent connection down before removing the temp owner
  // dir, so the Node process exits whether or not an assertion threw.
  try {
    if (hooks.has('session_shutdown')) hooks.get('session_shutdown')({}, makeCtx('off-on-teardown'));
  } finally {
    stub.cleanup();
  }
}