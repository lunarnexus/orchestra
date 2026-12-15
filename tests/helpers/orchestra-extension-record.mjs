// Loads the REAL Pi extension for controlled tests from a disposable installed
// copy, so every extension test runs the same startup contract a real
// `orchestra init pi` installation runs: the extension requires an
// `install.json` record beside it and launches core through the recorded
// interpreter and checkout root.
//
// Why a copy: the extension reads its install record next to its own module
// file (that is how the installer places it), so a disposable record has to
// live in a disposable directory. The copy is byte-identical source plus one
// record file, and `node_modules` is linked so the copy's real runtime imports
// resolve — the repo checkout is never written to, and no ambient interpreter,
// configuration, or hidden loader bypass stands in for the record.
//
//   const ext = await loadOrchestraExtension({ recordRoot: <checkout root> });
//   await ext.activate(piLike);   // same default export the tests used before
//   ext.cleanup();                // in the test's finally block
//
// Record variants for the startup-failure tests (all expect activation to abort
// with the record's real cause, spawning nothing):
//   recordRoot: undefined  -> option omitted (a readable helper error)
//   record: false          -> no install.json at all
//   recordRaw: 'not json'  -> exact file bytes (malformed/partial records)
import assert from 'node:assert/strict';
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';

const HERE = dirname(fileURLToPath(import.meta.url));
export const EXTENSION_SOURCE = join(HERE, '..', '..', 'plugins', 'pi', 'orchestra', 'index.ts');
export const REPO_ROOT = join(HERE, '..', '..');

/** Copies are removed on exit as well as by `cleanup()`, so a failing test can
 * never leave an installed copy behind for a later run to pick up. */
const installed = [];
process.on('exit', () => {
  for (const temp of installed) {
    try {
      rmSync(temp, { recursive: true, force: true });
    } catch { /* best effort during exit */ }
  }
});

/** One installed copy of the extension with a disposable install record.
 * `recordRoot` is CODE PROVENANCE: the checkout the record pins, whose `src/`
 * is the only source core may import. A test that runs the real core therefore
 * passes the real checkout root here (never a scratch config dir, and never an
 * inherited `PYTHONPATH`, which the extension replaces with the recorded
 * `src/`). Configuration is separate: point core at a disposable config dir
 * with `ORCHESTRA_CONFIG`, which stays configuration-only. `recordPython` is
 * the recorded interpreter, a bare name resolved on PATH unless given as a
 * path. */
export async function loadOrchestraExtension({
  recordRoot,
  recordPython = 'python3',
  record = true,
  recordRaw,
  prefix = 'orchestra-ext-record-',
} = {}) {
  assert.ok(recordRoot, 'loadOrchestraExtension needs recordRoot: the dir the install record pins');
  const temp = mkdtempSync(join(tmpdir(), prefix));
  const extDir = join(temp, 'orchestra');
  mkdirSync(extDir, { recursive: true });
  symlinkSync(join(REPO_ROOT, 'node_modules'), join(temp, 'node_modules'), 'dir');
  copyFileSync(EXTENSION_SOURCE, join(extDir, 'index.ts'));
  const recordPath = join(extDir, 'install.json');
  if (recordRaw !== undefined) writeFileSync(recordPath, recordRaw);
  else if (record) writeFileSync(recordPath, JSON.stringify({ root: recordRoot, python: recordPython }));

  const modulePath = join(extDir, 'index.ts');
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import(modulePath);
  installed.push(temp);
  return {
    activate,
    modulePath,
    recordPath,
    extDir,
    temp,
    cleanup() {
      rmSync(temp, { recursive: true, force: true });
    },
  };
}
