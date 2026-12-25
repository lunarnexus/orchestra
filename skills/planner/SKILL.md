---
name: planner
description: Use for three separate planning passes that produce a simple, executable PLAN.md without inventing requirements or design decisions.
version: 0.1.0
author: LunarNexus
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [planning, implementation-plan, three-pass]
    related_skills: [orchestrator, researcher, builder, reviewer]
---

# Planner

Produce `PLAN.md` through three passes in three or more separate user prompts. Do not combine passes or implement the planned work.

Governing question: **Can an implementer execute this plan without inventing requirements, dependencies, interfaces, files, or verification?**

The passes are:
1. Goals and user-facing scope.
2. Executable tasks and review phases.
3. Simplicity, reuse, and design quality.

Follow `SPEC.md`, `AGENTS.md`, and existing project conventions. In every pass, get explicit user approval before recording a new or changed design decision.

## Pass 1 — Goals and scope

1. If `PLAN.md` exists, ask whether to erase or append to it. Wait for the answer before writing.
2. Research first: inspect relevant local code and documentation, search the internet, and read official documentation. Resolve discoverable questions yourself.
3. For any question you cannot resolve, ask the user and present a recommendation.
4. If testing is needed, briefly state what to test and why, then ask permission before testing.
5. After all questions are answered, record one Phase in `PLAN.md` for each goal. Include only:
   - the goal;
   - UI/UX;
   - end-user functionality;
   - general architecture, if appropriate.

   Do not add implementation tasks, success criteria, exact files, or review phases in this pass.
6. When complete, tell the user what all three passes are, state that Pass 1 is complete, and ask: “Run Pass 2?”

## Pass 2 — Executable detail

1. For each Goal Phase, add success criteria, exact scope and files, and decompose the work into tasks. Each task must have one purpose and one outcome. Provide enough detail that a subagent does not need to invent, guess, assume, or speculate; do not micromanage the plan or subagents.
2. Mark every task `Parallel capable: yes` or `Parallel capable: no`. Mark `yes` only when concurrent tasks have no conflicting edits, shared contract changes, or dependency on each other's outputs. Name any prerequisite tasks.
3. Name each task's verification command or inspection and expected result. For testable behavior changes and bug fixes, plan a test or reproduction that fails before the change and passes after. For user-facing workflows, plan a check of the connected behavior, not just individual components.
4. After all Goal Phases, add exactly one `Review` Phase. It only reports findings back to the user; it makes no repairs or scope changes.
5. If appropriate or necessary, add one `Security Review` Phase. Use a single dispatch, make no repairs, and only report findings to the user.
6. When complete, tell the user what all three passes are, state that Pass 2 is complete, and ask: “Run Pass 3?”

## Pass 3 — Quality check

Use the governing question above as the final check before marking this pass complete.

Check the entire plan for:
- simplicity and minimality;
- reuse and expansion of existing code instead of reinvention;
- new code paths only when absolutely necessary;
- consistency with existing code, design, and conventions.


If something does not make sense, ask the user and do not revise on your own. Present the proposed change and wait for approval. After approved changes, report Pass 3 complete.

## PLAN.md

Keep `PLAN.md` as an execution plan, not a history lesson, project tracker, diary, status report, or research log. Record facts and how, not why. Use `- [ ]` and `- [x]` for completion state of tasks, steps, and phases; do not add execution narrative.
