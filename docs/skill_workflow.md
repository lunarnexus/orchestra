# Orchestra Skill Workflow

How Orchestra uses skills, and the plan for enhancing them one role at a time.
Supersedes the earlier skill research evaluation (deleted after this doc absorbed its findings).

## The two layers

| Layer | Teaches | Examples | Change frequency |
|---|---|---|---|
| **Operational** (`orch-*`) | How to use Orchestra: dispatch, handoff, artifact, and return contracts | `orch-orchestrator`, `orch-builder` | Rarely; contracts change with the spec |
| **Knowledge** | How to do the discipline work: planning, building, verifying, reviewing, security | builder method, planner, reviewer, appsec | Iteratively; benchmarked per change |

Rules of the boundary:

- Skills teach method; the role's `dispatch_hint` owns the return contract. Knowledge skills must not specify return format or verdict vocabulary — that belongs in the hint so the same skill works under any return contract.

- Only `orch-orchestrator` is currently reviewed and enabled in the catalog. All other `orch-*` skills are up for revision or rebuild.
- The catalog's `skills:` list per role is the only wiring Orchestra needs; SPSI injection already works.
- Harness-native skill loading (Pi/Hermes own skill systems, typically knowledge-based) is user-owned customization. Orchestra does not manage or assume it. Assume users customize knowledge skills themselves and leave operational skills alone.

## Workstreams

One at a time, in this order:

1. **Verifier** (done). Decision: no skill. The verifier only verifies the builder met its success criteria — it does not review, judge, or discuss coding techniques. That fits entirely in the `dispatch_hint`; the dormant `orch-verifier` skill was deleted because it duplicated the hint and contradicted it ("Do not rerun the builder's commands" vs. discrepancy investigation). The verifier receives upstream records, not parent conversation, so builder assignments and evidence must be self-contained.
2. **Appsec** (quick win). Largely keep; align its pass/fail/blocked outcomes with the catalog's findings-only contract. It runs as one capped pass inside plans, giving the orchestrator recommendations it may dispatch.
3. **Builder method trial.** Build both a SDD-style and a TDD-style builder knowledge skill and benchmark against the same assignments, models, budgets, and repo states. Seed from popular harness skills (see below), then customize. TDD builder is independent of planning; SDD builder requires the stronger planner, so if SDD wins, the planner workstream must land with or before it.
4. **Planner.** Replaces the old `/orch plan` capability informally: the orchestrator is asked to plan, loads the planning skill, and writes the plan/spec as an artifact. Method depends on the builder trial outcome. Handoff contract: requirement references, slice boundaries and interfaces, relevant tests/commands, dependencies and blockers — consumed by builder, evaluated by verifier.
5. **Reviewer.** On-demand only; orchestrator dispatches when it sees fit. Plans should include a reviewer step. Skill should conform to established industry review practice (research standards in this workstream, not before).
6. **Researcher** (deepest, most open). Needs a proven research methodology, not "go research and report back": concise answers to specific questions to keep orchestrator context small. Internet data must stay separate from local code data — never copy local code into research docs. Consider reusing internet findings as artifacts rather than re-searching; decide whether a persistent wiki earns its keep once artifact-reuse evidence exists (searches are cheap; a wiki is maintenance).

## External evidence for the builder trial

- **SkillsBench v4**: focused skills (≤3 modules) beat large bundles; curated skills raised pass rate 33.9% → 50.5% across 87 tasks. Focused, individually evaluated additions win.
- **AGENTS.md evaluation**: repo context files did not generally improve success and added >20% inference cost. More instructions ≠ better; measure.
- **Spec-Kit field reports** (Scott Logic, dev.to, Marmelab): full SDD produced ~2,500 lines of markdown in 33 min vs ~8 min iterative prompting for the same feature, with no quality improvement; "waterfall in disguise" and spec drift are recurring complaints. The useful core of SDD is the plan artifact, not the ceremony.
- **Superpowers TDD skill** (obra/superpowers): mature, widely used builder skill — red/green/refactor, mandatory watch-it-fail, delete-and-restart on violations, suite-wide verification before done, rationalization table. Strong candidate seed for the TDD builder skill.
- **Superpowers writing-plans skill**: mature planner seed — plan = the decisions the implementer cannot make alone; exact files/signatures/tests per task; proportionality check (a plan longer than the code is a transcript, not a plan). Maps well onto Orchestra's planner→builder artifact handoff.
- **Anthropic guidance**: give agents executable checks, not declarations; probabilistic instructions are not harness-enforced behavior.

## Benchmark protocol (per workstream)

Same assignments, models, budgets, and starting repo states as the current config; repeated runs; builder-only vs. paired trials where coupled. Measure: independently checked acceptance success, regressions/missed requirements, follow-up assignments needed, verifier false passes/failures, duplicate checks/unnecessary dispatches, tokens and end-to-end time. Keep a skill only if it measurably pays; the user runs ad-hoc tests rather than formal acceptance gates.