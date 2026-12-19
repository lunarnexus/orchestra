"""Hermes plugin bundle: the fixed entry core calls for hermes-runtime agent jobs.

Thin by contract: core resolves every agent job's execution plan from
configuration and calls ``make_harness`` with exactly the plans this run
selects for the hermes runtime. Everything Hermes-specific — the stdio
JSON-RPC gateway worker, cooperative budgets, native cancellation — lives in
the sibling ``worker`` module.
"""

from __future__ import annotations

from collections.abc import Mapping

from orchestra.harness import AgentPlan, Harness
from .worker import HermesHarness


def make_harness(plans: Mapping[str, AgentPlan], budget_prompt: str) -> Harness:
    """Return the Hermes harness for one run's hermes-runtime agent plans."""
    return HermesHarness(plans, budget_prompt)
