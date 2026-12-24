# Orchestra 2 Roadmap

Future work only. Completed items belong in `CHANGELOG.md`.

## TODO

- [ ] **Orchestra metrics:** track real-world verification and builder
      outcomes to assess role value beyond benchmarks; implementation and
      verification live in the `orchestra-bench` repository. See
      [metricsFeature.md](docs/research/metricsFeature.md).

### Wishlist

- [ ] **Git hooks:** configurable pre-commit/pre-merge hooks (e.g. fast
      checks or lint on agent output before it lands). Explore as a
      convenience layer alongside the `pre_merge` gate, not as a security
      boundary (agents can bypass or edit hooks; hooks live in the shared
      `.git` dir and affect the user's own checkout).
- [ ] **Git worktree isolation:** per-dispatch temporary branch + worktree
      so parallel subagents edit the same repo without interference, with
      automatic verify → merge → cleanup and one-attempt auto conflict
      resolution. Design agreed in principle; see
      `docs/roadmap-git-worktrees.md` for the full proposal. Open decision:
      whether core auto-dispatches the conflict resolver or the orchestrator
      dispatches it.

- [ ] **Review operation:** `/orch review` submits a configured review job or sequence through the normal core submission process; plugins expose the native control.
- [ ] **Role-setting controls:** `/orch roles ROLE SETTING VALUE` updates supported role settings. Core owns validation and persistence; plugins collect inputs and display results. Existing read-only role listing remains available.
- [ ] **Configuration controls:** `/orch config [KEY] [VALUE]` shows or updates supported runtime settings. Core owns configuration access, validation, and persistence; plugins expose native controls.

- [ ] **Orchestrator prompt chains:** named files containing ordered prompts, delivered one at a time as separate turns in the same orchestrator session, retaining conversation context. Initial example: `/orch plan <request>` runs create plan → simplify/minimize → check against SPEC.md, AGENTS.md, and project rules; present the result without starting implementation. Steps structure the orchestrator's work, not mandatory subagent dispatches or queue jobs. Explore simple YAML with an input placeholder; avoid a workflow language or new scheduler. Prove separate-turn delivery and define pause/resume/cancel behavior around user questions, approvals, tool execution, and asynchronous subagent returns before implementation. Start by testing the three-prompt planning chain rather than generalizing prematurely.

- [ ] **`/orch remindme` / timed wakeup:** schedule a one-shot background timer in the originating session. After the specified delay, wake the orchestrator with the chosen `reminder`; support cancellation. Explore a general agent tool and automatic attachment to dispatch runs, with completed work suppressing its reminder. Check core state before waking the model; deliver an available result instead of a redundant reminder. Keep reminders separate from hard-timeout enforcement. Decide scheduler ownership, restart behavior, and delivery guarantees before implementation.

- [ ] **Claude Code integration research:** [research brief](docs/research/claude-integration.md).

- [ ] Retry tracking: track failure-category recurrence per session in guidance; when the same category repeats, escalate the return hint from tactical (e.g. "decompose and redispatch") to evaluative ("step back, analyze against original goals, propose a new approach"). New failure handling distinct from single failures, so it qualifies as a spec addition; wording TBD.

- [ ] Investigate support for Deepseek Harness
- [ ] Investigate support for mini-swe-agent
- [ ] Investigate support for Opencode
- [ ] Investigate support for Openhands
- [ ] Investigate support for Goose 
- [ ] Investigate support for Qwen Code
- [ ] Investigate support for Cline

