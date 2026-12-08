import assert from 'node:assert/strict';
import { rmSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createJiti } from 'jiti';
import { createLiveCoreHost, makeContext, text } from './helpers/pi-live-core-host.mjs';

// Exercise the real extension's management surface against the REAL Orchestra 2
// core runtime and SQLite queue: the read-only `orch_status` tool (status,
// history, stop, help, doctor, roles), run/job identifiers in the dispatch
// acknowledgement, session-owned cancellation, foreign-session rejection, the
// configured default/role listing, and /orch on|off tool activation. The only
// controlled boundary is the fake-Pi model binary; dispatch/status/stop/history
// travel over the persistent `__session` connection to the real core. No live
// Pi sessions, global installs, or models.

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..');
const host = createLiveCoreHost({ repoRoot });
const realCatalogPath = join(host.configDir, 'agent-catalog.yaml');

const HOST = 'pi:'; // adapter normalizes native id "C1" -> owning session "pi:C1"

const hooks = new Map();
const tools = new Map();

try {
  const jiti = createJiti(import.meta.url);
  const { default: activate } = await jiti.import('../extensions/pi/orchestra/index.ts');
  const commands = new Map();
  const steers = [];
  const entries = [];
  let active = [];
  let footer = '';
  await activate({
    on: (name, handler) => hooks.set(name, handler),
    registerTool: (tool) => tools.set(tool.name, tool),
    registerCommand: (name, definition) => commands.set(name, definition),
    registerEntryRenderer() {},
    appendEntry: (type, data) => entries.push({ type, data }),
    getActiveTools: () => [...active],
    setActiveTools: (value) => { active = [...value]; },
    sendUserMessage: (message) => steers.push(String(message)),
  });
  assert.ok(tools.has('orch_dispatch'), 'orch_dispatch tool must be registered');
  assert.ok(tools.has('orch_status'), 'orch_status management tool must be registered');

  // The model-facing management tool stays read-only: no mutation parameters.
  const statusTool = tools.get('orch_status');
  const properties = statusTool.parameters?.properties ?? {};
  for (const banned of ['setting', 'value', 'mode', 'role']) {
    assert.ok(!(banned in properties), `orch_status must stay read-only: no ${banned} parameter`);
  }

  // The registered /orch slash command and the rendered-text reader are hoisted
  // here so the successful dispatch and cancellation journeys below can enter
  // through the command.handler itself (not the orch_dispatch/orch_status tools),
  // proving the slash surface end-to-end on the SAME controlled fixtures.
  const command = commands.get('orch');
  assert.ok(command, 'the /orch command must be registered');
  const outputs = () =>
    entries.filter((entry) => entry.type === 'orchestra-output').map((entry) => entry.data?.text ?? '').join('\n');

  const footers = [];
  host.trackSession(HOST + 'C1');
  const ctx1 = makeContext('C1', { footers });
  await hooks.get('session_start')({}, ctx1);
  assert.ok(active.includes('orch_dispatch'), 'session start activates orch_dispatch');
  assert.ok(active.includes('orch_status'), 'session start activates orch_status');
  const footerText = () => footers[footers.length - 1] ?? '';

  // --- 1: the dispatch acknowledgement exposes run and job identifiers ----
  // The model turn is deliberately longer than the whole test: the ONLY way
  // this run reaches a terminal state is the owned stop, so the cancellation
  // below is a real cancellation of a live run, not a short completion racing
  // the stop.
  host.setScenario([{ match: 'slow one', text: 'slow one answer', delayMs: 20000 }, { match: '*', text: 'unused' }]);
  const ack1 = await tools.get('orch_dispatch').execute('c1', { goal: 'slow one', role: 'plain' }, undefined, undefined, ctx1);
  assert.equal(ack1.isError, false, `dispatch ack failed: ${JSON.stringify(ack1)}`);
  const ackText = text(ack1);
  const runIds = ackText.match(/\b[0-9a-f]{32}\b/g) ?? [];
  assert.ok(runIds.length > 0, `dispatch acknowledgement must expose the run id (got: ${ackText})`);
  const runId = runIds[0];
  host.trackRun(runId);
  assert.ok(ackText.includes(`${runId}:1`), 'dispatch acknowledgement must expose the job id');
  // Lifecycle-driven footer refresh, in the new core-owned model: the running
  // role meter is a status frame the CORE pushes (the adapter never derives
  // job truth). Claim -> running happens in the independent worker process, so
  // the meter refreshes when the same evaluator is woken by a native lifecycle
  // event (the adapter forwards `agent_start` on every model turn) — never by a
  // manual status tool call. Wait for the job to be durably running, forward the
  // native event, and assert the pushed meter names the running role.
  await host.poll('job durably running', () =>
    host.activeJobs(HOST + 'C1').some((j) => j.role === 'plain' && j.status === 'running'), 8000);
  hooks.get('agent_start')({}, ctx1);
  // The restored footer names the running role with the v1 styled role suffix
  // (under the passthrough fixture theme, role `plain` running 1 job renders as
  // `Plain`), never the pre-restoration `plain ×N` filler. Assert the observable
  // restored running-role indicator is present AND the old filler is gone.
  await host.poll('core-pushed footer meter shows the restored running-role indicator', () => {
    const t = footerText();
    return /\bPlain\b/.test(t) && !t.includes('×');
  });

  // --- 2: the status action is readable session status, not raw JSON ------
  const statusResult = await statusTool.execute('c2', { action: 'status' }, undefined, undefined, ctx1);
  assert.equal(statusResult.isError, false, `status action failed: ${JSON.stringify(statusResult)}`);
  const statusText = text(statusResult);
  assert.ok(!statusText.trimStart().startsWith('{'), 'status must be readable text, not a raw JSON envelope');
  assert.match(statusText, /this session/i, 'status names the current session');
  assert.match(statusText, /plain/, 'the running job role appears in status');

  // --- 3: owned cancellation reaches a persisted terminal state -----------
  // Record the real cancellation overlap: the run is still durably RUNNING at
  // the instant the stop is issued, so the stop injects into live execution
  // rather than a run that already finished.
  assert.ok(
    host.activeJobs(HOST + 'C1').some((j) => j.run_id === runId && j.status === 'running'),
    'the owned run is actually running when the stop is issued (real cancellation overlap)',
  );
  // The cancellation is issued through the slash handler (/orch stop <run-id>),
  // not the orch_status tool, so the live-cancellation journey proves the slash
  // surface directly: it renders the owned core outcome as readable text.
  entries.length = 0;
  await command.handler(`stop ${runId}`, ctx1);
  const liveStopOut = outputs();
  assert.ok(!liveStopOut.trimStart().startsWith('{'), '/orch stop renders the live cancellation as readable text, not raw JSON');
  assert.ok(liveStopOut.includes(runId), '/orch stop echoes the addressed run id');
  assert.match(liveStopOut, /stopped/i, 'the slash stop reports the owned live-cancellation outcome');
  await host.poll('stopped run terminal', () => host.activeJobs(HOST + 'C1').length === 0);
  const afterStop = host.statusPayload(HOST + 'C1').last_completed;
  assert.equal(afterStop?.run_id, runId, 'the stopped run is the last completed run');
  assert.equal(afterStop?.failed, 1, 'cancellation is persisted as a failed job');
  assert.equal(afterStop?.succeeded, 0, 'a stopped run records no success');
  await host.poll('footer clears after the stopped run drains', () => !/plain/i.test(footerText()));

  // --- 4: another session cannot cancel this session's run ----------------
  // Foreign-CORE rejection (not the adapter's stale-context guard, which the
  // source owner tests independently): the core connection is bound to its
  // parent_session at session_start, so a genuine foreign attempt needs a
  // SECOND activation whose connection is bound to native C9. The stop then
  // travels to the core as pi:C9 and the core rejects the foreign run; C1's
  // independent worker keeps running (start_new_session) and finishes honestly.
  // This run is the SUCCESSFUL journey and is entered through the registered
  // slash command (/orch do), not the orch_dispatch tool: the successful do must
  // prove optional --role and --task-label parsing, a readable core ack carrying
  // the run/job ids, and (via the ownership/return assertions below) that the
  // un-cancelled run reaches a persisted succeeded outcome returned to pi:C1.
  // Reusing this already-running controlled dispatch avoids a duplicate model run.
  host.setScenario([{ match: 'slow two', text: 'slow two answer', delayMs: 9000 }, { match: '*', text: 'unused' }]);
  const TASK_LABEL2 = 'controls-success';
  entries.length = 0;
  await command.handler(`do slow two --role plain --task-label "${TASK_LABEL2}"`, ctx1);
  const ack2 = outputs();
  assert.ok(ack2.length > 0, 'a successful /orch do renders a dispatch acknowledgement');
  assert.ok(!ack2.trimStart().startsWith('{'), '/orch do renders the ack as readable text, not a raw JSON envelope');
  const runId2 = (ack2.match(/\b[0-9a-f]{32}\b/g) ?? [])[0];
  assert.ok(runId2, 'the slash dispatch acknowledgement exposes its run id');
  assert.ok(ack2.includes(`${runId2}:1`), 'the slash dispatch acknowledgement exposes the job id');
  assert.match(ack2, /Role: plain/, 'the /orch do --role flag parses and echoes the role');
  assert.ok(ack2.includes(`Task label: ${TASK_LABEL2}`), 'the /orch do --task-label flag parses and echoes the task label');
  host.trackRun(runId2);
  await host.poll('second job durably running', () =>
    host.activeJobs(HOST + 'C1').some((j) => j.run_id === runId2 && j.role === 'plain' && j.status === 'running'), 8000);
  // Second activation: a new core connection bound to pi:C9 replaces the C1
  // connection; the independent run worker outlives the replaced connection.
  const ctx9 = makeContext('C9');
  host.trackSession(HOST + 'C9');
  await hooks.get('session_start')({}, ctx9);
  const foreign = await statusTool.execute('c5', { action: 'stop', runId: runId2 }, undefined, undefined, ctx9);
  assert.equal(foreign.isError, true, 'a foreign session must not cancel another session run');
  // Core ownership rejection (not the adapter's stale-context guard): the stop
  // reached the core as pi:C9 and the core refused another session's run.
  assert.match(text(foreign), /not owned by session/i, 'the core rejects the foreign run by ownership');
  // Re-bind C1 (closes the C9 connection) so the remaining C1-owned sections
  // keep working; the un-cancelled C1 run is untouched and finishes honestly.
  await hooks.get('session_start')({}, ctx1);
  hooks.get('agent_start')({}, ctx1);
  await host.poll('un-cancelled run terminal', () => host.activeJobs(HOST + 'C1').length === 0);
  const afterForeign = host.statusPayload(HOST + 'C1').last_completed;
  assert.equal(afterForeign?.run_id, runId2, 'the untouched run is the last completed run');
  assert.equal(afterForeign?.succeeded, 1, 'the un-cancelled run still succeeds');
  // The successful slash-dispatched run (runId2) must return its report to its
  // OWNING session pi:C1 — the originating-session return of the successful
  // /orch do. Await delivery HERE, before section 8's /orch off/on: re-attaching
  // a fresh core connection baselines undelivered terminal runs away, and the
  // spec defers automatic redelivery across re-attachment, so the return can
  // only be observed while this connection is still the one observing delivery.
  await host.poll('the successful slash run returns to the owning session', () =>
    steers.some((s) => s.includes(runId2) && /\(pi:C1\)/.test(s)));

  // --- 5: history honours a positive limit --------------------------------
  const history = await statusTool.execute('c6', { action: 'history', limit: 1 }, undefined, undefined, ctx1);
  assert.equal(history.isError, false, `history action failed: ${JSON.stringify(history)}`);
  const historyText = text(history);
  assert.ok(historyText.includes(runId2), 'history lists the newest completed run');
  assert.ok(!historyText.includes(runId), 'history respects the requested limit');
  const badLimit = await statusTool.execute('c7', { action: 'history', limit: 0 }, undefined, undefined, ctx1);
  assert.equal(badLimit.isError, true, 'history limit must be a positive integer');
  const badStop = await statusTool.execute('c8', { action: 'stop' }, undefined, undefined, ctx1);
  assert.equal(badStop.isError, true, 'stop requires a run id');

  // --- 6: read-only role listing ------------------------------------------
  const catalogBefore = readFileSync(realCatalogPath, 'utf8');
  const roles = await statusTool.execute('c9', { action: 'roles' }, undefined, undefined, ctx1);
  assert.equal(roles.isError, false, `roles action failed: ${JSON.stringify(roles)}`);
  const rolesText = text(roles);
  for (const role of ['builder', 'verifier', 'plain']) {
    assert.ok(rolesText.includes(role), `role listing includes ${role}`);
  }
  assert.match(rolesText, /default/i, 'role listing reports the default role');
  assert.equal(readFileSync(realCatalogPath, 'utf8'), catalogBefore, 'role listing never mutates the catalog');

  // --- 7: help and diagnostics through the same tool ----------------------
  const help = await statusTool.execute('c10', { action: 'help' }, undefined, undefined, ctx1);
  assert.equal(help.isError, false, `help action failed: ${JSON.stringify(help)}`);
  assert.match(text(help), /dispatch/i, 'help describes the operations');
  const doctor = await statusTool.execute('c11', { action: 'doctor' }, undefined, undefined, ctx1);
  assert.equal(doctor.isError, false, `doctor action failed: ${JSON.stringify(doctor)}`);
  // The tool-path doctor surfaces the per-check core report (the "all checks
  // passed" summary is a CLI-command-only line, never emitted over the
  // connection). Assert the real checks are present and none report a problem.
  const doctorText = text(doctor);
  assert.match(doctorText, /Orchestra doctor/, 'doctor names the core diagnostics report');
  assert.match(doctorText, /config: ok/, 'doctor reports the loaded core config');
  assert.doesNotMatch(doctorText, /problem:/i, 'doctor reports no problems');

  // --- 8: /orch on|off activation covers both tools -----------------------
  await command.handler('off', ctx1);
  assert.ok(!active.includes('orch_dispatch') && !active.includes('orch_status'), '/orch off deactivates both tools');
  await command.handler('on', ctx1);
  assert.ok(active.includes('orch_dispatch') && active.includes('orch_status'), '/orch on activates both tools');

  // --- 9: /orch status renders readable text, not the JSON envelope -------
  entries.length = 0;
  await command.handler('status', ctx1);
  const shown = entries.filter((entry) => entry.type === 'orchestra-output').map((entry) => entry.data?.text ?? '').join('\n');
  assert.ok(shown.length > 0, '/orch status must produce output');
  assert.ok(!shown.trimStart().startsWith('{'), '/orch status must render readable text, not raw JSON');
  assert.match(shown, /this session/i, 'the rendered core status is what the user sees');
  assert.doesNotMatch(shown, /"session_jobs"/, 'structured status fields stay out of user output');

  // --- command-handler rendering coverage ---------------------------------
  // The slash surface is a thin adapter over the SAME core operations the tool
  // path uses; the only thing left to prove is that each subcommand RENDERS the
  // core reply as readable orchestra-output text (or a native usage warning),
  // never a raw transport JSON envelope and never a success-shaped screen for a
  // rejected request. Help/doctor/roles wording is core-owned/editable, so the
  // assertions check observable shape and identity, not exact prose.
  // (The `outputs` reader is hoisted near the top so the successful/cancellation
  // journeys reuse the same rendered-text accessor.)

  // 10: bare /orch and /orch help both render the core help screen readably.
  for (const arg of ['', 'help']) {
    entries.length = 0;
    await command.handler(arg, ctx1);
    const out = outputs();
    assert.ok(out.length > 0, `/orch ${arg || '(bare)'} must produce output`);
    assert.ok(!out.trimStart().startsWith('{'), `/orch ${arg || '(bare)'} renders readable text, not raw JSON`);
    assert.match(out, /dispatch/i, `/orch ${arg || '(bare)'} renders the core help screen`);
  }

  // 11: /orch doctor renders the per-check core report with no problems.
  entries.length = 0;
  await command.handler('doctor', ctx1);
  const doctorOut = outputs();
  assert.ok(!doctorOut.trimStart().startsWith('{'), '/orch doctor renders readable text, not raw JSON');
  assert.match(doctorOut, /Orchestra doctor/, '/orch doctor names the core diagnostics report');
  assert.match(doctorOut, /config: ok/, '/orch doctor reports the loaded core config');
  assert.doesNotMatch(doctorOut, /problem:/i, '/orch doctor reports no problems');

  // 12: /orch roles lists configured roles + default, read-only.
  const catalogBeforeCmd = readFileSync(realCatalogPath, 'utf8');
  entries.length = 0;
  await command.handler('roles', ctx1);
  const rolesOut = outputs();
  assert.ok(!rolesOut.trimStart().startsWith('{'), '/orch roles renders readable text, not raw JSON');
  for (const role of ['builder', 'verifier', 'plain']) {
    assert.ok(rolesOut.includes(role), `/orch roles includes ${role}`);
  }
  assert.match(rolesOut, /default/i, '/orch roles reports the default role');
  assert.equal(readFileSync(realCatalogPath, 'utf8'), catalogBeforeCmd, '/orch roles never mutates the catalog');

  // 13: /orch history honours a limit through the command handler (runId2 is the
  // newest completed run, runId the older one, both owned by pi:C1).
  entries.length = 0;
  await command.handler('history', ctx1);
  const allHistory = outputs();
  assert.ok(allHistory.includes(runId2), '/orch history lists the newest completed run');
  assert.ok(allHistory.includes(runId), 'unbounded /orch history also lists older completed runs');
  entries.length = 0;
  await command.handler('history 1', ctx1);
  const capped = outputs();
  assert.ok(capped.includes(runId2), '/orch history 1 keeps the newest run');
  assert.ok(!capped.includes(runId), '/orch history 1 respects the requested limit');

  // 14: /orch stop on this session's completed run renders the core outcome
  // readably (the queue reports it already finished — no mutation, no duplicate
  // model work; the live cancellation is proven in section 3 through the same
  // core operation). A stop with no run id is an adapter-side usage warning that
  // never reaches the core.
  entries.length = 0;
  await command.handler(`stop ${runId2}`, ctx1);
  const stopOut = outputs();
  assert.ok(!stopOut.trimStart().startsWith('{'), '/orch stop renders readable text, not raw JSON');
  assert.ok(stopOut.includes(runId2), '/orch stop echoes the addressed run id');
  assert.match(stopOut, /stopped/i, '/orch stop reports the owned outcome readably');

  const stopWarnNotes = [];
  await command.handler('stop', makeContext('C1', { notes: stopWarnNotes }));
  assert.ok(
    stopWarnNotes.some((n) => /Usage: \/orch stop/i.test(n)),
    `/orch stop with no id shows usage guidance (got: ${JSON.stringify(stopWarnNotes)})`,
  );

  // 15: /orch do with an empty goal warns on the native path and never dispatches.
  const doWarnNotes = [];
  const dispatchedBefore = host.requests('dispatch').length;
  await command.handler('do --role plain', makeContext('C1', { notes: doWarnNotes }));
  assert.ok(
    doWarnNotes.some((n) => /Usage: \/orch do/i.test(n)),
    `/orch do with no goal shows usage guidance (got: ${JSON.stringify(doWarnNotes)})`,
  );
  assert.equal(host.requests('dispatch').length, dispatchedBefore,
    '/orch do with an empty goal never reaches the core dispatch operation');

  // 16: an unknown subcommand is forwarded to core and rendered as a visible
  // error naming the operation — never a local help screen or success response.
  entries.length = 0;
  await command.handler('frobnicate', ctx1);
  const unknownOut = outputs();
  assert.ok(unknownOut.length > 0, '/orch with an unknown subcommand produces a visible reply');
  assert.ok(!unknownOut.trimStart().startsWith('{'), 'unknown-command reply renders readable text, not raw JSON');
  assert.match(unknownOut, /frobnicate/, 'the forwarded unknown operation is named in the error');
  assert.doesNotMatch(unknownOut, /Default role|Recent runs:/, 'an unknown command never renders a success-shaped screen');

  // 17: an invalid history limit is rejected by core and rendered readably.
  entries.length = 0;
  await command.handler('history 0', ctx1);
  const badHistOut = outputs();
  assert.ok(!badHistOut.trimStart().startsWith('{'), 'an invalid history limit renders readable text, not raw JSON');
  assert.match(badHistOut, /positive integer/i, '/orch history 0 surfaces the core positive-integer rejection');

  // Every report that returns is addressed to the owning session (pi:C1): the
  // cancelled run produced exactly the durable failed return shown, and no
  // return ever leaked to the foreign session (pi:C9). runId2's return to its
  // owning session was already awaited in section 4, before the /orch off/on
  // lifecycle control; this scan covers every steer recorded so far.
  for (const steer of steers) {
    assert.match(steer, /\(pi:C1\)/, 'every return is addressed to the owning pi:C1 session');
    assert.doesNotMatch(steer, /pi:C9/, 'no return leaks to the foreign pi:C9 session');
  }

  console.log('Pi connected controls passed');
} finally {
  try { hooks.get('session_shutdown')({}, makeContext('C1')); } catch { /* best-effort: close the core connection first */ }
  await host.teardown();
  try { rmSync(host.temp, { recursive: true, force: true }); } catch { /* already removed */ }
}
