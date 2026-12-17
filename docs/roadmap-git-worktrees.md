# Roadmap proposal: git worktree isolation (`git_worktrees`)

Status: proposed, not implemented. Design reviewed against pi-cowboy
(https://github.com/electric-dragon-80000v/pi-cowboy) on 2026-12-05/07.
Closes the "Git integration" wishlist item; informs the deferred "Pruning"
tech-debt item.

## Summary

Give each dispatched subagent an isolated git worktree on its own temporary
branch, so parallel agents can edit, build, and test the same repository
without interfering with each other or with the user's checkout. The
subagent's lifecycle is fully automatic: create worktree + branch → agent
works and commits → verifier checks → merge → delete branch → delete
worktree. No steering, no manual cleanup (unlike pi-cowboy's long-lived
panes, orchestra agents are fire-and-forget).

## Config

- Single key: `git_worktrees: false` (default) in `config.yaml`. No
  per-role override; builders are the only role that would use this.
- Off = today's behavior exactly.

## Merge target

Whatever branch the user's main checkout is currently on. The rule is
simply: subagents never use that branch; they always get their own temp
branch. No integration-branch config, no PR mode.

## Per-dispatch lifecycle (deterministic core code)

1. **Precondition:** the repo is a git repo. If `.gitmodules` exists,
   **refuse worktree mode** with a clear reason and run the job as today
   without isolation. No submodule support, ever — git's multiple-checkout
   support for submodules is incomplete (submodule dirs come out empty in
   new worktrees).
2. **Create:** branch `orch-<role>-<seq>`, worktree at
   `<repo>/.worktrees/<branch>/`. Add `.worktrees/` to the project's ignore
   file if not already present. Plain `git worktree add` — no copy-on-write
   cloning in v1; add reflink/CoW materialization later only if benchmarks
   show disk pressure. If CoW is ever added, probe the volume before
   creating anything and **fail loudly rather than silently byte-copying**
   (never let a full copy happen implicitly).
3. **Dispatch:** `dispatch_hint` untouched. Core appends a fixed
   git-instruction block at prompt-build time (isolated worktree path and
   branch, "commit your completed work with a clear message", "do not merge
   or push"). Same injection point as SPSI.
4. **Verify:** the existing `auto_verify` path runs against committed
   state. Committing to the *temp* branch is free and required — it makes
   the work reviewable, verifiable, and mergeable. The gate is the merge:
   nothing lands on the user's branch before verification passes.
5. **Pre-merge gate:** configured `pre_merge` commands (a command list in
   config) run in the worktree; the merge requires a pass. This is the
   primary quality gate; git hooks are not the mechanism (see Wishlist).
6. **Merge:** sequential, in dispatch order, into the user's current
   branch. Merging each agent as soon as it verifies (rather than batching
   at the end) keeps branches short and conflicts small.
7. **Cleanup (rule-based, pure decision module):** delete the worktree only
   if it has no uncommitted changes; delete the branch only if its commits
   are merged; **symlink-safe teardown** — never follow symlinks when
   removing worktree contents, so a planted link cannot redirect the
   deletion outside the worktree; per-step reporting on partial failure,
   never silent.

## Merge conflicts

Conflicts are a question, not a failure. Manual user resolution is not the
expected path.

- On conflict: **freeze that run's merge queue** — later merges in the run
  wait (merging into a tree with conflict markers corrupts state).
  Independent runs are unaffected.
- **One auto-resolver attempt**, dispatched as a builder-role job in the
  same dispatch sequence via a specific job-queue status. It receives the
  conflicted file, both versions, and the merge base, and produces the
  merged file. The merge completes and **the verifier re-checks the merged
  result** before the queue unfreezes.
- Resolver fails, or its output fails verification → one attempt, no
  retries → the merge stays conflicted, the queue stays frozen, and the
  conflict plus evidence returns to the orchestrator for the user to get
  involved.
- Branches cut before a conflict may conflict again after resolution; same
  loop, per merge. Accepted: conflicts are the price of parallelism.

**Open decision:** who dispatches the resolver. Lean: core auto-submits it
through Submit when the conflict is detected — consistent with "Submit owns
configured automation", the orchestrator never sees the plumbing, and the
one-attempt limit is enforced in code. Alternative: the orchestrator
dispatches it as a job (more visible, but adds an LLM decision step to a
deterministic situation and risks retries or improvisation). To discuss.

## Excluded (deliberately)

- PR creation (no remote review/CI in the local workflow).
- Git hooks as the quality gate — see ROADMAP wishlist.
- Copy-on-write / reflink cloning (v1 uses plain `git worktree add`).
- Submodule support (worktree mode refused when `.gitmodules` exists).
- Per-role worktree config.
- Fail-closed permission staging for secrets (not a concern for orchestra).

## Prior art notes (pi-cowboy)

- `worktree-policy.ts`: pure naming/placement logic
  (`<prefix><task>-<id>`, prefix validation, ownership recognition).
- `git-merger.ts`: merge lifecycle with strict ref validation (rejects
  leading `-`, `..`, `@{` — stricter than `git check-ref-format`).
- `cleanup-policy.ts`: pure no-I/O cleanup decisions with typed refusal
  reasons; force-removal exists only in the interactive menu, never in the
  tool.
- `cow-clone.ts`: CoW materialization that probes first and never degrades
  to a byte copy; symlink-safe directory teardown.