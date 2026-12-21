# TDD / Dev-Skill Research Notes

Captured 2026-12-07 for the builder-method trial (see `docs/skill_workflow.md`).
Raw skill files are stored alongside this note, unmodified, for comparison.

## Harness stock check

All major harnesses now implement the same Agent Skills open standard (`SKILL.md`
folders, agentskills.io spec), so skills are portable across them:

| Harness | Stock skills | TDD skill stock? |
|---|---|---|
| Claude Code | `anthropics/skills` marketplace (docx/pdf/pptx/xlsx, webapp-testing, skill-creator, mcp-builder…) | **No.** No TDD or dev-method skill ships stock; dev skills are community installs |
| Codex CLI | Skills support since Dec 2025 (`~/.agents/skills/`), same standard | **No** stock TDD; AGENTS.md is the built-in context mechanism |
| Opencode | Native skills (`.opencode/skills/`), same standard | **No** stock TDD |
| Pi / Hermes | Extension/skill systems | No dev-method skills stock |

Conclusion: there is no "official" TDD skill anywhere; the best available are the
community suites below. Superpowers is the de-facto cross-harness dev suite
(it ships per-harness tool references for Claude Code, Codex, Pi, Hermes, Gemini).

## Candidates

### 1. obra/superpowers — `test-driven-development` (superpowers-tdd/)

The most popular and most battle-tested. ~330 lines, one file, plus a
`writing-good-tests.md` reference (198 lines).

**Strengths**
- Enforces the actual mechanism that makes TDD work: *watch the test fail first*
  ("if you didn't watch the test fail, you don't know if it tests the right thing").
- "Delete means delete" on code-before-test — closes the rationalization loop
  (no "keep it as reference", no "adapt it").
- **Suite-wide verification rule**: a green run of your own test is not a green
  suite; run the project's test command before done; every failure goes in the
  report "by name" — a red test not mentioned is "a report falsified by omission".
  This maps directly onto Orchestra's builder→verifier evidence contract.
- Common-Rationalizations table pre-answers the excuses a model will generate.
- Bug-fix integration: never fix a bug without a reproducing failing test.

**Weaknesses**
- Written for an interactive session with a "human partner" to ask permission —
  Orchestra builders are dispatched, non-interactive; every "ask your partner"
  needs an Orchestra equivalent (return a blocker? proceed with judgment?).
- Dogmatic absolutism ("violating the letter is violating the spirit") may waste
  budget on trivial changes; no proportionality guidance for small tasks.
- No scope/plan concept: assumes the task statement is the requirement.
- Long; token cost per dispatch is real (mitigated by SPSI injection once per
  session, not per turn).

### 2. mattpocock/skills — `engineering/tdd` (mattpocock-tdd/)

Smaller and more modular: 38-line SKILL.md + `mocking.md` (59) + `tests.md` (77).
Part of a broader engineering suite (code-review, diagnose-bugs, prototype…).

**Strengths**
- Progressive disclosure: core cycle in the SKILL.md, details in reference files
  — the pattern SkillsBench v4 found most effective (focused ≤3 modules).
- Mocking guidance is a distinct, useful artifact — superpowers only says
  "mocks only if unavoidable".
- Less ceremonial; cheaper per dispatch.

**Weaknesses**
- Much thinner enforcement; relies more on the model's own TDD knowledge.
- Suite-oriented (ticket/spec workflow baked around its own `implement-spec`
  skill); would need extraction to fit Orchestra's assignment model.

### 3. anthropics/skills (anthropics-skills/)

The official repo. **Contains no TDD skill** — closest is `webapp-testing`
(browser-driven testing of a running webapp, 95 lines), which is a testing
*technique*, not a dev method. Captured for reference on Anthropic's
skill-authoring conventions (frontmatter, description-as-trigger, structure).

**Relevance**: low for the builder trial; useful as the style template if we
author our own skills to the open standard.

## Assessment for the Orchestra trial

- **Seed the TDD builder skill from superpowers-tdd** — its enforcement
  mechanisms (watch-it-fail, delete-means-delete, suite-wide verification,
  rationalization table) are the parts that actually change model behavior;
  the rest is ceremony we can cut.
- **Borrow mattpocock's structure**: thin SKILL.md core + reference files for
  mocking/test-quality, so we can tune depth without rewriting the core.
- **Orchestra-specific adaptations needed** regardless of seed:
  1. Replace "ask your human partner" exceptions with dispatch-appropriate
     behavior (e.g. throwaway/config cases proceed with a note in the return;
     genuine ambiguity returns a blocker).
  2. Bind the suite-wide-verification rule to the assignment's test command and
     the return-evidence format the verifier expects.
  3. Add proportionality: budget-aware guidance for small slices (Orchestra's
     turn/time budgets make unbounded TDD ceremony costly).
  4. Keep `orch-builder` operational contract untouched — the TDD skill is
     knowledge, layered on top.
- SDD builder trial comes after, per the agreed order; superpowers'
  `writing-plans` + `executing-plans` + `subagent-driven-development` are the
  seeds for that round.