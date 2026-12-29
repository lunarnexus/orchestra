# Orchestra Plugin Specification

## Purpose and scope

Define the features and user-visible outcomes a harness integration must provide, organized into four modules: Installation, Orchestrator, Subagent, and Live view. Different harnesses may use different APIs, commands, tools, and UI surfaces to accomplish the same functionality.

`SPEC.md` defines core functionality and guarantees. This document defines the plugin side of those contracts, native presentation, and acceptance criteria. It does not transfer core functionality into plugins.

## Responsibility boundaries

Centralize reusable functionality in core. A plugin translates native inputs, context, events, and execution into the shared contracts, and presents core-produced results through its host.

| Feature | Core responsibility | Plugin responsibility |
| --- | --- | --- |
| Discovery and help | Own supported capabilities, command metadata, role descriptions, help content, and validation. | Register native controls/tools, integrate slash commands with native Tab completion using core metadata, and present readable help. |
| Modes | Own enabled/disabled state and the resulting instructions and capabilities. | Expose native mode controls and apply core-directed tool availability and instruction changes. |
| Dispatch | Validate assignments, resolve roles, prepare context/artifacts, submit jobs, schedule dependencies, and prepare acknowledgement/guidance. | Obtain native session identity, translate assignment inputs, capture requested native context, and present acknowledgement. |
| Execution | Select eligible jobs, enforce budgets and hard timeouts, record outcomes, and resolve dependent work. | Launch through the harness API, observe completion, signal budget interventions, terminate owned execution when instructed, and provide native execution identity and transcripts. |
| Status and history | Query authoritative session-owned/global state and prepare status/history results and running-role information. | Present those results through native commands, notifications, or status surfaces. |
| Cancellation | Validate ownership, coordinate termination, and record outcomes. | Translate cancellation input and perform harness-native termination when instructed. |
| Configuration and roles | Own configuration access, role selection, validation, and supported persistence operations. | Expose supported operations through native controls; collect inputs and present results. |
| Skills | Resolve configured skills and prepare instructions or explicit errors. | Apply prepared instructions using native system-instruction APIs at the required lifecycle points. |
| Returns | Determine report eligibility, consolidate results and guidance, track pending reports and delivery acceptance. | Submit the prepared report to the originating native session and report actual native acceptance or failure. |
| Usage display | Identify the relevant jobs/native execution sessions and provide authoritative mode/job information. | Retrieve native usage and model-pricing data and display the usage estimate alongside core status. |
| Live view | Own open/close coordination policy, one-shot availability, created-viewer tracking, autoclose rules, and the concrete reason for any failure. | Resolve the job's native session source and the renderer supplied by the runtime that produced its transcript, confirm the native session path as part of dispatch, supply the read-only foreground viewer command (which can wait for the saved file to appear), resolve the explicit caller to its exact pane, create/close only the created surface with configured focus, apply the core-supplied tab title to that surface with no title logic of its own, and present the on-demand result. |
| Errors and setup checks | Validate shared configuration and core operations; prepare actionable diagnostics and failures. | Expose native installation/runtime problems and faithfully present core errors. |

Plugins must not duplicate the queue, scheduler, report assembly, role policy, or orchestration state. Shared content and capability metadata have one owner in core/config. Native command syntax and rendering belong to the plugin.

## Installation

### Installation and acceptance

- Installation identifies the intended Orchestra checkout/environment and native plugin location. Diagnostics and live checks must use that same installation.
- Tests exercise the actual native registration, user controls, event translation, rendering, and core interaction rather than only source strings.
- Connected tests cover dispatch, execution, result delivery, ownership, and recorded outcomes using real core state where practical and controlled model boundaries.
- Lifecycle tests prove the relevant overlap and native behavior; they do not assume a delivery restriction merely because the current implementation contains a guard.
- Installed-host acceptance exercises the actual installed plugin in a real host session. It confirms tool discovery, that users can find and run native controls (including through native Tab completion for slash commands), mode/skill behavior, native UI, and automatic return to the originating session with core-recorded acceptance.
- Existing live-host automation should be reused where it covers these outcomes. Headless native-host sessions can verify installed dispatch/return behavior; finding and using native controls and seeing status rendered require their own native-UI evidence. Model quality benchmarking is separate from plugin acceptance.
- Test results distinguish controlled-host coverage from installed-host evidence. Configurable prose is not pinned unless exact wording is an approved contract.

## Orchestrator

### 1. Discovery, help, and Tab completion

- **Model interface.** The plugin exposes `orch_dispatch` and `orch_status` through the harness's native tool interface. The model can discover the supported tools, their arguments, role choices, and return expectations through core-provided tool metadata.
- **User controls.** Users can discover and invoke Orchestra's supported controls directly, without asking the model, and obtain useful help. The plugin uses a native surface such as slash commands, menus, or a control panel. Help and available choices come from core rather than a separate plugin-maintained definition.
- Use native slash commands where the host supports them, and integrate with the host's Tab completion so users can discover and enter Orchestra commands and subcommands. Where slash commands are unavailable, provide equivalent native user controls.
- **Output.** User-control output is readable. Internal transport envelopes are not shown as the help, status, or error screen.

### 2. Modes and tool availability

- Users can enable or disable Orchestra for their session and see its current mode.
- The plugin applies the core's mode result to native model-tool availability and orchestrator instructions.
- User controls remain accessible while model tools are disabled.
- Marked Orchestra subagents do not expose orchestration tools or commands or start a parent core connection. Core independently rejects nested dispatch.

### 3. Dispatch and acknowledgement

- Users and models can submit an assignment with a goal and the supported optional role, task label, and additional-context inputs.
- Inputs retain their meaning: labels are not added to goals, and assignment text is data rather than shell syntax.
- Native runtime context supplies the originating session identity. Prompts and model output do not select that identity.
- An accepted assignment produces the core acknowledgement with its run/job identifiers, resolved role, session workload, applicable label, and guidance.
- A rejected assignment produces the real failure, not an acknowledgement suggesting work was accepted.
- Accepted execution continues in the background; the orchestrator does not poll to receive its result.

### 4. Status, history, and cancellation

- Users can inspect active/pending work, session/global workload, and completed outcomes using core results.
- History supports the core's optional positive limit. Role listing is read-only.
- Users can cancel an owned active run and see the resulting outcome. Foreign-session cancellation is rejected by core.
- When the host has a suitable persistent status surface, it displays mode, running-role information, and native usage estimates. Other hosts must provide an accessible native way to inspect the corresponding information.
- Status changes reflect core lifecycle updates and current native data, without a second plugin-owned lifecycle model.

### 5. Context and artifacts

- The plugin captures parent context only when core requests it for configured work.
- Pi parent context consists of user/assistant conversation text and a compact references digest of files and commands. It excludes system instructions, tool payloads, and reasoning.
- Core owns assignment/handoff artifacts and determines which upstream evidence downstream jobs receive. Plugins provide native context and transcript access, not a parallel handoff mechanism.
- Returns retain usable evidence and artifact references.

### 7. Completion and result delivery

- Core combines the relevant dispatched work and follow-ups into one report for the originating session after its outstanding work drains.
- The plugin submits that report through the native host without replacing responses, suppressing verifier findings, or inventing success.
- Reports expose the applicable responses, outcomes, evidence, failures, budget handoffs, and core guidance.
- Native submission acceptance is reported to core only after the native API accepts the report. Native failure is reported as failure.
- Within the attached session, accepted reports are not repeated in later reports.
- Delivery must respect the host's actual message-processing capabilities during idle/active turns, compaction, and session replacement. Any required waiting is coordinated by core using native facts supplied by the plugin.
- For Pi, a prepared report waits in core during native compaction and is delivered once compaction ends and the native session is available again. The plugin forwards compaction lifecycle facts; it does not maintain its own report buffer.
- Execution survival and delivery/restart recovery guarantees remain those in `SPEC.md`; this contract does not add cross-restart automatic redelivery.

### 9. Usage and cost estimates

- Native usage includes input/output and supported cache-token categories for the execution sessions identified by core.
- Pi displays an estimate using the current main-session model's native pricing applied to subagent token usage. It is not a sum of the subagents' provider bills.
- The displayed estimate reflects current native data rather than a plugin-maintained job or report cache.

## Subagent

### 6. System Prompt Skill Injection (SPSI)

- Core prepares configured role/orchestrator instructions and reports missing skills.
- Plugins apply those instructions through native system-instruction facilities rather than permanent conversation messages.
- Orchestrator instructions refresh for each applicable turn without accumulating duplicate copies. Disabling Orchestra removes its injected orchestrator instructions from subsequent turns.
- Existing host instructions are preserved, and orchestrator-only instructions are not injected into subagents.
- Instruction-resolution/application failures are visible; the plugin must not silently claim successful injection.

### 8. Errors, setup, and budgets

- Users can run setup diagnostics and see actionable configuration, installation, harness, or skill failures.
- Invalid command arguments receive useful usage/error output. Unknown operations do not produce a success-shaped response.
- A missing configured subagent skill produces a truthful failed outcome naming the missing skill, without executing that assignment in an incorrectly configured child.
- Core owns budget decisions and guidance. Execution plugins deliver native wrap-up instructions and terminate owned execution when required by core.
- Failed, cancelled, and incomplete work returns its actual outcome and available evidence.

## Live view

### 10. Subagent live view

- A user can open a read-only live view of the saved output of an Orchestra-dispatched job in their exact cmux pane. On-demand live view is offered only when the user explicitly asks for it through a native user control or through `orch_status(action="liveview", sessionId=...)`. The id names that dispatched job: either its Orchestra job id from the dispatch acknowledgement/report or its native session id identifies the same job, and a job id resolves through the configured harness mapping to that job's own native session, never the parent session shown in the report header. A native user control may omit the id, and then core applies its own default target (see `SPEC.md`, *Subagent live view*); the model tool keeps requiring `sessionId`.
- Opening uses the native session path the plugin confirms as part of dispatch (one request/response to the runtime). Automatic opening may open on that confirmed path before the saved file exists, showing that it waits for session output and then following appended output once the file is written; the plugin adds no readiness callback, scheduler, retry, or poll. On-demand viewing fails fast when the job's saved source is unreadable.
- The viewer shows saved history and follows appended messages and completed tool results within a few seconds, rendered by the native components of the runtime that produced the transcript; it does not attach another agent or modify the source session.
- The plugin resolves the caller from native context, never prompt text, never changes focus to recover, never reuses an occupied surface, and closes only the surface it created.
- Automatic opening follows the core's configuration and availability; unavailable automatic viewing is reported once per attachment without failing dispatch, and viewer failures stay independent of job success, scheduling, verification, and delivery.
- Closing a viewer never cancels execution.
- User-requested (manual) live-view tabs are never subject to autoclose; only automatically opened viewers follow the core’s autoclose policy.
- For an automatically opened viewer the core publishes each job’s completion footer as soon as that job is terminal, but releases the policy-driven close only after every job sharing the run id (including automatic verifiers and any pending/skipped/unviewed siblings) is terminal; the presentation layer therefore keeps showing a settled job’s footer while a sibling still runs, then closes only the surface the adapter created. The close decision is the run’s outcome (a hard non-success or a reported verdict failure in the run) applied to every eligible automatic viewer in that run together, so a succeeded sibling in a failed run is retained under the same policy; the presentation layer renders the generic terminal label the core publishes and adds no verdict classification of its own.

## Example implementation: Pi

### Model tools

| Tool | Result |
| --- | --- |
| `orch_dispatch` | Model-callable assignment submission. |
| `orch_status` | Model-callable help, diagnostics, status, history, roles, live view (`action="liveview"` with a `sessionId` that is a native session id or an Orchestra job id), and owned-run cancellation. |

### Native user controls

The slash commands below are one native presentation of the shared operations.

| Control | User-visible result |
| --- | --- |
| `/orch` or `/orch help` | Readable core help. |
| `/orch on` / `/orch off` | Change session mode and corresponding tool/instruction availability. |
| `/orch doctor` | Setup diagnostics. |
| `/orch status` | Active/pending work and session/global status. |
| `/orch history [N]` | Completed run history with an optional limit. |
| `/orch roles` | Read-only configured role listing. |
| `/orch do [--role ROLE] [--task-label LABEL] <goal>` | Dispatch an assignment and show its acknowledgement. |
| `/orch stop <run-id>` | Cancel an owned run and show the outcome. |
| `/orch liveview [session-id]` | Open a read-only live view of that dispatched job's saved output in the caller's exact cmux pane, on explicit user request only. The id is either the Orchestra job id (from the acknowledgement/report) or the job's native session id; both identify the same job. Omitting the id asks core for its default target, the latest subagent launch confirmed for the current attachment; when this attachment has none, the command reports that reason and opens nothing. |

Pi renders command/output entries in the native transcript and exposes mode, running roles, and usage estimates below the editor. Native notifications surface usage and connection problems. Other hosts may choose different UI surfaces while retaining the shared outcomes and core responsibilities.
