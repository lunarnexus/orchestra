# Orchestra

Orchestra is an orchestration layer focused on the benchmark prooven benefits of subagents.  Orchestra is meant to be agent agnostic, but early development is mainly on Pi and Hermes.

It grew out of trying to improve quality, cost, speed, and main-session context
use through parallel execution, concise handoffs, context engineering, and
specialized model roles. The idea is to keep a capable main-session model
focused on orchestration and planning while offloading work to local or cheaper
subagent models, not to assume that every task benefits from more agents.

## Benefits and drawbacks

**Benefits**

- **Main-session context preservation:** offload detailed work and bring back
  concise handoffs instead of filling the main session with every intermediate step.
- **Specialized model roles:** choose different models and instructions for
  building, research, review, and verification.
- **Background execution:** dispatch independent work in parallel and keep
  working in the main session; results return automatically.
- **SPSI (System Prompt Skill Injection):** configured Orchestra skills are
  injected into the system prompt each turn rather than stored as conversation
  messages that can be compacted away.
- **RPH (Return Prompt Hints):** configured guidance accompanies returned results
  to suggest the next step without forcing the subagent's response into a rigid schema.

**Drawbacks**

- Orchestration can spend more total tokens and time. Offloading to cheaper or
  local models is where the cost argument makes the most sense.
- Handoffs and coordination add overhead; small tasks may be better done directly.
- More agents do not guarantee better results. Model selection, assignment
  quality, and available parallel capacity affect whether delegation pays off.

## Quick start

Requires Python 3.11+ and [Pi](https://pi.dev) with a configured model provider.

1. In this checkout's `agent-catalog.yaml`, set the subagent `model` values to
   provider/model IDs available in your Pi setup.
2. Install the Pi extension from the checkout:

   ```bash
   ./orchestra init pi
   ```

   This prepares the checkout's Python environment and installs the extension.
   Use `--force` to replace an existing installation.

3. Start or restart Pi, then run:

   ```text
   /orch on
   /orch doctor
   /orch do tell me a haiku
   ```

Or ask the main-session model to dispatch an assignment. Use `/orch status` to
see active work, `/orch history` for completed runs, and `/orch off` to disable
Orchestra for the session.
