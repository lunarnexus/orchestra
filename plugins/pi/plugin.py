"""Pi plugin bundle: the fixed entry core calls for pi-runtime agent jobs.

Thin by contract: core resolves every agent job's execution plan from
configuration and calls ``make_harness`` with exactly the plans this run
selects for the pi runtime. Everything Pi-specific — the RPC worker,
cooperative budgets, transcript location, live view — lives in
``orchestra.pi_harness``.
"""

from __future__ import annotations

from collections.abc import Mapping

from orchestra.harness import AgentPlan, Harness
from orchestra.pi_harness import PiHarness


def make_harness(plans: Mapping[str, AgentPlan], budget_prompt: str) -> Harness:
    """Return the Pi harness for one run's pi-runtime agent plans."""
    return PiHarness(plans, budget_prompt)
