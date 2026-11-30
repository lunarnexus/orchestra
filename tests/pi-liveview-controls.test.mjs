import assert from 'node:assert/strict';
import { rmSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';
import { createLiveCoreHost, makeContext, text } from './helpers/pi-live-core-host.mjs';

// Exercise the real extension's live-view surface against the REAL Orchestra 2
// core runtime and SQLite queue: the model-callable orch_status(action='liveview',
// sessionId=...) tool action and the /orch liveview <session-id> slash command
// must both forward to the core-owned live-view operation and render the core's
// reply (or a native usage warning) readably — never a local success and never a
// raw transport envelope. No cmux caller context exists in the controlled test
// environment, so the core truthfully reports live view unavailable; that proves
// the request reached core and the outcome is core-owned. No cmux tab or focus is
// ever touched.

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });

const HOST = 'pi:';

const hooks = new Map();
const tools = new Map();

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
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

  // The liveview action is exposed through the core-owned action enum, and the
  // tool declares a sessionId parameter so the model can address one session.
  // (pi-tool-info.test.mjs already pins that the action enum matches core actions;
  // here the request probe below proves the liveview action routes to the core.)
  const props = statusTool.parameters?.properties ?? {};
  assert.ok('sessionId' in props, 'orch_status must expose a sessionId parameter for live view');

  host.trackSession(HOST + 'C1');
  const ctx1 = makeContext('C1');
  await hooks.get('session_start')({}, ctx1);
  assert.ok(active.includes('orch_status'), 'session start activates orch_status');

  // --- 1: the liveview tool action forwards sessionId to the core -----------
  const before = host.requests('liveview').length;
  const res = await statusTool.execute('t1', { action: 'liveview', sessionId: 'some-native-session' }, undefined, undefined, ctx1);
  assert.equal(host.requests('liveview').length, before + 1, 'the liveview action reaches the core live-view operation');
  const fwd = host.requests('liveview').at(-1);
  assert.equal(fwd.arguments.sessionId, 'some-native-session', 'the sessionId argument is forwarded verbatim');
  // With no cmux caller context the core truthfully refuses; the tool surfaces a
  // core error (never a success) naming live view.
  assert.equal(res.isError, true, 'live view without a cmux caller context is a visible failure, not a success');
  assert.match(text(res), /live view/i, 'the core live-view reason is surfaced to the model');

  // --- 2: a liveview action with no sessionId is rejected by the core -------
  const noId = await statusTool.execute('t2', { action: 'liveview' }, undefined, undefined, ctx1);
  assert.equal(noId.isError, true, 'liveview requires a sessionId');
  assert.match(text(noId), /sessionId/i, 'the core names the missing sessionId');

  // --- 3: /orch liveview <id> renders the core reply readably ---------------
  entries.length = 0;
  const slashBefore = host.requests('liveview').length;
  await command.handler('liveview some-native-session', ctx1);
  const slashOut = outputs();
  assert.equal(host.requests('liveview').length, slashBefore + 1, '/orch liveview forwards to the core live-view operation');
  assert.ok(slashOut.length > 0, '/orch liveview produces output');
  assert.ok(!slashOut.trimStart().startsWith('{'), '/orch liveview renders readable text, not a raw JSON envelope');
  assert.match(slashOut, /live view/i, '/orch liveview renders the core live-view outcome');

  // --- 4: /orch liveview with no id warns on the native path, never reaches core
  const warnNotes = [];
  const guardedBefore = host.requests('liveview').length;
  await command.handler('liveview', makeContext('C1', { notes: warnNotes }));
  assert.ok(
    warnNotes.some((n) => /Usage: \/orch liveview/i.test(n)),
    `/orch liveview with no id shows usage guidance (got: ${JSON.stringify(warnNotes)})`,
  );
  assert.equal(host.requests('liveview').length, guardedBefore, '/orch liveview with no id never reaches the core');

  // --- 5: the slash command advertises liveview for first-token completion ---
  const completions = command.getArgumentCompletions('live');
  assert.ok(Array.isArray(completions) && completions.some((c) => c.value === 'liveview'),
    'liveview is offered as a /orch subcommand completion');

  console.log('Pi live-view controls passed');
} finally {
  try { hooks.get('session_shutdown')({}, makeContext('C1')); } catch { /* best-effort */ }
  await host.teardown();
  try { rmSync(host.temp, { recursive: true, force: true }); } catch { /* already removed */ }
}
