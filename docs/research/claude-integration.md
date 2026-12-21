# Claude Code Integration for Orchestra — Research and Build Brief

Captured 2026-12-17 against Claude Code 2.1.346 and the public docs at
`code.claude.com/docs/en/*`. This is research, not an approved design. Every
item marked **DECISION** needs explicit owner approval before it goes into
`SPEC.md`/`SPEC_PLUGINS.md` or code (see `AGENTS.md` §2, §5). Items marked
**PROBE** are unverified and must be proven before building on them.

## Summary

Two independent integrations, in this order:

1. **Worker (Claude runs Orchestra jobs).** Feasible now. Same shape as
   `plugins/pi/worker.py`: one headless `claude -p` process per job, stream-json
   over stdio. Build and accept this first; it needs no host-side work.
2. **Host (an interactive Claude Code session is the orchestrator).** Feasible
   as a Claude Code plugin (MCP server + hooks), but four spec outcomes do not
   map cleanly: per-turn SPSI refresh/removal, idle-session report delivery
   with native acceptance, a direct-handler `/orch` command, and live view.
   Session identity for the MCP server is undocumented. Do not start the host
   until the owner decides the items below.

`SPEC.md` already lists "MCP server for Orchestra" under *Planned additions*;
the host's model tools fit that direction.

## Repository contract the integration must use

- Plugin discovery: `src/orchestra/plugins.py` — a bundle is
  `plugins/<name>/plugin.py` exposing `make_harness(plans, budget_prompt)`, and
  for live view `make_renderer()` and `native_session_id(job_id)`. Reference:
  `plugins/pi/plugin.py`.
- Harness contract: `src/orchestra/harness.py` (`Harness.execute/new_handle/
  terminate`, `Handle.on_launch`, optional `on_session_identity`, `Outcome`,
  `Budgets`, `AgentPlan`).
- Host wire contract: `src/orchestra/session.py` — one
  `python -m orchestra __session --parent-session <id>` process per attached
  native session, newline-framed JSON over stdio:
  - host → core: `request` (operations in `READ_OPERATIONS` /
    `CONTROL_OPERATIONS`), `host_event` (`available`, `agent_start`,
    `compaction_start`, `compaction_end`, …), `native_result`.
  - core → host: `reply`, `status`, `native_request` (`deliver_report`,
    `get_parent_context`).
- Command/tool metadata: `python -m orchestra tool-info` (core-owned; never a
  second list in the plugin).
- Nesting guard: `src/orchestra/dispatch_guard.py` (`ORCHESTRA_DISPATCH_BUDGET`).
- Harness config: `harnesses.yaml`; roles: `agent-catalog.yaml`.
- Reference host adapter: `plugins/pi/orchestra/index.ts` (read its header for
  the responsibilities it keeps and the ones it leaves to core).

Do not copy from `~/workspace/orchestra/` without owner approval (`AGENTS.md` §12).

## Part 1 — Worker: `plugins/claude/`

### Launch

```
claude -p --input-format stream-json --output-format stream-json --verbose \
  --session-id <uuid> --model <model> \
  --append-system-prompt-file <resolved role skill> \
  --bare --permission-mode <DECISION>
```

- `{prompt}` in the command template is rejected, as in Pi/Hermes; the
  assignment goes on stdin as data.
- `--session-id <uuid>`: Orchestra chooses the native session id, so identity
  is known before launch (like Pi's `worker_session_id`). Must be a valid UUID;
  derive deterministically from the job id or record the mapping.
- `--append-system-prompt-file`: role skills go to the native system prompt,
  never the transcript (satisfies SPSI on the worker side). Multiple skills:
  concatenate into one file per job, or **PROBE** whether the flag repeats.
- `--bare`: skips plugin/settings hooks, CLAUDE.md discovery and plugin sync,
  so a worker cannot load the Orchestra host plugin (nesting) and runs
  reproducibly. Auth under `--bare` is only `ANTHROPIC_API_KEY` or an
  `apiKeyHelper` via `--settings` (OAuth/keychain are not read). **DECISION:**
  `--bare` with API-key auth, or non-bare with `--setting-sources ""` plus
  `--strict-mcp-config` and the user's normal login. Either way also set
  `ORCHESTRA_DISPATCH_BUDGET` via `mark_child_dispatch_env`.
- Permission mode: headless workers cannot answer prompts.
  `--permission-prompts none` denies anything that would prompt. **DECISION:**
  which mode (`acceptEdits`, `auto`, `dontAsk`, `bypassPermissions`) and any
  `--allowed-tools`/`--disallowed-tools` set, per role or global.
- Note: `-p` skips the workspace-trust dialog; jobs run in directories the
  owner trusts.

### Protocol facts (documented)

- Final `result` message: `type: "result"`, `subtype` (`success`,
  `error_during_execution`, `error_max_turns`, `error_max_budget_usd`, …),
  `result` (text; null on errors), `is_error`, `num_turns`, `session_id`,
  `total_cost_usd`, `usage` (`input_tokens`, `output_tokens`,
  `cache_creation_input_tokens`, `cache_read_input_tokens`), `model_usage`
  (camelCase, includes subagents), `stop_reason`, `duration_ms`. Find it by
  `type`; a task notification can follow it. Field names are from the SDK
  `ResultMessage`; **PROBE** that the CLI stream uses the same names.
- `--max-turns` is a hard native cap (`error_max_turns`). Orchestra's turn
  limit is cooperative; do not map it onto `--max-turns` (same rule as Hermes).
  A larger native cap as a backstop is acceptable.
- Transcript: `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl` (every
  non-alphanumeric char of the absolute cwd → `-`; >200 chars truncated with a
  hash; `$CLAUDE_CONFIG_DIR/projects/` when set). Report it as
  `Outcome.transcript` and via `on_session_identity`. The JSONL line schema is
  undocumented; treat it as opaque except where a probe proves a field.
- SIGINT ends the turn; SIGTERM exits 143 with no `result`.
- `system`/`init` event carries a `capabilities` array (e.g.
  `interrupt_receipt_v1`, `interrupt_cancel_queued_v1`).

### PROBES before writing the worker

1. Exact stdin user-message line. SDK shape is
   `{"type":"user","message":{"role":"user","content":"..."},"parent_tool_use_id":null}`;
   prove it on the CLI.
2. Interrupt: exact `control_request` shape (believed
   `{"type":"control_request","request_id":"…","request":{"subtype":"interrupt"}}`,
   unconfirmed) and the resulting `result`. Cooperative cancel must keep the
   partial result; the hard stop kills the process group (`terminate_group`).
3. Budget wrap-up (Pi's `steer`): whether a user message written to stdin
   mid-turn reaches the running turn or waits for the turn to end. Docs only
   say a queued message "stays queued and starts a new turn". If it cannot
   steer mid-turn, present the gap and options (SIGINT then a wrap-up turn on
   the same session, or accept turn-boundary steering) for owner decision.
4. Turn counting: which stream events count as assistant turns for the
   cooperative turn limit (Pi counts assistant turns).
5. Result field names on the CLI stream (above).

### Worker acceptance (per `SPEC_PLUGINS.md` "Installation and acceptance")

- Controlled-model test is hard for Claude (the CLI talks to the Anthropic API).
  **DECISION:** real API calls behind an opt-in env var (like
  `ORCHESTRA_HERMES_INTEGRATION`), or `ANTHROPIC_BASE_URL` pointed at a
  loopback mock — **PROBE** that the CLI honors it with an API key.
- One real-dispatcher journey: job reaches a persisted `succeeded`, response
  recorded, transcript path recorded, usage read; plus a missing-skill failure,
  a cooperative budget wrap-up, a cancel, and a hard timeout.
- Opt-in tests must be run and reported; a skip is not a pass.

## Part 2 — Host: Claude Code plugin

### Packaging (documented)

A Claude Code plugin directory, loaded with `--plugin-dir` in development and
installable through a marketplace:

```
plugins/claude/host/
  .claude-plugin/plugin.json      # name required; userConfig optional
  .mcp.json                       # Orchestra MCP server (stdio)
  hooks/hooks.json                # lifecycle hooks
  commands/ or skills/            # /orch (see DECISION 3)
```

- `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}`, `${CLAUDE_PROJECT_DIR}` are
  substituted in hook/MCP commands and exported to hook and MCP processes.
- Plugin MCP tools are named `mcp__plugin_<plugin>_<server>__<tool>`; hook
  matchers written as `mcp__<server>__.*` do not match plugin-bundled servers.
- `claude plugin validate <dir>` checks the manifest.
- Pin the Orchestra checkout the same way Pi/Hermes do (install record or
  `userConfig` of type `directory`); fail closed with a readable cause, no
  ambient Python.

### Feature mapping

| `SPEC_PLUGINS.md` outcome | Claude Code mechanism | Status |
|---|---|---|
| Model tools `orch_dispatch`, `orch_status` | Plugin MCP server built from `tool-info` | OK |
| Mode on/off tool availability | MCP `notifications/tools/list_changed` (supported interactively; in `-p`/SDK only the tool list refreshes) | OK |
| Originating session identity | Hooks: `session_id` on stdin (documented). MCP server: nothing documented | **PROBE + DECISION 1** |
| Core connection per session | MCP server process is per Claude session; it can own the `__session` child | OK, but see `/clear` below |
| Compaction lifecycle | `PreCompact` → `compaction_start`; `PostCompact` → `compaction_end` | OK |
| Session teardown | `SessionEnd` (reasons `clear`, `resume`, `logout`, `prompt_input_exit`, `other`; 1.5 s default budget) | OK |
| Parent context | `transcript_path` from hook input; JSONL format undocumented | OK, fragile |
| Orchestrator SPSI, refreshed per turn, removed on off | No hook alters the system prompt; system prompt is snapshotted per conversation until compaction (`--system-prompt-snapshot`). `additionalContext` is a one-shot system reminder kept in the transcript | **Spec conflict — DECISION 2** |
| `/orch` user controls with direct output | Plugin commands/skills expand to prompts for the model; no code handler | **Gap — DECISION 3** |
| Report delivery to an idle session + native acceptance | Several partial mechanisms, none with an acceptance signal | **DECISION 4** |
| Status surface (mode, running roles, usage) | `statusLine` is user/project settings only; not shippable by a plugin. Stdin has `session_id`, `cost`, `context_window` | Manual setup or `/orch status` only |
| Usage estimate | Worker `result.total_cost_usd`/`usage`, read from core-recorded jobs | OK (Claude gives cost directly; Pi's main-model-pricing formula does not apply) |
| Live view | No native read-only Claude transcript renderer | **Gap — DECISION 5** |
| Nesting (marked children expose nothing) | Workers run `--bare`; MCP server and hooks also check `ORCHESTRA_DISPATCH_BUDGET` and register nothing | OK |

### DECISION 1 — session identity for the MCP server

The spec requires identity from native runtime context, never prompt text.

- Documented: every hook receives `session_id` on stdin.
- Undocumented: processes spawned by Claude Code (observed for Bash-tool
  children) carry `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`. **PROBE** whether
  plugin MCP stdio servers receive them.
- `/clear` starts a new `session_id` inside the same Claude process, so the
  MCP server's identity can change without a restart. `SessionStart`
  (`source: clear`) and `SessionEnd` (`reason: clear`) fire; the plugin must
  rebind its core connection on that boundary.

Options to present: (a) undocumented env var, if the probe passes, with the
risk stated; (b) a `SessionStart` hook publishes `session_id` keyed on the
Claude process to `${CLAUDE_PLUGIN_DATA}` and the MCP server reads it — native
identity, but a plugin-owned handoff file; (c) route identity-bearing calls
through hooks only.

### DECISION 2 — orchestrator SPSI semantics

Required by spec: native system instructions, refreshed each turn, no
duplicates, removed on off. Claude Code offers:

- MCP server `instructions` (delivered on connect).
- `SessionStart` `additionalContext` (re-fires on `startup`, `resume`,
  `clear`, `compact`), placed as a system reminder before the first prompt.
- `UserPromptSubmit` `additionalContext` each turn — accumulates copies in the
  transcript (violates "no duplicates").
- Launch-time `--append-system-prompt` — fixed for the conversation.

None removes instructions on off; already-injected reminders stay in the
transcript until compaction. Present options (e.g. SessionStart injection +
an explicit "Orchestra disabled" reminder on off) and get an owner ruling on
whether a `SPEC_PLUGINS.md` exception for Claude is acceptable.

### DECISION 3 — `/orch` command UX

Plugin commands only expand into prompts; the model then calls `orch_status`
(costs a model turn, not deterministic). Alternatives to evaluate with a
probe: a `UserPromptSubmit` or `UserPromptExpansion` hook that intercepts
`/orch …`, calls core, and returns `{"decision":"block","reason":<core text>,
"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","suppressOriginalPrompt":true}}`.
**PROBE** how `reason` is displayed and whether blocked prompts still land in
the transcript (docs say they do). Completion is limited to command names.

### DECISION 4 — report delivery

Core emits `deliver_report` when the session's work drains; the plugin must
put it into the originating session and report real acceptance.

| Mechanism | What the docs say | Problems |
|---|---|---|
| `asyncRewake` command hook | "An `asyncRewake` hook that exits with code 2 wakes an idle session immediately"; stderr shown to Claude as a system reminder; receives hook stdin incl. `session_id` | `timeout` is enforced (command default 600 s) so long runs need re-arming; whether it starts a model turn is not stated; one process per execution |
| Channels (`experimental: {"claude/channel": {}}`, `notifications/claude/channel`) | Push into a running session as `<channel source=…>` | Research preview: Anthropic allowlist or org `allowedChannelPlugins`; dev flag `--dangerously-load-development-channels` otherwise; ignored with `-p`/SDK; no acknowledgment; idle wake not stated |
| Plugin monitors (`experimental.monitors`) | Background command per session; output "reaches Claude as notifications" | Experimental; not in `-p`; idle wake, line framing, and session id not documented |
| MCP events (`CLAUDE_CODE_EXPERIMENTAL_MCP_EVENTS=1`) | Claude subscribes and "start[s] working when it arrives" | Public beta; v2.1.345+, Pro/Max/Ultra claude.ai login, interactive only, protocol rev 2026-07-28; wire format undocumented |

None provides native acceptance. The only evidence available is the report
appearing in the session transcript (`transcript_path`). Present the options
and an acceptance rule for owner decision; do not ack on "process exited".
Compaction deferral stays core-owned via `PreCompact`/`PostCompact` facts.

### DECISION 5 — live view

Claude has no read-only follower for its JSONL transcript (`--resume` attaches
a live agent, which the spec forbids). Options: defer live view for Claude, or
build a renderer (new scope). Owner decides; do not silently drop it.

## Build order for the implementing agent

1. Run worker PROBES 1–5; report results with evidence. Owner decides auth,
   permission mode, and test model boundary.
2. Build `plugins/claude/plugin.py` + `worker.py` + `harnesses.yaml` entry;
   pass the real-dispatcher journey. Commit; show the diff.
3. Run host PROBES (identity env in MCP server, `/clear` rebinding,
   `asyncRewake` wake + timeout, `/orch` hook interception). Present
   DECISIONS 1–5 with evidence.
4. Only after decisions: build the host plugin, smallest path first — MCP
   tools + identity + `__session` connection + dispatch/ack, then report
   delivery, then mode/SPSI, then compaction, parent context, status.
5. Installed-host acceptance in a real `claude` session loaded with
   `--plugin-dir`, reported separately from controlled tests.

## Rules carried from the Hermes review

- Commit after each logical step; no multi-day uncommitted work.
- Get the main success path working and tested on the real host before any
  defensive hardening.
- The plan lists ordered steps with acceptance; constraints live in one
  section, not repeated in every item.
- Code comments explain code, not contract narrative.
- The opt-in real-host tests are the gate; a default-suite pass is not.

## Sources

- https://code.claude.com/docs/en/hooks
- https://code.claude.com/docs/en/plugins-reference
- https://code.claude.com/docs/en/plugins/components
- https://code.claude.com/docs/en/channels , /channels-reference
- https://code.claude.com/docs/en/mcp
- https://code.claude.com/docs/en/headless , /cli-reference
- https://code.claude.com/docs/en/statusline
- https://code.claude.com/docs/en/agent-sdk/overview , /python , /sessions ,
  /cost-tracking , /streaming-vs-single-mode
- `claude --help` (2.1.346)
