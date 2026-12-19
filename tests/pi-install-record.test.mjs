// Install-record startup contract for the Pi extension.
//
// Real plugin execution requires a valid installer record: the extension must
// launch core through the interpreter and checkout root RECORDED beside it by
// `orchestra init pi`. When that record is missing, malformed, or unusable the
// extension must abort activation with the actual readable startup cause and
// spawn NOTHING — no ambient `python3`, no ambient `ORCHESTRA_CONFIG`, no
// ambient `PYTHONPATH` standing in for the record.
//
// Every case loads the real extension source from a disposable installed copy
// (real record file, real interpreter spawn, controlled subprocess boundary;
// no live Pi session, global install, model, or repo write).
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { loadOrchestraExtension } from './helpers/orchestra-extension-record.mjs';

const TOOL_INFO = {
  dispatch: { label: 'D', description: 'd.', params: { goal: 'g', additionalContext: 'c', role: 'r', taskLabel: 'l' } },
  status: { label: 'S', description: 's.', params: { action: 'a', limit: 'n', runId: 'i' } },
  command: { description: '/orch', subcommands: ['help', 'on', 'off', 'doctor', 'status', 'history', 'stop', 'roles', 'do'] },
  actions: ['status', 'history', 'stop', 'help', 'doctor', 'roles'],
};

const scratch = mkdtempSync(join(tmpdir(), 'orch-record-contract-'));

/** One installed copy plus a recording interpreter stub. The stub answers
 * `tool-info`, so a VALID record reaches real registration; when the record is
 * unusable it must never be launched at all. The receipt records every launch
 * with the environment the child actually saw. */
function makeStubbedEnv(name, { pythonName = 'python3', configDir } = {}) {
  const dir = mkdtempSync(join(scratch, `${name}-`));
  const receipt = join(dir, 'launch-receipt.log');
  const root = configDir ?? join(dir, 'recorded-checkout');
  writeFileSync(join(dir, pythonName), [
    `#!${process.execPath}`,
    "const fs = require('node:fs');",
    'const a = process.argv.slice(2);',
    `fs.appendFileSync(${JSON.stringify(receipt)}, JSON.stringify({ argv: a, pythonPath: process.env.PYTHONPATH || '', config: process.env.ORCHESTRA_CONFIG || '' }) + '\\n');`,
    `if (a.includes('tool-info')) process.stdout.write(${JSON.stringify(JSON.stringify(TOOL_INFO))});`,
    'process.exit(0);',
  ].join('\n'), { mode: 0o755 });
  return { dir, root, pythonName, receipt, launches: () => (existsSync(receipt) ? readFileSync(receipt, 'utf8').split('\n').filter(Boolean).map((l) => JSON.parse(l)) : []) };
}

function fakePi(rec) {
  return {
    on: (name, handler) => rec.handlers.set(name, handler),
    registerTool: (t) => rec.tools.set(t.name, t),
    registerCommand: (name, def) => rec.commands.set(name, def),
    registerEntryRenderer() {},
    appendEntry() {},
    getActiveTools: () => [],
    setActiveTools() {},
    sendUserMessage() {},
  };
}

function newRec() {
  return { tools: new Map(), commands: new Map(), handlers: new Map() };
}

// The ambient shell may carry paths from another checkout; each case controls
// its own interpreter/config instead, so clear them for the whole run.
delete process.env.ORCHESTRA_CONFIG;
delete process.env.PYTHONPATH;
delete process.env.ORCHESTRA_DISPATCH_BUDGET;

const savedPath = process.env.PATH;

try {
  // ---- Positive: a valid record drives the interpreter and the checkout ----
  {
    const env = makeStubbedEnv('valid', { pythonName: 'recorded-python' });
    // The recorded interpreter is reachable ONLY by absolute path: nothing on
    // PATH is named `recorded-python`, and no ambient `python3` exists here.
    process.env.PATH = scratch;
    const ext = await loadOrchestraExtension({ recordRoot: env.root, recordPython: join(env.dir, env.pythonName) });
    const rec = newRec();
    try {
      await ext.activate(fakePi(rec));
      assert.ok(rec.tools.has('orch_dispatch'), 'a valid record registers orch_dispatch');
      assert.ok(rec.tools.has('orch_status'), 'a valid record registers orch_status');
      assert.ok(rec.commands.has('orch'), 'a valid record registers /orch');
      const launches = env.launches();
      assert.ok(launches.length > 0, 'a valid record launches the recorded interpreter');
      assert.deepEqual(launches[0].argv, ['-m', 'orchestra', 'tool-info']);
      // The recorded checkout, not an ambient path, is what core resolves from.
      assert.ok(
        launches[0].pythonPath.split(':').includes(join(env.root, 'src')),
        `PYTHONPATH must carry the recorded checkout src, got ${launches[0].pythonPath}`,
      );
      // The reverse side of the same rule, stated without naming any account:
      // every entry must BE the recorded checkout's src, so an ambient checkout
      // path can never ride along whoever it belongs to.
      assert.ok(
        launches[0].pythonPath.split(':').every((p) => p === join(env.root, 'src')),
        `PYTHONPATH must carry nothing but the recorded checkout src, got ${launches[0].pythonPath}`,
      );
      assert.equal(launches[0].config, env.root, 'core must read config from the recorded checkout root');
    } finally {
      ext.cleanup();
    }
  }

  // ---- Provenance: a poison config/src + PYTHONPATH cannot redirect core ----
  // Code provenance and configuration are separate: core must import from the
  // RECORDED checkout's `src/`, while an explicit `ORCHESTRA_CONFIG` stays
  // configuration-only. The bait is a scratch fake checkout — a config dir that
  // also carries a `src/` tree, plus a separate fake source root on the
  // inherited `PYTHONPATH` — so an implementation that derives code from either
  // ambient path would import the fake instead of the recorded core.
  {
    const env = makeStubbedEnv('poison-provenance', { pythonName: 'recorded-python' });
    const poisonConfig = join(scratch, 'poison-config');
    const poisonPath = join(scratch, 'poison-src');
    mkdirSync(join(poisonConfig, 'src', 'orchestra'), { recursive: true });
    mkdirSync(join(poisonPath, 'orchestra'), { recursive: true });
    process.env.PATH = scratch;
    process.env.ORCHESTRA_CONFIG = poisonConfig;
    process.env.PYTHONPATH = poisonPath;
    const ext = await loadOrchestraExtension({
      recordRoot: env.root,
      recordPython: join(env.dir, env.pythonName),
    });
    const rec = newRec();
    try {
      await ext.activate(fakePi(rec));
      assert.ok(rec.tools.has('orch_dispatch'), 'a valid record still registers through the recorded interpreter');
      // Both Pi core subprocess paths must share one pinned environment: the
      // one-shot `tool-info` read already launched by activation, and the
      // persistent `__session` connection the native session start attaches.
      const sessionStart = rec.handlers.get('session_start');
      assert.ok(sessionStart, 'activation registers session_start');
      await sessionStart(undefined, {
        hasUI: false,
        sessionManager: { getSessionId: () => 'poison-provenance' },
      });
      const launches = env.launches();
      const oneShot = launches.filter((l) => l.argv.includes('tool-info'));
      const session = launches.filter((l) => l.argv.includes('__session'));
      assert.equal(oneShot.length, 1, 'the one-shot core read launches once');
      assert.equal(session.length, 1, 'the native session attaches one core session process');
      for (const [path, launch] of [['tool-info', oneShot[0]], ['__session', session[0]]]) {
        assert.equal(
          launch.pythonPath,
          join(env.root, 'src'),
          `${path}: PYTHONPATH must be exactly the recorded checkout src, got ${launch.pythonPath}`,
        );
        assert.ok(
          !launch.pythonPath.includes(poisonPath) && !launch.pythonPath.includes(join(poisonConfig, 'src')),
          `${path}: an ambient source path must never stand in for the recorded checkout, got ${launch.pythonPath}`,
        );
        assert.equal(
          launch.config,
          poisonConfig,
          `${path}: an explicit ORCHESTRA_CONFIG is preserved as configuration-only`,
        );
      }
    } finally {
      ext.cleanup();
    }
  }

  // ---- Negative: every unusable record aborts with a readable cause --------
  const negatives = [
    { name: 'missing-record', record: false, expect: /install\.json/, hint: 'the record file is absent' },
    { name: 'malformed-json', recordRaw: '{ root: ', expect: /install\.json[\s\S]*(malformed|JSON|invalid)/i },
    { name: 'not-an-object', recordRaw: '"python3"', expect: /install\.json/i },
    { name: 'missing-keys', recordRaw: '{}', expect: /install\.json[\s\S]*(root|python)/i },
    { name: 'blank-python', recordRaw: JSON.stringify({ root: '/tmp/recorded', python: '   ' }), expect: /install\.json[\s\S]*(python)/i },
    { name: 'non-string-root', recordRaw: JSON.stringify({ root: 7, python: 'python3' }), expect: /install\.json[\s\S]*(root)/i },
  ];
  for (const variant of negatives) {
    const env = makeStubbedEnv(variant.name);
    // Ambient fallback bait: a working `python3` on PATH, a valid ambient
    // ORCHESTRA_CONFIG, and an ambient PYTHONPATH. An ambient fallback would
    // launch the stub and register tools; the record contract must not.
    process.env.PATH = `${env.dir}:${scratch}`;
    process.env.ORCHESTRA_CONFIG = env.root;
    process.env.PYTHONPATH = join(env.root, 'src');
    const ext = await loadOrchestraExtension({
      recordRoot: env.root,
      record: variant.record,
      recordRaw: variant.recordRaw,
    });
    const rec = newRec();
    let failure = null;
    try {
      await ext.activate(fakePi(rec));
    } catch (error) {
      failure = error;
    }
    try {
      assert.ok(failure, `${variant.name}: activation must fail loudly without a usable record`);
      const message = String(failure && failure.message ? failure.message : failure);
      assert.match(message, variant.expect, `${variant.name}: cause must name the real problem (${message})`);
      assert.ok(
        message.includes(ext.recordPath) || message.includes('install.json'),
        `${variant.name}: cause must name the record it could not use`,
      );
      assert.equal(rec.tools.size, 0, `${variant.name}: no tools registered without a usable record`);
      assert.equal(rec.commands.size, 0, `${variant.name}: no /orch registered without a usable record`);
      assert.equal(env.launches().length, 0, `${variant.name}: nothing may be launched through an ambient fallback`);
    } finally {
      ext.cleanup();
    }
  }

  console.log('Pi install-record startup contract passed');
} finally {
  process.env.PATH = savedPath;
  delete process.env.ORCHESTRA_CONFIG;
  delete process.env.PYTHONPATH;
  rmSync(scratch, { recursive: true, force: true });
}
