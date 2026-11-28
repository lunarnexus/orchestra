import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';
import { CombinedAutocompleteProvider } from '@earendil-works/pi-tui';
import { createLiveCoreHost } from './helpers/pi-live-core-host.mjs';

// Behavioral autocomplete coverage for the /orch slash command, driven through
// the REAL pi-tui CombinedAutocompleteProvider and the command definition the
// extension ACTUALLY registers, backed by the REAL core tool-info metadata.
//
// Contracts proved (not source strings):
//   - first-token subcommand completion: /orch h -> help, history;
//     /orch d -> doctor, do; /orch r -> roles.
//   - the completer is sourced from CORE metadata (command.subcommands), not a
//     second hardcoded adapter list: the first-token set equals the real core
//     tool-info command.subcommands exactly.
//   - never rewrites past the first token: a prefix containing whitespace
//     (a typed goal / run-id / argument) returns null so an already-typed
//     argument remainder is never clobbered (the provider would otherwise
//     replace the whole argument remainder with the chosen item.value).
//   - the existing command NAME completion is preserved (/or -> orch).

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });

try {
  // 1. The REAL core tool-info must expose the public subcommand names.
  const toolInfoRaw = spawnSync(host.realPython, ['-m', 'orchestra', 'tool-info'], {
    encoding: 'utf8',
    env: process.env,
    timeout: 15000,
  });
  assert.equal(toolInfoRaw.status, 0, `core tool-info must succeed: ${toolInfoRaw.stderr}`);
  const coreInfo = JSON.parse(toolInfoRaw.stdout);
  assert.ok(Array.isArray(coreInfo.command.subcommands), 'core tool-info must expose command.subcommands');
  assert.ok(coreInfo.command.subcommands.length > 0, 'command.subcommands must be non-empty');
  const coreSubcommands = new Set(coreInfo.command.subcommands);
  for (const required of ['help', 'on', 'off', 'doctor', 'status', 'history', 'stop', 'roles', 'do']) {
    assert.ok(coreSubcommands.has(required), `core subcommands must include ${required}`);
  }

  // 2. Activate the real extension against the real core metadata and capture
  //    the command it ACTUALLY registers.
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
  const commands = new Map();
  await activate({
    on: () => {},
    registerTool: () => {},
    registerCommand: (name, definition) => commands.set(name, definition),
    registerEntryRenderer: () => {},
    appendEntry: () => {},
    getActiveTools: () => [],
    setActiveTools: () => {},
    sendUserMessage: () => {},
  });
  const orch = commands.get('orch');
  assert.ok(orch, 'the /orch command must be registered');
  assert.equal(
    typeof orch.getArgumentCompletions,
    'function',
    'the /orch command must register a getArgumentCompletions completer',
  );

  // 3. Drive the completer through the REAL pi-tui provider, exactly as the
  //    host would for an in-editor "/orch <text>" line.
  const provider = new CombinedAutocompleteProvider(
    [{ name: 'orch', description: orch.description, getArgumentCompletions: orch.getArgumentCompletions }],
    repoRoot,
    null,
  );
  const signal = new AbortController().signal;
  const suggest = async (line) => {
    const res = await provider.getSuggestions([line], 0, line.length, { signal });
    return res === null ? null : res.items.map((i) => i.value);
  };

  // First-token subcommand completion.
  assert.deepEqual((await suggest('/orch h')).sort(), ['help', 'history'], '/orch h completes help and history');
  assert.deepEqual((await suggest('/orch d')).sort(), ['do', 'doctor'], '/orch d completes doctor and do');
  assert.deepEqual(await suggest('/orch r'), ['roles'], '/orch r completes roles');

  // First-token completions are exactly the core-exposed subcommands (no second
  // hardcoded adapter list): every public name is offered and nothing else.
  const allFirst = (await suggest('/orch ')).sort();
  assert.deepEqual(allFirst, [...coreSubcommands].sort(), 'first-token completions equal core command.subcommands');

  // No matches -> null (a non-matching prefix offers nothing).
  assert.equal(await suggest('/orch zzz'), null, 'a non-matching first token yields no completions');

  // Never rewrite past the first token: typed arguments are preserved.
  assert.equal(await suggest('/orch do build the thing'), null, 'a typed do goal is never clobbered');
  assert.equal(await suggest('/orch stop 0123456789abcdef0123456789abcdef'), null, 'a typed run-id is never clobbered');
  assert.equal(await suggest('/orch history 10'), null, 'a typed history limit is never clobbered');

  // applyCompletion completes the first token without dropping typed text after
  // the cursor, and replaces ONLY the argument remainder when completing.
  const applied = provider.applyCompletion(['/orch h'], 0, '/orch h'.length, { value: 'help', label: 'help' }, 'h');
  assert.equal(applied.lines[0], '/orch help', 'selecting help rewrites /orch h to /orch help');

  // Command NAME completion stays intact (no getArgumentCompletions needed).
  const nameRes = await provider.getSuggestions(['/or'], 0, 3, { signal });
  assert.ok(nameRes && nameRes.items.some((i) => i.value === 'orch'), 'command name completion (/or -> orch) is preserved');
} finally {
  await host.teardown();
}
