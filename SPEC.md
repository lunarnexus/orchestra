# Orchestra 2 Specification

## Purpose

Orchestra accepts any job supported by a harness plugin, determines its configured prerequisites and follow-ups, executes the work, passes artifacts/data/context between jobs, and returns results to the calling orchestrator session. Subagent dispatch is a supported job type.

The orchestrator submits the assignment. Orchestra handles its internal multi-job sequence without requiring the orchestrator to submit each step.

Build cleanly in `~/workspace/orchestra2/`, one module at a time. Retain all existing Orchestra functionality wherever possible. Copying, adapting, or importing any code or configuration from `~/workspace/orchestra/` requires explicit owner approval for the proposed reuse. Nothing from that project is pre-approved. The finished product must include the agreed functionality, not a reduced MVP. Ask the owner before removing or changing existing functionality that cannot be retained.

Use the simplest, minimal solution that satisfies the agreed requirements. Include only explicitly agreed functionality. Ask the owner in conversation before adding functionality or choosing behavior that requires their decision; record only the agreed answer in this specification.

## Core capabilities and plugin boundary

Core owns reusable functionality, authoritative data, validation, configuration, and orchestration decisions. Plugins translate native inputs/events and present core-produced results. `SPEC_PLUGINS.md` defines their native interfaces, user-visible outcomes, and acceptance criteria.

### Dispatch

Assignments enter through plugin-exposed model tools or user controls. Core owns their submission semantics; native names, syntax, completion, and rendering are defined in `SPEC_PLUGINS.md`.

An agent assignment supplies a goal, scope, boundaries, stop condition, expected return, and relevant prior evidence. Role, additional context, and a short task label can be supplied. When a role is omitted, Orchestra uses the configured default. Role selection uses configured enabled roles.

Detailed assignment material can be provided through artifact references rather than copied into the tool call.

Core prepares the dispatch acknowledgement and guidance; the plugin presents them through its native interface. Accepted execution continues in the background. After all jobs dispatched by the originating session finish, Orchestra sends that session one return prompt containing the return data from all dispatched jobs, including jobs created by Submit. The orchestrator does not poll or manage the internal sequence.

Manual operations and automatic follow-ups use the same core submission process.

### Management and session capabilities

Core provides the following shared functionality to plugins:
- Authoritative help content, supported-capability/command metadata, tool descriptions, and argument/role choices. Plugins render help and translate this metadata into native discovery and completion.
- Setup diagnostics and actionable validation errors.
- Active-job status and completed-job history, with an optional history limit; active work is labeled for humans as `Dispatched`, a display-only label that does not change the authoritative queue state or lifecycle events.
- Role listing; the model-callable role listing is read-only.
- Cancellation of an active job owned by the current session.
- Read-only live viewing of a session's saved output, opened only on an explicit user request (see *Subagent live view*).
- Session modes: off and on. With the tools enabled, configured role skills are available to dispatched subagents; if the orchestrator role has a configured skill, it is injected for the orchestrator session.

Plugins invoke these core capabilities rather than implementing their own role/configuration policy, history queries, status calculations, or mode state. Core owns validation and any supported persistence; the plugin owns native input and presentation.

### Returns

Core owns report content and eligibility; plugins deliver prepared reports to the originating native session and report actual acceptance or failure, as specified in `SPEC_PLUGINS.md`. Core retains prepared reports while native delivery is unavailable and releases them when the plugin reports the required availability; plugins supply lifecycle facts rather than maintaining a second report queue.

Return compact status, verdict, agent response, relevant evidence, and next action. Include changed files, exact commands and their results, reused evidence with artifact/command references, updated artifacts, findings, blockers, and risks when relevant. Findings include enough location, impact, and supporting evidence to be actionable. Omit empty fields and unnecessary narrative.

Detailed evidence belongs in the assigned artifact. Incomplete and failed returns identify completed work, current state, blockers, evidence locations, and where continuation should begin.

## Modules

### Harness plugins

This is the contract core depends on, not a transfer of core responsibilities to plugins. `SPEC_PLUGINS.md` defines plugin obligations and visible acceptance outcomes. Core remains responsible for submission, state, scheduling, budgets, report assembly, help, configuration, and generic guidance.

Provide one shared execution contract for anything the dispatcher can execute, including Pi and Hermes. Each integration is one plugin that handles execution and its supported host functions.

- Implements runtime-specific launch, completion observation, cancellation, and return handling. Launches commands with argv; assignment text is data, not shell syntax.
- Translates supported native commands, tools, context, UI, and messages into consistent Orchestra requests and responses.

- Obtains the calling session identity from runtime context, never prompt text. Cancellation and delivery are restricted to the owning session.
- Provides a consistent interface for Orchestra to retrieve native session logs and transcripts; the plugin translates harness-specific storage and formats.
- Captures parent context when requested by configuration.
- Applies SPSI through host-specific functions.
- Returns dispatch/status responses and guidance.
- Delivers completed results to the calling orchestrator session.

Pi and Hermes plugins expose the same core functionality while handling their own native interfaces. Command/tool presentation and UX belong in the harness plugins and may differ between harnesses. Shared behavior remains available through consistent core operations.

### Submit

The single submission entry point for every job: plugin-exposed user controls and model tools, automatic follow-ups such as `auto_verify`, and orchestrator-requested retries or continuations. Prepares jobs and determines their configured sequences.

- Validates the submitted assignment.
- Consults configuration and the agent catalog.
- Resolves the role when unspecified.
- Determines parent-context and SPSI requirements.
- Prepares assignment artifacts, context, and prompts.
- Determines prerequisite and follow-up jobs.
- Sets dependencies and specifies which upstream artifacts, data, context, and responses downstream jobs receive.
- Submits every additional job through Submit, with its own normal processing.

Submit owns configured automation. It does not ask the orchestrator to launch a predetermined follow-up.

### Job queue

Tracks jobs and schedules them according to dependencies, prerequisites, and concurrency limits.

- Accepts any job supported by a harness plugin, including agent jobs.
- Tracks submitted jobs and their outcomes.
- Allows dispatch only when all prerequisites and concurrency requirements are satisfied.
- Records sequence numbers and dependency links to show and verify each job chain.
- Uses completed outcomes to determine which dependent jobs can run.

Submit creates prerequisite/follow-up jobs. The queue determines when they can execute.

### Dispatcher

Executes the job selected by the queue through the shared harness plugin contract.

- Executes supported job types through plugins, including subagent dispatch.
- Uses a consistent interface regardless of the selected runtime.
- Observes job completion.
- Enforces hard execution timeouts separately from soft-time and turn budgets. Cancellation and hard timeout terminate owned execution, including its process group where applicable.
- Captures execution errors, agent responses, and artifacts.
- Returns the outcome for queue tracking and result preparation.

Runtime-specific launch and return behavior belongs in plugins, not special Pi/Hermes branches in the dispatcher.

### Artifacts/context

Prepares and passes assignments, evidence, data, context, and returns.

- Supports explicit handoffs between jobs.
- Passes an upstream return to downstream verification or review without routing it through the orchestrator first.
- Captures parent context only when opted in; stores it as an artifact and passes its reference.
- Keeps a readable record of the assignment sent and complete response received, without prescribing separate files or directory structures. Retrieves native harness logs through the harness plugin.
- Preserves completed work and continuation information in handoff artifacts.

### Results

Prepares the return to the originating orchestrator.

- Interprets job results and prepares compact responses.
- Combines relevant results from a workflow sequence.
- Includes agent responses and artifact references.
- Includes errors, incomplete work, and applicable guidance.
- Presents builder and verifier conclusions together without hiding findings or disagreement.

Results reports what happened. Submit handles configured follow-up submission; guidance advises the orchestrator.

### Guidance

Selects configured advice for acknowledgements and returns.

- Success: advance using the result; trust the evidence and do not repeat the work or retest unnecessarily.
- Incomplete work: return the handoff to the orchestrator so it can choose the next action while preserving completed work.
- Failure: inspect the failed evidence and decide how to proceed.
- Builder failure: return the failure and evidence to the orchestrator for its decision; do not run verification.
- Turn/time budget exceeded: split remaining work into smaller assignments and resubmit without repeating completed work.
- Builder verified successfully: present the builder response and verification agreement.

Guidance does not decide job state or schedule work.

### SPSI

Core resolves configured role skills, reports missing skills clearly, and prepares instructions. Plugins apply the prepared instructions through native system-instruction facilities as defined in `SPEC_PLUGINS.md`, not persistent conversation messages. Context/evidence passing and role instruction injection remain distinct functions.

Orchestra skills come in two layers: **operational skills** (`orch-*`) teach a role how to use Orchestra — dispatch, handoff, artifact, and return contracts — and **knowledge skills** teach a role its discipline method (planning, building, verifying, reviewing, security). The catalog configures which skills each role loads. Harness-native skill loading is user-owned customization; Orchestra does not manage it.

### Config and catalog

Parse and expose runtime configuration, prompt/guidance text, workflow definitions, and the agent catalog.

- Configuration determines automatic behavior, context passing, SPSI requirements, and configured limits.
- The catalog supplies roles and agent/harness selections, including an explicit default role and enabled, disabled, or automation-only role modes. Each role supplies a `dispatch_hint`: its agent-facing capabilities, boundaries, and response expectations, rendered into the assignment prompt in place of a separately appended generic return format.

### Subagent live view

A core `LiveView` coordinator owns the shared policy for read-only live viewing of a session's saved output. It keeps configuration, one-shot availability, the open path used by both automatic and user-requested viewing, created-viewer tracking, and terminal-outcome closure together. The coordinator contains no harness-specific rendering and no cmux commands; those live behind two small adapter contracts so the same policy can drive any harness.

- **Renderer adapter (harness):** resolves a native session to a readable saved source (tolerating one that is not readable yet), and supplies the read-only foreground viewer command that follows saved messages and completed tool results.
- **Presentation adapter (cmux):** requires `CMUX_WORKSPACE_ID` and `CMUX_SURFACE_ID`, performs one bounded `cmux identify` check that resolves the explicit caller to its exact pane, creates one fresh surface in that pane with the configured focus, and closes only a surface the coordinator created (tracked by its stable identity). It never reuses an occupied surface, changes focus to recover, classifies the transport, retries, or falls back to a focused surface.
- **Tab title (core-owned):** the core composes each viewer's human tab title and hands it to the presentation adapter, which applies it to the exact surface it created and performs no role or task lookup of its own. The title is `role · task`, where `task` is the dispatch `taskLabel` when one was supplied (preserved whole) and otherwise the assignment goal's first line shortened for display. The title never embeds a session or job id; a known job and its automatic verifier share one task name and differ only by role. A title that fails to apply never orphans the created surface and never fails the open.

Availability is evaluated once per originating attachment during session initialization, before the first model turn, using the cmux caller context and presentation-control check. The cached result is returned through the existing initialization response. The agent-facing `orch_status` tool includes the `liveview` action and its descriptions only when available. Manual `/orch liveview` remains available independently of automatic-opening configuration. Unavailable means no open is attempted, automatic opening reports once per attachment rather than per job, and requested opening returns the concrete reason immediately. Later operation failures are reported truthfully and stay independent of job execution.

As part of dispatch, the harness confirms the subagent's native session source path through a single request/response to the runtime rather than a new lifecycle mechanism. Automatic opening uses that confirmed path and runs the child as a foreground viewer process; the coordinator may open the viewer before the saved file exists, in which case the viewer shows that it is waiting for session output and its existing follower renders appended messages and completed tool results once the file is written. The same session is never opened twice, and no separate readiness callback, scheduler, retry, or poll loop is added. On-demand viewing stays fail-fast: a missing or unreadable source is reported immediately rather than opened as a waiting viewer.

Autoclose applies only to viewers opened automatically as part of dispatch; a user-requested (manual) viewer is never subject to autoclose regardless of `liveview_autoclose` or `liveview_autoclose_error`. Autoclose is further bounded to created-surface ownership and to the connected originating session; closing a viewer never cancels execution and there is no cross-restart autoclose guarantee. `liveview_autoclose` is the master switch: when unset nothing autocloses, including errors regardless of `liveview_autoclose_error`; when set, a run whose outcome is a success closes its automatic viewers, and a run whose outcome is a failure closes them only if `liveview_autoclose_error` is also set. Each job's completion footer is published as soon as that job reaches a terminal outcome and reflects that job's own outcome (a succeeded job whose sibling failed is not relabelled), but the policy-driven closure of automatic viewers is released only once every job sharing its run id has reached a terminal outcome (the builder and its automatic verifier, and any pending, skipped, or unviewed sibling, all count). The run's outcome then drives the close policy for every eligible automatic viewer in that run together, so a succeeded builder whose automatic verifier failed is retained alongside it (with `liveview_autoclose_error` unset) rather than closing while its failing sibling stays open. A run counts as a failure when it holds any hard non-success or any reported verdict failure (see the reported-failure pattern below); a job whose recorded failure category is `budget_exhausted` is not a retention reason, and neither are the skips its failure cascades (a skipped job is retained only through a non-budget failed prerequisite). Runs are grouped solely by run id, so an unrelated run never blocks another's closure and this is not a whole-session return/report barrier.

A single shared guidance parser checks each line of a job's authoritative final answer for a verdict mention paired with a `fail*` token, case-insensitively. Both must appear on the same line. If the line begins with a parseable success verdict, the rest of that line does not override it: `**Verdict: PASS** — 1 failed` remains a pass. A separate failing line such as `## Verification Verdict: FAILED` still counts. If no line reports a failure, the first colon verdict determines the result: an absent, neutral, or success verdict does not report a failure; any other value does. The check reads only the job's own resolved final answer through the existing report path, never native tool output or surrounding context. It is a narrow, owner-approved reported-verdict heuristic used for the advisory report category (it can widen the existing `verification_disagreement` detection to heading-style forms) and for the live-view footer and run-retention decision above; it is not an authoritative classifier and never changes a queue status, an outcome, dependency release, submit behavior, auto-verify, report acceptance, execution categorization, or any execution/verification semantics. A succeeded job reporting such a failure keeps its queue status unchanged and is shown in the viewer footer under a distinct generic terminal label (`Reported failure`) that is separate from the process status label; a missing verdict keeps the existing behavior.

On-demand viewing is invoked through the shared core operation and presented by plugins as `orch_status(action="liveview", sessionId=...)` and `/orch liveview [session-id]`, used only when the user explicitly asks. The session id accepts a native session id or an Orchestra job id from the acknowledgement/report; a job id resolves through the configured harness mapping to that subagent's native session, never the parent session shown in the report header. An omitted slash id selects the core-owned default: the latest subagent launch confirmed for the current attachment, tracked independently of automatic opening and still eligible after that subagent has completed. When this attachment has no confirmed launch, the request reports that concrete reason instead of opening a viewer. An explicit id always resolves as above, and the agent-facing tool keeps requiring `sessionId`. It remains available even when automatic opening is disabled. Automatic opening, when enabled, opens once for each actually started subagent (including automatic verifiers, not queued jobs). `liveview_enabled`, `liveview_follow_focus`, `liveview_autoclose`, and `liveview_autoclose_error` parse as strict top-level booleans in the runtime config and remain editable.

## Program flow

### Normal submission and execution

1. The orchestrator calls a tool or the user invokes a command.
2. The harness plugin translates the request and supplies the originating session to Submit.
3. Submit resolves configuration, role, context, SPSI, assignment requirements, prerequisites, and follow-ups.
4. Submit sends the jobs and their dependencies to the queue. Additional jobs go through Submit with their own normal processing.
5. The harness plugin returns the acknowledgement and guidance.
6. The queue schedules eligible work under dependency and concurrency requirements.
7. The dispatcher executes the selected job through its plugin and observes completion.
8. The completed outcome, response, and artifacts return for queue tracking.
9. Dependent jobs receive their required upstream inputs and execute through the same path.
10. Once all jobs dispatched by the originating session have finished, results combines their return data and guidance into one return prompt. Waiting prerequisites and follow-ups remain outstanding work.
11. The harness plugin delivers that single prompt to the originating orchestrator session.

### Automatic verification

1. Submit receives builder job A.
2. With `auto_verify` enabled, Submit invokes the ordinary verification submission operation for A.
3. Verification job B goes through Submit with its own normal processing.
4. B is queued with a dependency on A's successful completion and the assignment/return/artifact requirements needed to verify A.
5. A executes and returns.
6. B receives A's return data and executes after A succeeds.
7. Results includes the builder response and verifier conclusion in the originating session's single return prompt after all its dispatched jobs finish.

Orchestra alone submits automatic verification; the orchestrator does not dispatch the verifier. With `auto_verify` disabled, the orchestrator trusts the builder’s successful report without additional verification. With it enabled, verification starts only after builder success, and the orchestrator uses the combined builder/verifier result. Verification jobs do not trigger further verification. Failure investigation remains an orchestrator decision based on the returned evidence.

### Budget exhaustion

1. A subagent exceeds its turn or time budget.
2. Budget guidance tells it to stop the assignment and produce a continuation handoff.
3. The return preserves completed work, evidence, current state, and remaining work. The delivered report presents the recorded budget failure and the continuation handoff without the worker’s standalone `Task status` line, which is not a second verdict; raw transcripts and artifacts keep it.
4. Results returns the incomplete outcome and guidance to the orchestrator.
5. The orchestrator can split the remaining work into smaller assignments and resubmit.

## Error responsibilities

- The module/plugin encountering an error detects and reports it.
- Dispatcher captures execution failures and return data.
- Queue tracks the outcome and its dependency consequences.
- Failed or incomplete assignments return to the orchestrator; automatic recovery is deferred. Submit continues to handle configured follow-ups such as verification.
- Results exposes the failure and available evidence.
- Guidance advises the orchestrator when judgment, decomposition, or resubmission is needed.

When a dispatcher dies, Orchestra terminates its surviving owned execution and records unfinished work as failed, preserving available evidence and resolving dependent jobs. Originating-session death alone does not stop healthy execution.

Predetermined follow-ups remain inside Orchestra. Decisions requiring the orchestrator return to it with evidence and guidance.

## Delegation behavior

While Orchestra is enabled, delegation is the default. Offload executable work and its detailed context to subagents wherever possible. Dispatch independent, unblocked slices in parallel. The orchestrator owns coordination, dependency ordering, decisions, and integration of returned results; it does not duplicate delegated work.

- Inspect the whole request for independent slices and dependencies.
- Submit independent work in parallel and respect dependency order.
- Dispatch transfers ownership of the assigned scope; the parent does not duplicate that work.
- Trust successful returns. Return unsuccessful evidence to the orchestrator for follow-up or a user decision.

## Plugin extensibility

Keep job coordination independent of how execution is displayed or controlled. The module boundaries must preserve the possibility of interactive Pi execution, a visible cmux pane/tab, and later terminal attachment through suitable plugins.

## Tests

Core tests protect shared functionality and contracts. Plugin-specific and installed-host acceptance criteria are defined in `SPEC_PLUGINS.md`; controlled-host tests and installed-host evidence are reported separately.

- Test each module individually through real functions and data.
- Test complete dispatch, dependency, execution, handoff, follow-up, and return journeys.
- Verify that manual and automatic operations use the same submission process.
- Verify that every job goes through Submit, including internally submitted jobs, and receives its own normal processing.
- Cover subagent success, errors, and incomplete returns.
- Cover budget handoffs and preservation of completed work.
- Cover builder/verifier results and guidance.
- Use real LLM calls whenever possible. Model variability must not break Orchestra's functions or lose their outcomes.
- Do not pin configuration settings or prompt-catalog wording. Changing those values must not fail tests simply because they changed.

## Install/update design review

Reassess installation and updates before implementing them. The existing design is not assumed to be correct.

## Technical debt

These items must be addressed later; their design is not specified here:
- Pruning: cleanup of retained job state and artifacts.
- Debug: diagnostic inspection and debug bundles.
- Fallback: configured alternative execution when the selected runtime cannot run the job.
- Bounded recovery (deferred): preserve one shared recovery budget per original assignment and insert recovery through Submit before waiting dependents. Design this later; it is not part of current implementation.
- Delivery/restart recovery: define failure scenarios and expected behavior before designing recovery. Cover originating-session death or reload, failed return delivery, and Orchestra restarting while jobs are running or results await delivery. The expected baseline is that jobs continue and finish if the originating orchestration session dies, and their status/results can be checked later. Automatic redelivery and other recovery behavior require further definition.

## Failure handling

For now, failed or incomplete assignments return to the orchestrator without automatic retry or continuation. Success-dependent jobs are skipped so the session can finish and deliver its single return prompt. A failed or incomplete builder is not verified.

Select the return hint by failure mode:
- Turn/time limit exceeded: preserve completed work and provide a handoff; advise the orchestrator to split the remaining task into smaller assignments and resubmit.
- Hard failure: return the failure and available evidence for the orchestrator's decision or user input.

Define additional failure modes only when their handling differs. Keep underlying error details as evidence, not extra failure categories.

## Complexity standard

Before adding functionality, schema, data, or function paths, identify the agreed behavior it enables and what would fail or work differently without it. If it adds no concrete value or behavioral difference, leave it out.

## Agent-facing instructions

Each instruction has one owner. The catalog supplies configuration; a role's `dispatch_hint` is that role's single agent-facing rendering, and the generic return-format contract is no longer appended separately.

| Type | Responsibility |
| --- | --- |
| Role descriptions | A role's `dispatch_hint`: present capabilities, boundaries, and response expectations, generated from catalog configuration. |
| Tool instructions | Core/config owns operation usage, inputs, returns, and role descriptions; plugins translate them into native tool registration and presentation. |
| Skills | Define working methods, judgment, and evidence standards. |
| Dispatch acknowledgement | Confirm acceptance and automatic completion. |
| Return guidance | Advise the orchestrator based on the completed outcome. |
| Budget intervention | Tell the subagent to stop and produce a handoff. |
| Return requirements | Specify the result and evidence the assignment must provide. |

### Generic guidance

Guidance uses configured **scenario conditions → instruction templates** against structured job/session facts.

Adding a scenario using existing facts requires configuration only—not new dispatcher, Results, or plugin branches. Match precedence is explicit so scenarios do not produce conflicting instructions.

Guidance selects advice; Submit and the queue control execution. Skills own methodology. Harness plugins deliver instructions without redefining them.

Future task-list guidance uses tracked task state and dependencies, not inferred progress.

## Planned additions

- MCP server for Orchestra.
- Simple, anonymous telemetry that users can opt out of.

## Wishlist

- Git integration.
- cmux UI/UX integration.
