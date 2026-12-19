import assert from 'node:assert/strict';
import { readFileSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createLiveCoreHost, makeContext, text } from './helpers/pi-live-core-host.mjs';
import { loadOrchestraExtension } from './helpers/orchestra-extension-record.mjs';

// Exercise the real extension's live-view surface against the REAL Orchestra 2
// core runtime and SQLite queue: the model-callable orch_status(action='liveview',
// sessionId=...) tool action and the /orch liveview [session-id] slash command
// must both forward to the core-owned live-view operation and render the core's
// reply readably — never a local success and never a raw transport envelope. An
// omitted slash id forwards core's own default-target selection; the model tool
// keeps requiring a sessionId. This test owns its routing inputs: the ambient cmux
// caller ids and the Orchestra dispatch-child marker are cleared before anything
// loads, so there is no caller context at start and the core truthfully reports
// live view unavailable; that proves the request reached core and the outcome is
// core-owned. The scripted fake `cmux` control is installed before the first
// session starts, so a real cmux is never consulted. No cmux tab or focus is
// ever touched.

// Clear the routing inputs this test owns before the extension loads or any
// session starts. The repository suite runs inside an Orchestra dispatch child
// in a cmux terminal, so an inherited CMUX_WORKSPACE_ID/CMUX_SURFACE_ID would
// make the core truthfully report live view AVAILABLE (every "unavailable"
// expectation below would be wrong), and an inherited ORCHESTRA_DISPATCH_BUDGET
// would make the adapter register no Orchestra tools at all. The scenarios that
// need a caller inject their fake caller explicitly.
delete process.env.CMUX_WORKSPACE_ID;
delete process.env.CMUX_SURFACE_ID;
delete process.env.ORCHESTRA_DISPATCH_BUDGET;

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });

// A scripted fake `cmux` on PATH (host.temp is first on PATH) is installed here,
// before the extension loads and before any session_start, so every cmux control
// the core attempts for the whole run reaches the fake — a real cmux binary is
// never consulted. It answers only the read-only `identify` control probe, with a
// caller object matching the requested workspace/surface, and appends one line
// per invocation so the test can prove the fake answered. Any other subcommand
// exits nonzero: it is never a pass-through to a real cmux.
const cmuxCalls = join(host.temp, 'cmux-calls.log');
writeFileSync(
  join(host.temp, 'cmux'),
  `#!${process.execPath}\n`
  + 'const fs = require("node:fs");\n'
  + `fs.appendFileSync(${JSON.stringify(cmuxCalls)}, process.argv.slice(2).join(" ") + "\\n");\n`
  + 'const a = process.argv.slice(2);\n'
  + "const flag = (n) => { const i = a.indexOf(n); return i >= 0 ? a[i + 1] : ''; };\n"
  + "if (a.includes('identify')) {\n"
  + "  const w = flag('--workspace'), s = flag('--surface');\n"
  + "  process.stdout.write(JSON.stringify({ caller: { workspace_id: w, surface_id: s, pane_id: 'pane-' + s } }));\n"
  + '  process.exit(0);\n'
  + '}\n'
  + 'process.exit(2);\n',
  { mode: 0o755 },
);
const cmuxCallLog = () => { try { return readFileSync(cmuxCalls, 'utf8'); } catch { return ''; } };

const HOST = 'pi:';

const hooks = new Map();
const tools = new Map();

try {
  const { activate } = await loadOrchestraExtension({ recordRoot: repoRoot });
  const commands = new Map();
  const entries = [];
  let active = [];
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

  const statusTool = tools.get('orch_status');
  assert.ok(statusTool, 'orch_status must be registered');
  const command = commands.get('orch');
  assert.ok(command, '/orch must be registered');

  const outputs = () =>
    entries.filter((e) => e.type === 'orchestra-output').map((e) => e.data?.text ?? '').join('\n');

  // The liveview action is routed to the core-owned live-view operation, and the
  // tool declares a sessionId parameter so the model can address one session
  // (the load-time registration captured in statusTool; pi-tool-info.test.mjs
  // pins that the action enum matches core actions; the request probe below
  // proves the liveview action routes to the core).
  const props = statusTool.parameters?.properties ?? {};
  assert.ok('sessionId' in props, 'orch_status must expose a sessionId parameter for live view');

  host.trackSession(HOST + 'C1');
  const ctx1 = makeContext('C1');
  await hooks.get('session_start')({}, ctx1);
  assert.ok(active.includes('orch_status'), 'session start activates orch_status');

  // --- 0: capability-gated registration (no cmux caller in this environment) --
  // With no cmux caller context the core reports live view unavailable, so the
  // agent-facing orch_status re-registered during session_start must hide the
  // liveview action and its sessionId target help while keeping every other
  // management action. The manual /orch liveview command stays fully available
  // (sections 3-5), and a live-view action that still reaches the core is
  // answered by the core itself (sections 1-2), never by the adapter.
  const registered = tools.get('orch_status');
  assert.ok(registered, 'orch_status remains registered when live view is unavailable');
  const regProps = registered.parameters?.properties ?? {};
  const regAction = regProps.action;
  const regEnum = regAction?.enum ?? regAction?.anyOf?.[0]?.enum ?? [];
  assert.ok(!regEnum.includes('liveview'), 'liveview is hidden from the orch_status action enum when unavailable');
  assert.ok(!('sessionId' in regProps), 'sessionId target help is hidden when live view is unavailable');
  assert.ok(regEnum.includes('status') && regEnum.includes('history') && regEnum.includes('stop'),
    'the non-liveview management actions stay advertised when live view is unavailable');
  // The full-baseline registration captured before session_start still advertises
  // the action; the live registration is what the model sees after init.
  const preProps = statusTool.parameters?.properties ?? {};
  const preEnum = preProps.action?.enum ?? preProps.action?.anyOf?.[0]?.enum ?? [];
  assert.ok(preEnum.includes('liveview'), 'the load-time baseline still advertises liveview before the capability gate');

  // --- 1: the liveview tool action forwards sessionId to the core -----------
  // Exercises the core routing directly (a model cannot select a hidden action
  // from the enum, but the execute path still forwards it for defense in depth).
  const before = host.requests('liveview').length;
  const res = await statusTool.execute('t1', { action: 'liveview', sessionId: 'some-native-session' }, undefined, undefined, ctx1);
  assert.equal(host.requests('liveview').length, before + 1, 'the liveview action reaches the core live-view operation');
  const fwd = host.requests('liveview').at(-1);
  assert.equal(fwd.arguments.sessionId, 'some-native-session', 'the sessionId argument is forwarded verbatim');
  // The core refuses an id it never dispatched before anything opens, and the
  // tool surfaces that refusal (never a success). What the model must be able to
  // act on is WHICH target failed and WHY — not the phrase "live view" — so the
  // assertion checks the rejection names the forwarded target and its
  // resolution failure.
  assert.equal(res.isError, true, 'a live-view request the core refuses is a visible failure, not a success');
  const resText = text(res);
  assert.ok(resText.includes('some-native-session'),
    `the surfaced rejection identifies the target it could not resolve (got: ${resText})`);
  assert.match(resText, /matches no Orchestra job or job session/i,
    'the surfaced rejection states the resolution failure, not a generic live-view phrase');

  // --- 2: a liveview action with no sessionId is rejected by the core -------
  const noId = await statusTool.execute('t2', { action: 'liveview' }, undefined, undefined, ctx1);
  assert.equal(noId.isError, true, 'liveview requires a sessionId');
  assert.match(text(noId), /sessionId/i, 'the core names the missing sessionId');

  // The default-target marker is the native control's, so a model that invents it
  // must not reach core: the tool forwards only its documented fields, and the
  // forged action is still refused as id-less instead of selecting a default.
  const forgedBefore = host.requests('liveview').length;
  const forged = await statusTool.execute(
    't2b', { action: 'liveview', defaultTarget: true }, undefined, undefined, ctx1,
  );
  assert.equal(host.requests('liveview').length, forgedBefore + 1,
    'a liveview action with an invented marker still reaches the core operation');
  const forgedReq = host.requests('liveview').at(-1);
  assert.ok(!('defaultTarget' in forgedReq.arguments),
    `the model tool forwards no undocumented argument (got: ${JSON.stringify(forgedReq.arguments)})`);
  assert.equal(forged.isError, true, 'an invented defaultTarget cannot activate the default target');
  assert.match(text(forged), /sessionId/i, 'the forged action is still refused for a missing sessionId');

  // --- 3: /orch liveview <id> renders the core reply readably ---------------
  entries.length = 0;
  const slashBefore = host.requests('liveview').length;
  await command.handler('liveview some-native-session', ctx1);
  const slashOut = outputs();
  assert.equal(host.requests('liveview').length, slashBefore + 1, '/orch liveview forwards to the core live-view operation');
  assert.ok(slashOut.length > 0, '/orch liveview produces output');
  assert.ok(!slashOut.trimStart().startsWith('{'), '/orch liveview renders readable text, not a raw JSON envelope');
  // The rendered outcome is the core's own: it names the target it could not
  // resolve and the reason, rather than adapter wording or a local success.
  assert.ok(slashOut.includes('some-native-session'),
    `/orch liveview renders the rejection for the target it was given (got: ${slashOut})`);
  assert.ok(slashOut.includes(resText.trim()),
    `/orch liveview renders the core's own resolution failure (got: ${slashOut})`);

  // --- 4: bare /orch liveview forwards core's default-target selection -------
  // An omitted id is a core-owned default, never an adapter-side rejection: the
  // slash command forwards an id-less default-target request and renders the
  // REAL core's own outcome. This attachment has no confirmed native subagent
  // session, so core answers with that concrete reason — never a claim that
  // nothing ran — plus the explicit-id alternative: core-owned text, never
  // adapter wording, and it is reached even with no cmux caller context because
  // nothing is confirmed for this attachment.
  entries.length = 0;
  const defaultBefore = host.requests('liveview').length;
  await command.handler('liveview', ctx1);
  const defaultReqs = host.requests('liveview');
  assert.equal(defaultReqs.length, defaultBefore + 1,
    '/orch liveview with no id reaches the core operation instead of a native rejection');
  const defaultReq = defaultReqs.at(-1);
  assert.equal(defaultReq.arguments.defaultTarget, true,
    'an omitted id is forwarded as the core default-target selection');
  assert.equal(defaultReq.arguments.sessionId, undefined,
    'an omitted id is forwarded without inventing a sessionId');
  const defaultOut = outputs();
  assert.ok(defaultOut.length > 0 && !defaultOut.trimStart().startsWith('{'),
    `/orch liveview with no id renders readable core text, not a raw envelope (got: ${defaultOut})`);
  assert.match(defaultOut, /has been confirmed/i,
    'the rendered reason is core-owned: no native subagent session is confirmed for this attachment');
  assert.match(defaultOut, /session id/i,
    'the rendered reason carries the actionable alternative of an explicit id');
  // The model-facing path is unchanged: an orch_status liveview action with no
  // sessionId is still refused (section 2), because only this native control
  // sends the default-target marker.

  // --- 5: the slash command advertises liveview for first-token completion ---
  const completions = command.getArgumentCompletions('live');
  assert.ok(Array.isArray(completions) && completions.some((c) => c.value === 'liveview'),
    'liveview is offered as a /orch subcommand completion');

  // --- 6: capability transition across repeated session_starts (both directions) ---
  // The SAME extension runtime re-registers orch_status on every session_start
  // with the core-owned, capability-filtered projection carried by that session's
  // FRESH initial-mode reply, then applies the core mode to the active-tool set.
  // Live view is available only when a cmux caller context resolves (caller env
  // present AND the cmux control probe succeeds); toggling that boundary flips the
  // projection. The scripted fake cmux installed at the top of this file answers
  // the probe, so the caller boundary is the only thing a scenario toggles.
  // This proves the adapter reflects each fresh payload exactly —
  // action enum, description, and sessionId target help all MATCH the core reply,
  // not a hardcoded expectation — and that the final active-tool set is driven by
  // the core mode even after re-registration. Both directions are exercised:
  // available -> unavailable -> available. No real cmux is touched: a scripted fake
  // answers the control probe, and with no caller env the core truthfully reports
  // the capability unavailable (the path the earlier sections already pinned).

  // Toggle the cmux caller boundary the core reads at session_start.
  function setCaller(on) {
    if (on) {
      process.env.CMUX_WORKSPACE_ID = 'ws-test';
      process.env.CMUX_SURFACE_ID = 'surface-test';
    } else {
      delete process.env.CMUX_WORKSPACE_ID;
      delete process.env.CMUX_SURFACE_ID;
    }
  }

  // The most recent core->host initial-mode reply (the fresh per-session projection
  // and mode) the adapter re-registered from, read back from the transport tee.
  function latestInitialModeResult() {
    const results = host.frames()
      .filter((f) => f.dir === 'out' && f.frame.kind === 'reply'
        && f.frame.result && 'mode' in f.frame.result && 'tools' in f.frame.result)
      .map((f) => f.frame.result);
    return results.at(-1);
  }

  // Assert the LIVE registered orch_status mirrors the fresh core metadata exactly.
  function assertRegisteredMatchesFresh(label) {
    const fresh = latestInitialModeResult();
    assert.ok(fresh && fresh.tools, `${label}: a fresh initial-mode projection reached the host`);
    const live = tools.get('orch_status');
    assert.ok(live, `${label}: orch_status is re-registered`);
    const props = live.parameters?.properties ?? {};
    const action = props.action;
    const regEnum = action?.enum ?? action?.anyOf?.[0]?.enum ?? [];
    assert.deepEqual(regEnum, fresh.tools.actions,
      `${label}: the registered action enum matches the fresh core actions`);
    assert.equal(live.description, fresh.tools.status.description,
      `${label}: the registered description matches the fresh core description`);
    assert.equal('sessionId' in props, 'sessionId' in (fresh.tools.status.params ?? {}),
      `${label}: the sessionId target help is present exactly when the fresh core offers it`);
    return { fresh, live };
  }

  // --- 6a: available (caller resolves) — the projection reappears ---
  setCaller(true);
  host.trackSession(HOST + 'C2');
  await hooks.get('session_start')({}, makeContext('C2'));
  {
    const { fresh } = assertRegisteredMatchesFresh('available');
    assert.ok(fresh.tools.actions.includes('liveview'),
      'available: the fresh core metadata advertises the liveview action');
    assert.ok('sessionId' in (fresh.tools.status.params ?? {}),
      'available: the fresh core metadata advertises sessionId target help');
    assert.match(fresh.tools.status.description, /live view/i,
      'available: the fresh core description carries the live-view clause');
    assert.ok(active.includes('orch_status'), 'available + mode on: orch_status is active');
    // The available projection is reachable only through a successful control
    // probe, and the call log proves the scripted fake served it for THIS
    // scenario's scratch caller ids — no real cmux target was ever asked.
    assert.match(cmuxCallLog(), /identify --workspace ws-test --surface surface-test/,
      'available: the scripted fake cmux answered the control probe (no real cmux consulted)');
  }

  // --- 6b: unavailable (no caller) — the projection is withdrawn again ---
  setCaller(false);
  host.trackSession(HOST + 'C3');
  await hooks.get('session_start')({}, makeContext('C3'));
  {
    const { fresh } = assertRegisteredMatchesFresh('unavailable');
    assert.ok(!fresh.tools.actions.includes('liveview'),
      'unavailable: the fresh core metadata withdraws the liveview action');
    assert.ok(!('sessionId' in (fresh.tools.status.params ?? {})),
      'unavailable: the fresh core metadata withdraws sessionId target help');
    assert.ok(active.includes('orch_status'), 'unavailable + mode on: orch_status stays active for the other actions');
  }

  // --- 6c: available again, mode off — re-registered AND final set respects mode ---
  // The live-view projection reappears (available direction of the transition), yet
  // the final active-tool set is driven by the core mode applied after registration,
  // so a mode-off session leaves orch_status inactive even though it was just
  // re-registered. This is the ordering guarantee the adapter relies on.
  writeFileSync(join(host.configDir, 'config.yaml'),
    readFileSync(join(host.configDir, 'config.yaml'), 'utf8').replace(/default_mode:.*/, "default_mode: 'off'"));
  setCaller(true);
  host.trackSession(HOST + 'C4');
  await hooks.get('session_start')({}, makeContext('C4'));
  {
    const { fresh } = assertRegisteredMatchesFresh('available + mode off');
    assert.ok(fresh.tools.actions.includes('liveview'),
      'mode off still re-registers the available projection (liveview action present)');
    assert.ok('sessionId' in (fresh.tools.status.params ?? {}),
      'mode off still re-registers the available projection (sessionId present)');
    assert.equal(fresh.mode, 'off', 'mode off: the core reports mode off');
    assert.ok(!active.includes('orch_status'),
      'final active set respects mode after re-registration: orch_status is inactive while off');
  }

  console.log('Pi live-view controls passed');
} finally {
  // Leave no injected caller behind for the fixture teardown or its spawns.
  delete process.env.CMUX_WORKSPACE_ID;
  delete process.env.CMUX_SURFACE_ID;
  try { hooks.get('session_shutdown')({}, makeContext('C1')); } catch { /* best-effort */ }
  await host.teardown();
  try { rmSync(host.temp, { recursive: true, force: true }); } catch { /* already removed */ }
}
