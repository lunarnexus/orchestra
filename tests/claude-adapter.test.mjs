// The Claude Code adapter against the REAL Python core (session process, queue,
// detached worker). Controlled boundaries: a minimal stand-in for the Claude Code
// engine, and the fake Pi executable. The real engine is covered by
// test_claude_installed_host.py.
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import {
  mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { after, afterEach, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const created = [];
const engines = [];

after(() => created.forEach(path => rmSync(path, { recursive: true, force: true })));
afterEach(async () => { await Promise.all(engines.splice(0).map(engine => engine.exit())); });

const SETUP = `
import sys
from pathlib import Path
from tests.fixtures.claude_environment import lead_skill, prepared_checkout
from tests.test_session_execution import _config_dir
root = Path(sys.argv[1])
lead_skill(_config_dir(root))
prepared_checkout(root / "checkout")
`;

async function until(check, label) {
  for (let waited = 0; waited < 20_000; waited += 50) {
    const value = await check();
    if (value) return value;
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  throw new Error(`timed out waiting for ${label}`);
}

/** One Claude Code process with the plugin loaded: its `$`, and what it saw. */
async function startEngine(env = {}, { beforeStart = () => {} } = {}) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'orchestra-claude-')));
  created.push(dir);
  const setup = spawnSync('python3', ['-c', SETUP, dir], {
    cwd: repoRoot, encoding: 'utf8', env: { ...process.env, PYTHONPATH: join(repoRoot, 'src') },
  });
  assert.equal(setup.status, 0, setup.stderr);
  beforeStart(dir);

  const environment = { ...process.env, ORCHESTRA_CONFIG: dir, ...env };
  for (const name of ['CMUX_WORKSPACE_ID', 'CMUX_SURFACE_ID']) delete environment[name];
  if (!('ORCHESTRA_DISPATCH_BUDGET' in env)) delete environment.ORCHESTRA_DISPATCH_BUDGET;
  const hooks = [];
  const engine = {
    dir, session: basename(dir), messages: [{ role: 'user', text: 'PARENT-WORDS', toolUses: [] }],
    tools: new Map(), commands: new Map(), children: [], logs: [], reports: [],
    status: undefined, model: 'claude-opus-5-6', acceptReport: async () => ({ text: '' }),
  };
  const $ = {
    env: { get: async name => environment[name] },
    plugin: { root: join(dir, 'checkout/plugins/claude/host') },
    session: {
      id: async () => engine.session, messages: async () => engine.messages,
      model: async () => engine.model,
    },
    fs: {
      list: async path => readdirSync(path, { withFileTypes: true }).map(entry => ({
        name: entry.name, kind: entry.isDirectory() ? 'dir' : 'file', size: statSync(join(path, entry.name)).size,
      })),
      read: async (path, { offset, length }) => readFileSync(path).subarray(offset, offset + length).toString(),
    },
    ui: {
      log: text => engine.logs.push(text),
      status: text => { engine.status = text; },
      invalidate() {},
    },
    tool: { register: async spec => { engine.tools.set(spec.name, spec); } },
    command: { register: async spec => { engine.commands.set(spec.name, spec); } },
    prompt: {
      submit: async ({ text }) => {
        engine.reports.push(text);
        return engine.acceptReport();
      },
    },
    process: {
      run: async (argv, init) => {
        const ran = spawnSync(argv[0], argv.slice(1), { encoding: 'utf8', env: { ...environment, ...init.env } });
        if (ran.error) throw ran.error;
        return { exitCode: ran.status, stdout: ran.stdout, stderr: ran.stderr };
      },
      open: async ({ argv, env: extra }) => {
        const proc = spawn(argv[0], argv.slice(1), { env: { ...environment, ...extra } });
        const child = { proc, pieces: [], wake() {}, exited: false };
        const push = piece => { child.pieces.push(piece); child.wake(); };
        proc.stdout.on('data', text => {
          engine.subagent ??= /"native_session_ids": ?\["([^"]+)"/.exec(text)?.[1];
        });
        for (const stream of ['stdout', 'stderr']) {
          proc[stream].setEncoding('utf8').on('data', text => push({ stream, text }));
        }
        proc.stdin.on('error', () => {});
        proc.on('close', (code, signal) => { child.exited = true; push({ exit: { code, signal } }); });
        engine.children.push(child);
        return { token: child };
      },
      send: async ({ token, text }) => { token.proc.stdin.write(text); },
      read: async ({ token }) => {
        while (!token.pieces.length) await new Promise(resolve => { token.wake = resolve; });
        return token.pieces.shift();
      },
      end: async ({ token }) => { token.proc.stdin.end(); },
    },
  };
  const { register } = await import(`../plugins/claude/host/hooks/orchestra.ts?${dir}`);
  register((event, matcher, hook) =>
    hooks.push(hook ? { event, matcher, hook } : { event, matcher: {}, hook: matcher }));

  /** Raise one event: the matching hook answers, over *core*'s own answer. */
  engine.raise = async (event, input = {}, core = {}) => {
    const matches = ({ matcher }) => Object.entries(matcher).every(([key, want]) =>
      want instanceof RegExp ? want.test(input[key]) : want === input[key]);
    const found = hooks.find(entry => entry.event === event && matches(entry));
    return found ? found.hook($, input, async () => core) : core;
  };
  engine.orch = async args => {
    const { text } = await engine.raise('command.run', { command: 'orch', args });
    const typed = `${`/orch ${args}`.trim()}\n`;
    assert.ok(text.startsWith(typed), 'the output opens with what was typed');
    return text.slice(typed.length);
  };
  engine.call = (tool, input) => engine.raise('tool.run', { tool: `mcp__orchestra__${tool}`, ...input });
  engine.offered = async () =>
    (await engine.raise('tool.offer', { tool: 'mcp__orchestra__orch_dispatch' }, { isOffered: true })).isOffered;
  engine.instructions = async () =>
    (await engine.raise('prompt.section', { name: 'env_info_simple' }, { text: 'NATIVE' })).text;
  engine.artifacts = suffix => {
    const root = join(dir, 'state/artifacts');
    return readdirSync(root, { recursive: true }).filter(name => name.endsWith(suffix))
      .map(name => readFileSync(join(root, name), 'utf8')).join('\n');
  };
  engine.exit = async () => {
    for (const child of engine.children) child.proc.stdin.end();
    await until(() => engine.children.every(child => child.exited), 'core processes to exit');
  };
  engines.push(engine);
  await engine.raise('session.start');
  return engine;
}

test('a marked subagent gets no controls and starts no core', async () => {
  for (const marker of ['1', 'garbage']) {
    const engine = await startEngine({ ORCHESTRA_DISPATCH_BUDGET: marker });
    await engine.raise('turn.start');
    await engine.raise('turn.complete', { reason: 'answer' });
    assert.equal(await engine.instructions(), 'NATIVE');
    assert.deepEqual([engine.tools.size, engine.commands.size, engine.children.length], [0, 0, 0]);
    assert.deepEqual(engine.logs, []);
  }
});

test('an unprepared checkout is a readable failure', async () => {
  const engine = await startEngine({}, {
    beforeStart: dir => rmSync(join(dir, 'checkout/.venv'), { recursive: true }),
  });
  assert.match(engine.logs.join(), /Orchestra is not available/);
  assert.equal(engine.tools.size, 0);
});

test('controls take their arguments and report their real problem', async () => {
  const engine = await startEngine();
  const names = async (text, token) =>
    (await engine.raise('prompt.autocomplete', { text, token, start: text.length - token.length }, { suggestions: [] }))
      .suggestions.map(({ text: name }) => name);
  assert.deepEqual(await names('/orch st', 'st'), ['status', 'stop']);
  assert.deepEqual(await names('/orch do st', 'st'), []);

  const ack = await engine.orch('do --role builder --task-label "two words" keep  --role as "typed"');
  assert.match(ack, /two words/);
  assert.match(await engine.orch('do'), /Usage/);
  assert.match(await engine.orch('do --role nobody x'), /nobody/);
  assert.match(await engine.orch('history many'), /limit/);
  assert.match(await engine.orch('bogus'), /bogus/);
  assert.equal(await engine.orch(''), await engine.orch('help'));

  assert.match((await engine.call('orch_dispatch', { goal: ' ' })).deny, /goal/);
  // The default live-view target belongs to the user control alone.
  assert.match((await engine.call('orch_status', { action: 'liveview', defaultTarget: true })).deny, /sessionId/);
  assert.match((await engine.call('orch_status', { action: 'roles' })).result, /builder/);
  await until(() => engine.artifacts('.jsonl').includes('keep  --role as \\"typed\\"'), 'the goal as typed');
});

test('a report waits while Claude Code cannot take it, then is confirmed once', async () => {
  const engine = await startEngine();
  await engine.raise('turn.start');
  assert.ok((await engine.call('orch_dispatch', { goal: 'g' })).result);
  await until(() => engine.artifacts('.output').includes('exec done'), 'the job to finish');
  const quiet = async () => {
    await new Promise(resolve => setTimeout(resolve, 500));
    assert.equal(engine.reports.length, 0);
  };
  await quiet();
  await engine.raise('turn.complete', { reason: 'aborted' });
  await quiet();
  await engine.raise('turn.start');
  const compaction = engine.raise('session.compact', { trigger: 'auto' });
  await compaction;
  await quiet();
  await engine.raise('turn.complete', { reason: 'answer' });
  await until(() => engine.reports.length === 1, 'the report');
  assert.match(engine.reports[0], /exec done/);

  await engine.orch('do again');
  await until(() => engine.reports.length === 2, 'the second report');
  assert.equal(engine.reports[1].match(/#1 /g).length, 1, 'an accepted report is not repeated');
});

test('a refused report is reported as blocked, never as delivered', async () => {
  const engine = await startEngine();
  engine.acceptReport = async () => ({ drop: 'NATIVE-REFUSAL' });
  await engine.orch('do g');
  await until(() => engine.reports.length === 1, 'the report');
  await until(async () => /NATIVE-REFUSAL/.test(await engine.orch('status')), 'the real reason in status');
});

test('off shuts core down and withholds everything until on', async () => {
  const engine = await startEngine();
  assert.ok(await engine.offered());
  assert.match(await engine.instructions(), /^NATIVE\n\n[\s\S]*LEAD-SKILL/);
  await until(() => engine.status?.endsWith('(Orchestra:on)'), 'the status line');

  await engine.orch('off');
  await until(() => engine.children[0].exited, 'core to exit');
  assert.equal(await engine.offered(), false);
  assert.equal(await engine.instructions(), 'NATIVE');
  assert.equal(engine.status, undefined);
  assert.equal(await engine.orch('status'), 'Orchestra: off');
  assert.match(await engine.orch('do x'), /off/);
  assert.ok((await engine.call('orch_dispatch', { goal: 'x' })).deny);
  assert.equal(engine.children.length, 1, 'nothing but on starts core again');
  assert.deepEqual(engine.logs, [], 'an intended shutdown is not a failure');

  assert.match(await engine.orch('on'), /on/);
  assert.ok(await engine.offered());
  assert.match(await engine.instructions(), /LEAD-SKILL/);
});

test('core dying is shown, and on reconnects', async () => {
  const engine = await startEngine();
  // Core runs detached behind the pipe the engine holds, so it is found by name.
  const core = spawnSync('ps', ['-axo', 'pid=,command='], { encoding: 'utf8' }).stdout.split('\n')
    .find(line => line.endsWith(`claude:${engine.session}`) && !line.includes('/bin/sh'));
  process.kill(Number.parseInt(core, 10), 'SIGKILL');
  await until(() => engine.logs.length === 1, 'the failure');
  assert.match(engine.logs[0], /core stopped/);
  assert.equal(engine.status, undefined);
  assert.match(await engine.orch('status'), /not connected/);
  await engine.orch('on');
  assert.match(await engine.orch('roles'), /builder/);
});

test('a replaced native session gets its own core and owns only its own work', async () => {
  const engine = await startEngine({ FAKE_PI_DELAY: '2' });
  const run = /Run: (\S+)/.exec(await engine.orch('do first'))[1];
  await until(() => engine.status?.endsWith('(Orchestra:on) Builder'), 'the running role');
  engine.session += '-replaced';
  assert.match(await engine.orch(`stop ${run}`), /Orchestra: /);
  await until(() => engine.children[0].exited, 'the first core to exit');
  await until(() => engine.artifacts('.output').includes('exec done'), 'the first job to outlive its session');
  assert.equal(engine.reports.length, 0, 'the new session is not sent the old one\'s report');
});

test('the status line prices this session\'s subagent tokens at its own model', async () => {
  const sessions = realpathSync(mkdtempSync(join(tmpdir(), 'orchestra-claude-sessions-')));
  created.push(sessions);
  const engine = await startEngine({ PI_CODING_AGENT_SESSION_DIR: sessions });
  await until(() => engine.status === '↑0 ↓0 CH0% -$0.000 (Orchestra:on)', 'usage before any work');

  const used = usage => JSON.stringify({ message: { role: 'assistant', usage } });
  await engine.orch('do g');
  const id = await until(() => engine.subagent, 'the subagent session id');
  mkdirSync(join(sessions, 'project'));
  writeFileSync(join(sessions, 'project', `2026_${id}.jsonl`), [
    '{"type":"session"}',
    used({ input: 1_000_000, output: 100_000, cacheRead: 3_000_000, cacheWrite: 1_000_000, cost: { total: 99 } }),
    used({ input: 500_000, output: 0 }),
    '{"message":{"usage":{"inp',
  ].join('\n'));
  writeFileSync(join(sessions, 'project', '2026_someone-else.jsonl'), used({ input: 9_000_000, output: 0 }));
  const shows = async usage => {
    await engine.orch('off');
    await engine.orch('on');
    await until(() => engine.status === `${usage} (Orchestra:on)`, usage);
  };
  // 1.5M x $4 + 0.1M x $20 + 3M x $0.20 + 1M x $5, never the recorded cost.
  await shows('↑1.5M ↓100k CH75% -$13.600');
  engine.model = 'claude-sonnet-5-6';
  await shows('↑1.5M ↓100k CH75% -$6.800');
  engine.model = 'some-other-model';
  await shows('↑1.5M ↓100k CH75%');
});

test('prices find a model by any native spelling, and by prompt length', async () => {
  const { price } = await import('../plugins/claude/host/hooks/usage.ts');
  const million = { input: 1_000_000, output: 0, cacheRead: 0, cacheWrite: 0 };
  const same = (a, b) => assert.equal(price(a, million), price(b, million));
  same('claude-opus-5-6[1m]', 'claude-opus-5-6');
  same('claude-haiku-4-5-20251001', 'claude-haiku-4-5');
  same('claude-sonnet-4-20250514', 'claude-sonnet-4');
  same('us.anthropic.claude-opus-4-1-20250805-v1:0', 'claude-opus-4-1');
  assert.notEqual(price('claude-opus-5', million), price('claude-opus-5-6', million));
  assert.equal(price('claude-opus-99', million), undefined);
  const haiku = input => price('claude-haiku-5-5', { ...million, input }) / input;
  assert.ok(haiku(100_001) > haiku(100_000) * 4);
});

test('parent context is conversation text and references only', async () => {
  const { parentContext } = await import('../plugins/claude/host/hooks/orchestra.ts');
  const user = text => ({ role: 'user', text, toolUses: [] });
  assert.equal(parentContext([user('<system-reminder>hidden</system-reminder>')]), '');
  assert.equal(parentContext([
    user('ask<system-reminder>hidden</system-reminder>'),
    user('<command-name>/orch</command-name>\n  <command-args>roles</command-args>'),
    {
      role: 'assistant', text: 'answer', toolUses: [
        { tool: 'Read', input: { file_path: '/x.py' }, text: 'payload' },
        { tool: 'Edit', input: { file_path: '/x.py', new_string: 'payload' } },
        { tool: 'Bash', input: { command: 'false' }, isError: true, text: 'payload' },
      ],
    },
  ]), 'user: ask\nassistant: answer\n\nFiles touched:\n  /x.py (read)\nCommands run:\n  false -> failed\n');
});
