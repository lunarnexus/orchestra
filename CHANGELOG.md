# Changelog

Notable user-facing changes to Orchestra are recorded here.

## v0.9.4

### Features

- **Automatic run pruning:** expired Orchestra runs are pruned after each
  dispatch, keeping state bounded. Default retention drops from 90 to 30 days.

### Fixes

- **Hermes dispatch count:** Hermes sessions show a live "N/M dispatches
  running" count while work is in flight.
- **Hermes plugin activation at install:** installing the Hermes bundle now
  enables the plugin and grants gateway message injection, so report delivery
  works without manual configuration.
- **Planner role on Hermes:** the planner role runs on the Hermes harness;
  the separate `hermes-tori` role is removed.
- Isolated the Hermes host dispatch-guard imports for cleaner host wiring.

### Configuration

- **Catalog role states simplified:** `enabled` now takes `true`, `false`, or
  `internal` (previously `manual`, `disabled`, `auto`). `internal` marks roles
  the orchestrator dispatches automatically, such as the verifier.

### Improvements

- Renamed the plugin-facing command module to `plugin_interface`.
- Cleared strict mypy and ruff findings; added coverage for run pruning,
  installed Pi subagent isolation, and the Hermes host, and stabilized the
  Pi LiveView checks.

## v0.9.3

### Features

- **Plugin-bundle routing:** agent jobs run through discovered plugin bundles, which own rendering,
  session identity, and harness setup.
- **`/orch liveview` without an id:** opens the most recent subagent launched from this session.
  Dispatch a job, then `/orch liveview` — no job id needed. An id still targets a specific job.

### Fixes

- Reject unsupported agent runtimes at dispatch instead of queueing work that cannot run.
- Report budget exhaustion (turn limit, soft timeout) in consolidated reports and live view,
  naming completed work so the remaining scope can be redispatched.
- Repair garbled text in delegation prompts.
- Surface blocked report delivery in status instead of leaving it indistinguishable from a
  delivered report.
- Acknowledge Pi reports only after native admission, so a rejected injection stays visible.
- `/orch status` reports Orchestra off after `/orch off` in the same session.
- Pin the installed Pi extension to its Orchestra install record so a stale checkout copy cannot
  be loaded.
- Let a readable verdict decide its own reported-failure line, so reports quote the verdict
  rather than a generic failure.

### Configuration

- **Live view auto-open is off by default** (`liveview_enabled: false`). Manual `/orch liveview`
  is unaffected.
- The builder role now includes the TDD skill.

### Improvements

- Added coverage for the installed Pi host end to end, plus Pi control and live-footer lifecycle.

## v0.9.2

### Features

- **Pi liveview:** watch subagents in read-only cmux tabs with native rendering, descriptive titles, and completion status. Open automatically or on demand by session or job ID.
- **Configurable liveview behavior:** control focus and automatic closure, including retaining failed-run output. Manually opened liveviews remain open.

### Fixes

- Correctly recognize formatted PASS verdicts with trailing explanations, preventing successful results from being reported as failures.
- Distinguish user-requested cancellations from execution failures in consolidated reports, without suggesting corrective redispatch.
- Preserve genuine failure reporting when cancelled and failed jobs appear together.
- Preserve completed results when a stop request races with completion.
- Reconcile execution groups whose leader exits during the ownership check: the status and creation-time reads share one guard, so a disappearance mid-check classifies the slot as already gone and an access denial classifies it as inaccessible. A zombie leader still short-circuits to gone before its creation time is read, so already-dead work is never signalled.
- Ignore `.codegraph` when copying a checkout for installation, so a live CodeGraph socket no longer interrupts setup.

### Configuration

- Custom `prompts.yaml` files must include `return_hint_cancelled_by_request`.

### Improvements

- Clarified module boundaries: entry points shared across modules are declared public (`StdinSource`, `record_response`), and `request_evaluation` is the sole entry to the session evaluator, with the evaluation pass itself internal.
- Narrowed the harness contract to what the dispatcher drives: run work to completion and hard-terminate by handle. Cooperative budgets (soft timeout, turn limit) are documented as plugin-owned inside `execute`, and the dispatcher owns the hard timeout.
- Removed an unused artifact-path helper and a stale package version constant; the version is declared in package metadata.
- Added coverage for coalesced concurrent wakes, wakes after close, termination identity races, and checkout copying with a live socket present.

## v0.9.0

A complete refactor of Orchestra, replacing the legacy implementation with a smaller, modular core and thin harness integrations.

### Features and improvements

- **Unified job execution:** direct assignments and automatic follow-ups use the same submission, dependency, scheduling, and handoff process.
- **Centralized lifecycle management:** one SQLite-backed queue owns job state, dependencies, concurrency limits, and execution claims.
- **Consolidated returns:** results from a session’s dispatched work and verification arrive together, preserving subagent responses, evidence, and verifier findings.
- **Cleaner context handoffs:** optional parent context includes conversation text and a compact reference digest without copying tool output, reasoning, or system instructions.
- **Reworked skill injection:** Configured skills are injected via SPSI (System Prompt Skill Injection) with improvements to caching.
- **More focused role guidance:** role-specific instructions replace generic return requirements. Verifiers reuse existing evidence and investigate concrete discrepancies rather than routinely rerunning tests.
- **Event-driven Pi status:** lifecycle events update active-job status and footer information instead of periodic polling.
- **Simpler checkout setup:** the launcher prepares a dedicated Python environment, and the installer binds the Pi extension to that checkout.
- **Extensive cleanup:** removed legacy implementation paths, duplicated coordination logic, obsolete configuration, and unused integration assets.

### Reliability

- Accepted work continues when the originating chat disconnects. Abandoned dispatchers are reconciled, surviving owned execution is terminated safely, and unfinished jobs receive recorded outcomes.
- Prevent nested subagent dispatch, preserve verifier disagreement in reports, and keep diagnostic stderr separate from agent answers.

### Compatibility

- This release provides the Pi integration. Previous Hermes and OpenCode integrations are not included.
- Orchestra CLI has been removed.

## v0.5.6

### Fixes

- Prevent failed dispatch setup from blocking subsequent subagent launches.
- Preserve partial subagent output when cancelled.
- Recover Pi reports after reload and defer delivery during compaction.
- Preserve accepted work and automatic reporting when dispatch metadata is malformed.
- Honor the configured Pi agent directory in debug transcript lookup.

## v0.5.5

### Improvements

- Improved behavioral coverage for dispatch, execution recovery, automatic verification, and Pi/Hermes completion delivery.
- Improved regression coverage for configuration validation, retention boundaries, and diagnostic paths.

## Recent changes

### Improvements

- Simplify role skills and clarify artifact ownership.
- Separate automatic verification from review and security checks.
- Reduce spike and research handoffs.
- Unify core and subagent error reporting across hosts.
- Add smoke-test preflight checks for SPSI.

### Fixes

- Fixed `/orch` on the Hermes desktop app: slash commands now resolve session identity from gateway runtime context.
- Auto-returns now reach the originating desktop session via its durable session key.
- Parent context now recovers from resumed session history when dispatched before the first LLM turn.
- `orchestra init hermes` now fully configures the Hermes integration: install/enable, toolset exposure, and desktop return-delivery permission.
- Make automatic completion delivery mandatory. Removed auto_return config.
- Improve budget-exceeded handoffs.
- Make dispatch acknowledgement instructions configurable in `prompts.yaml`.
- Load skills from the canonical Orchestra installation and surface load errors.

## v0.5.2 - 2026-09-29

### Features

- Add `pass_parent_context` role setting for subagents. Opted-in Pi and Hermes roles can receive a run-scoped parent context artifact via `Parent context: Read <path> before starting.` Core owns the artifact under `state/runs/<run-id>/`, supports file and stdin transport, and keeps default dispatch behavior unchanged.
- Enable `pass_parent_context` by default for configured roles.
- Report dispatch concurrency headroom in the `orch_dispatch` ack. Acks now append `dispatch concurrency: N/M available` (M = per-session concurrency limit, N = slots remaining after the current dispatch), and the `--json` ack carries integer `concurrency_slots_remaining`/`concurrency_limit`. When the dispatched run cannot be resolved to a session, the ack is unchanged.

### Fixes

- Propagate parent context to auto-verifier runs.
- Disable auto-verify by default.
- Fixed Pi footer indent and negative cost display.
- Fixed generic session message for orchestrate mode.

## v0.5.1 - 2026-09-17

- Added mode selection: off, on (tools only), and orchestrate (tools plus orchestrator skill).
- Refined subagent prompt context handling.
- Fixed missing skill fallback handling in system prompt skill injection.
- Fixed subagent report summaries being truncated.
- Clarified verifier evidence reuse and role boundaries.
- Improved handling of neutral verdict semantics in reports.
- Updated Hermes plugin behavior and documentation.

## v0.5.0 - 2026-09-09

- Added configured role skill injection into system prompts.
- Tightened planner guidance around legacy compatibility.
- Updated orchestration planning and roadmap material.

## v0.4.0 - 2026-09-07

- Improved auto-return reliability and report delivery lifecycle.
- Fixed auto-verification reservation so verifier runs are claimed atomically.
- Centralized prompt and return handling.
- Improved Pi footer and auto-return behavior.

## v0.3.0 - 2026-09-05

- Stored subagent run returns as durable artifacts.
- Added dispatch accounting for token and elapsed-time usage.
- Fixed per-run subagent accounting.
- Improved Orchestra host integrations.
- Compactly displayed Orchestra footer token counts in Pi.

## v0.2.0 - 2026-08-22

- Added `/orch off` support for toggling Orchestra tools in Pi.
- Added Codex and Qwen integration planning.
- Improved Hermes parity behavior.
- Added OpenCode plugin cleanup support.
- Updated plugin creation and orchestration guidance.

## v0.1.4 - 2026-08-22

- Clarified parallel dispatch guidance.
- Improved report return hints and incomplete handoff sequencing.
- Removed parent-context handoff after experimentation.
- Kept summary roles internal-only.
- Improved status display for waiting dependent runs.
- Added focused parent context briefing experiments.
- Exposed session terminality details in status.
- Centralized dispatch tool metadata.
- Derived package versions from git tags.

## v0.1.2 - 2026-08-15

- Aligned Orchestra host tools across supported hosts.
- Strengthened subagent orchestration guidance.
- Allowed roles without skills.
- Added OpenCode harness and host adapter support.
- Added `init all` and Hermes local configuration support.
- Added configurable role availability and role catalog updates.
- Split harness configuration from role configuration.
- Added dispatch budget controls.
- Persisted subagent return artifacts.
- Added role skill prompt injection.
- Added role environment variable support.
- Added Orchestra skill library and lean orchestration skill set.
- Added dedicated verifier and reviewer roles.
- Added per-model concurrency limits.
- Added cooperative budget handoffs.
- Added lifecycle run tracing.
- Improved status capacity feedback.
- Expanded app path handling for `~`.
- Improved Hermes plugin parity and status template support.
- Improved reliability around stale report claims and empty worker results.

## v0.1.1 - 2026-07-27

- Centralized Orchestra host formatting.

## v0.1.0 - 2026-07-27

- Completed initial Orchestra Pi MVP.
- Added MVP foundation for orchestrating subagents from a host session.

## Earlier development

- Initial project setup.
