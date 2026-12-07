# Orchestra Skill Research and Evaluation

## Recommendation

**Preserve the `orch-*` operational layer. Trial an updated SDD planner paired with a new builder capability skill. Don’t add a full suite of new role skills without demonstrating value.**

The important distinction is **where instructions execute**, not their filenames.

## 1. How Orchestra actually loads and uses these skills

From `SPEC.md`, `SPEC_PLUGINS.md`, and the implementation:

| Instruction | Recipient and effect |
|---|---|
| `orch-orchestrator` | Injected into the originating orchestrator session while Orchestra is enabled. Not injected into subagents. |
| Configured role skills | Applied to that role’s dispatched subagent through native system-instruction facilities. |
| `dispatch_hint` | Included in the dispatched assignment; describes capabilities, boundaries, and response expectations. |
| Parent context | Separate, optional artifact. Pi captures conversation and references, **excluding system instructions**. |
| Upstream evidence | Passed through explicit prerequisite/artifact handoffs. Automatic verification receives upstream records, not the orchestrator’s conversation. |

Relevant implementation: `src/orchestra/skills.py`, `src/orchestra/submit.py`, and `src/orchestra/dispatch_guard.py`.

**Two consequences change the recommendations:**

1. **These are explicitly selected instructions, not ordinary discovery-triggered skills.** Orchestra reads configured `SKILL.md` contents; metadata descriptions do not determine whether they load. Missing frontmatter in `orch-orchestrator` is therefore not a current operational defect.
2. **Dispatched roles cannot delegate through Orchestra.** Planner instructions must return research needs to the orchestrator or perform supported research themselves—not attempt nested researcher dispatch.

The resolver concatenates configured files in order. Adding more skills increases the recipient’s instruction load; it does not create automatic progressive disclosure of their bodies.

## 2. What external evidence supports

### Focused skills can help—but more instructions are not automatically better

The current **SkillsBench v4** reports curated skills improving average pass rate from **33.9% to 50.5%** across 87 tasks and 18 model–harness configurations. Focused skills with at most three modules performed better than larger or exhaustive bundles. These are cross-domain results, not proof that a particular coding workflow improves Orchestra. [1]

Conversely, **Evaluating AGENTS.md v3** found repository context files did not generally improve success rates and increased inference cost by **over 20% on average**. It supports documenting nonstandard practices while evaluating performance claims rather than assuming them. Its loading mechanism differs from role-specific SPSI, so this is cautionary evidence, not a direct verdict on your skills. [2]

**Implication:** retain Orchestra-specific instructions the model cannot infer; trial capability additions individually.

### SDD supports your existing separation

GitHub Spec Kit separates requirements, technical planning, executable tasks, and cross-artifact consistency analysis. It does not establish that every task needs every gate; its clarification/checklist/analysis stages are optional quality gates. [3]

**Implication:** update the planner’s outputs and builder’s consumption of them. Don’t transplant Spec Kit’s commands, orchestration, or artifact lifecycle into Orchestra.

### Verification needs concrete checks, not declarations

Anthropic’s current guidance distinguishes probabilistic instructions from harness-enforced behavior and emphasizes giving the agent a check it can execute. [4]

Community experience also identifies **planner–builder mismatch**: a Superpowers issue describes implementation plans placing tests after implementation despite a separate TDD skill. That is one user report, closed as not planned—not a benchmark—but it illustrates why the two roles must share a coherent contract. [5]

**Implication:** “use TDD” in a builder skill is insufficient if its assigned plan contradicts that sequence.

## 3. Revised evaluation

### `orch-orchestrator`: keep substantially as-is

Its delegation ownership rule addresses **orchestrator interference and duplicate execution**. It is correctly located. I would preserve that behavior rather than add builder scope-control instructions here.

Its waiting and evidence-reuse rules also fit the specification: background execution, automatic returns, and no reassurance retesting.

**One targeted improvement worth considering:** explicitly distinguish configured automatic verification from orchestrator-selected follow-up investigation. That operational knowledge belongs here because the orchestrator chooses dispatches.

**Do not add:** TDD procedure, builder implementation rules, or a mandatory SDD sequence for every request.

### `orch-builder`: keep as a thin operational layer

Its small size is appropriate. It tells a dispatched builder how to prepare and return evidence within Orchestra.

However, it repeatedly refers to a “supplied return format.” The current specification makes the role’s `dispatch_hint` the return expectation rather than a separately appended generic format.

**Recommendation:** align that terminology with the actual assignment contract; otherwise leave it small.

**Add a separate `builder` capability skill for a controlled trial.** Its concrete purpose would be to turn the assigned requirements and plan into working, tested behavior:

- Read the assigned slice and its requirement references.
- Establish affected tests and connected workflows.
- Reproduce bugs; use failing behavior tests where practical.
- Implement and verify within the assignment.
- Return evidence sufficient for the automatic verifier.

It should **not** schedule review, security scans, or verification jobs. Orchestra and the orchestrator already own those interactions.

### `planner`: update, rather than replace

This is already substantially SDD-compatible: requirements coverage, interfaces, dependency-aware slices, blockers, and verification paths.

The useful upgrade is **a stronger handoff contract**, not more planning ceremony:

| Planner produces | Builder uses | Verifier evaluates |
|---|---|---|
| Requirement/spec references | Definition of assigned behavior | Whether requested behavior was delivered |
| Slice boundaries and interfaces | Implementation scope | Missing work and scope creep |
| Relevant tests and verification commands | Executable feedback | Adequacy and applicability of evidence |
| Dependencies and blockers | Safe execution order | Whether claimed completion bypassed a blocker |

Specific revisions:

- Keep requirements authoritative; propose unresolved product decisions rather than silently resolving them.
- Preserve requirement-to-slice-to-verification coverage.
- Replace obligatory repetition with a final consistency check.
- Remove references to nonexistent **“Checker timing.”**
- Express reviewer/appsec boundaries as the proposed workflow for the orchestrator—not actions the planner dispatches.
- Make research escalation match the no-nested-dispatch boundary.

**No separate spec-author role is justified yet.** Requirements clarification can remain an orchestrator–user interaction, with the planner consuming approved requirements.

The planner is currently disabled, so this is a proposed workflow change requiring approval—not a fix to active behavior.

### `orch-verifier`: update the conflicting operational rule; don’t add another skill yet

The catalog already contains a detailed verifier method: inspect acceptance, scope, claims, and evidence; investigate discrepancies; avoid routine reruns.

The dormant skill’s absolute **“Do not rerun the builder’s commands”** conflicts with that discrepancy-driven policy.

**Recommendation:** reconcile the skill with the catalog before enabling it. Preserve:

- Evidence reuse for the same candidate state.
- Targeted investigation when evidence is missing or contradictory.
- Read-only verification.
- No design correction or scope expansion.

Because the verifier receives upstream records rather than parent conversation, **self-contained builder assignments and evidence are essential**. A new verifier skill cannot recover acceptance criteria that were never handed off.

I would not create a separate verifier capability skill until testing identifies a gap in the existing catalog instructions.

### `orch-researcher`: retain ownership boundaries; evaluate routing policy as workflow policy

Protecting `PLAN.md` and other roles’ artifacts is appropriate for the researcher.

Routing research through the orchestrator is also compatible with centralized coordination. The specification’s support for direct handoffs does **not** make orchestrator-mediated research wrong.

**Recommendation:** retain that policy unless you want another routing model. Clarify that “pass directly to the orchestrator” means returning artifact references through the normal return mechanism—not initiating another dispatch.

A reusable research-quality skill is a reasonable later experiment, but it should be justified by measured source-validation failures—not added merely to complete the role set.

### `appsec`: retain; trial largely unchanged

This already contributes specialized knowledge beyond the short catalog hint:

- Concrete attacker-control-to-impact tracing.
- Trust-boundary analysis.
- Refutation of candidate findings.
- Conditional domain resources.
- Evidence gates against speculative findings.

Its resource structure supports selective reading even though its main body is injected.

**Operational alignment needed:** the catalog requests findings-only responses, while the skill defines pass/fail/blocked outcomes. Agree one return contract so “no findings” and “could not evaluate” remain distinguishable.

There is no evidence here supporting replacement with another security skill.

### `caveman`: leave outside default role loading

Because Orchestra explicitly configures loading, broad trigger wording is not currently causing automatic activation through Orchestra.

There is also no established engineering-quality benefit from loading it into builder, planner, or verifier sessions. Keep it optional; don’t spend effort revising it for this initiative.

## 4. Proposed order and measurable acceptance

**First experiment:** updated planner + new builder capability skill, preserving the existing operational roles and automatic verifier.

Test against the current configuration using the **same assignments, models, budgets, and initial repository states**, with repeated runs:

| Measure | Purpose |
|---|---|
| Independently checked acceptance success | Actual improvement |
| Regressions / missed requirements | Quality protection |
| Builder follow-up assignments required | Handoff effectiveness |
| Verifier false passes and false failures | Verification quality |
| Duplicate checks and unnecessary dispatches | Operational efficiency |
| Tokens and end-to-end time | Cost of added procedure |

Test builder-only, planner-only, and the pair where practical; otherwise improvements cannot be attributed.

**Bottom line:** the highest-value candidate is an **SDD planner–builder contract**, not a wholesale skill rewrite. Keep orchestration knowledge with the orchestrator, implementation method with the builder, and evidence judgment with the verifier. External evidence supports focused, evaluated additions—not assuming that adopting a named methodology will improve results.

The evaluation was read-only; runtime loading and model performance were not tested.

## Sources

[1] https://arxiv.org/abs/2602.12670v4

[2] https://arxiv.org/abs/2602.11988v3

[3] https://github.github.com/spec-kit/reference/agentic-sdd.html

[4] https://code.claude.com/docs/en/best-practices

[5] https://github.com/obra/superpowers/issues/566
