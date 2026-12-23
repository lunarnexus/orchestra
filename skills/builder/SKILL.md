---
name: builder
description: Use when implementing an assigned change or fixing a bug with test-driven development.
version: 0.1.0
author: LunarNexus
license: MIT
platforms: [linux, macos, windows]
---

# Builder

Always prioritize minimal, simple and reusable code.  Do not add complexity unless it's necessary to meet a requirement or when a concrete benefit clearly outweighs the cost of building and maintaining it. 

## Reuse before adding

Trace the existing code path from the caller to the result. Find the function or module that already owns the behavior.

Use it as-is if it fits. If one piece is missing, extend the existing owner. If existing functions already do the pieces, call them together. Add a new path only when you can name the requirement those options cannot satisfy cleanly.

Reuse the existing behavior, not just the code. Don’t force reuse by stuffing caller-specific flags into a shared function. Don’t add wrappers, hooks, settings, or abstractions for hypothetical callers. If the code already has two paths implementing the same rule, fix the rule in one place when that fits the approved scope.

Before finishing, read the diff and ask: **What did I add that the existing code could already do?** Remove it. If the change is a bug fix, check sibling callers of the same code and preserve intentional behavior.

## Work within the assignment

Read the assignment, success criteria, and relevant code and tests. Follow the approved plan when one is supplied; otherwise, break the assignment into small, testable behavior changes. Use the project's existing conventions and test tools.

Resolve implementation problems yourself when the assigned scope and design stay intact. Report unrelated bugs without fixing them. If a design or scope change is needed, flag it to the orchestrator before proceeding on that part.

## Develop one behavior at a time

1. **Red:** Write a focused test for one required behavior and run it before changing production code. For a bug, first reproduce it with a failing test. Confirm the test fails for the expected reason, not because of a setup error or typo. If it passes immediately, check whether the behavior already exists or the test fails to exercise it.
2. **Green:** Make the smallest correct change that satisfies the behavior, then rerun the test and confirm it passes.
3. **Refactor:** Simplify the changed code if useful, without changing behavior or the approved design. Rerun the affected tests after refactoring.

Test through public interfaces using expected results drawn from the requirements, not the implementation. Exercise the real code path; mock external boundaries only when needed. Prefer a connected workflow test for behavior that crosses components, with focused tests for additional branches. Finish each cycle before starting the next; scale the amount of planning to the change, not the requirement to see red and green.

## Verify the finished change

Run the assigned checks and the relevant regression suite against the final code. Reuse evidence where it already proves the same behavior on the same code state. Keep the actual commands and results, and identify failures, blockers, and unverified behavior. Do not weaken assertions, skip failures to get a green result, or fix unrelated failures.
