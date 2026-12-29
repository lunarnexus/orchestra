# Orchestra

Orchestra is an orchestration layer focused on the benchmark prooven benefits of subagents.  Orchestra is meant to be agent agnostic.  Early development is done on pi.

It grew out of trying to improve quality, cost, speed, and main-session context
use through parallel execution, concise handoffs, context engineering, and
specialized model roles. The idea is to keep a capable main-session model
focused on orchestration and planning while offloading work to local or cheaper
subagent models, not to assume that every task benefits from more agents.

## Benefits and drawbacks

Be aware, through a LOT of testing and benchmarks, I've found that orchestration is not always the best choice.  Small tasks sometimes don't benefit from orchestration, it just adds overhead.  If you are running fully local inference, orchestration only helps with parallelism, and then only on long complex tasks.

The best scenario for orchestration is running a frontier model as the orchestrator, and offloading the chump work to your local inference server.  

All design and features are actually tested and benchmarked to prevent gimicky or unhelpful functionality.  See https://github.com/lunarnexus/orchestra-bench for my terribly unfriendly, but functional and accurate benchmark suite.  

**Benefits**

- **Main-session context preservation:** offload work instead of filling the main session context with tool calls and unimportant details.
- **Specialized model roles:** especially with local models, most have strengths and weaknesses, use specialized, fast or thorough models in specific roles.
- **Background execution:** dispatch work and keep chatting in the main session, dispatch parallel subagents if you have the capacity.  
- **SPSI (System Prompt Skill Injection):** configured Orchestra skills are
  injected into the system prompt area each turn rather than stored as conversation context that gets compacted away and diluted.  Easily removed from the passed context if pass_parent_context=true.
- **RPH (Return Prompt Hints):** a modified version of prompt chaining that provides guidance and guardrails with returned subagent results.

**Drawbacks**

- For short tasks, the main session token savings can be minimal (or negative).  Orchestration benefits are seen with long complex tasks.
- Orchestration adds overhead, which means more total tokens and total time unless your workload allows lots of parallelization.  
- Though your main session savings can be up to 80%, the total tokens spent locally can be 10x more, depending on the capabilities of your local model.
- More agents do not guarantee better results. Model selection, assignment
  quality, and available parallel capacity affect whether delegation pays off.

## Feature matrix

| Features | Pi | Hermes | Claude Code |
|---|---|---|---|
| Installation | `./orchestra init pi` | `./orchestra init hermes` | `./orchestra init claude` |
| Orchestrator | ✓ | Experimental | Experimental |
| Subagent | ✓ | Experimental | ✗ |
| Live view | ✓ | ✗ | ✗ |

Hermes automatic replies are visible on Desktop and `--tui`; classic chat does not display them ([#171844](https://github.com/NousResearch/hermes-agent/issues/171844)).

## Quick start

Requires Python 3.11+ and [Pi](https://pi.dev) with a configured model provider.

1. In this checkout's `agent-catalog.yaml`, set the subagent `model` values to
   provider/model IDs available in your Pi setup.
2. Install the Pi extension from the checkout:

   ```bash
   ./orchestra init pi [--force]
   ```

   This prepares the checkout's Python environment and installs the extension.
   Use `--force` to replace an existing installation.

3. Start or restart Pi, then run:

   ```text
   /orch on
   /orch doctor
   "Dispatch [optional role name] to tell me a haiku"
   ```
   Also
   ```
   /orch status
   /orch do
   /orch history
   /orch off
   ```

4. If you encountered any issues, check:
  agent-catalog.yaml for agent or role configuration
  config.yaml for orchestra defaults and system config
  harnesses.yaml for harnes configuration

## Optional features

Orchestra is stil in early development and many features are tested and benchmarked (See orchestra-bench).

Most or all optional features can be turned on or off in config.yaml.  Only features found through testing to have a measurable benefit are enabled by default.
