"""Pi plugin bundle: the fixed entry core calls for pi-runtime agent jobs.

Thin by contract: core resolves every agent job's execution plan from
configuration and calls ``make_harness`` with exactly the plans this run
selects for the pi runtime. Everything Pi-specific — the RPC worker,
cooperative budgets, transcript location, live view — lives in the sibling
``worker`` module.

Live view reaches this bundle through the same entry: ``make_renderer`` returns
the renderer that opens a pi session read-only, and ``native_session_id`` names
the session a job's worker runs under. Core therefore selects and names pi
sessions without importing pi or naming it.
"""

from __future__ import annotations

from collections.abc import Mapping

from orchestra.harness import AgentPlan, Harness
from orchestra.liveview import RendererAdapter
from .worker import PiHarness, PiLiveViewRenderer, worker_session_id


def make_harness(plans: Mapping[str, AgentPlan], budget_prompt: str) -> Harness:
    """Return the Pi harness for one run's pi-runtime agent plans."""
    return PiHarness(plans, budget_prompt)


def make_renderer() -> RendererAdapter:
    """Return the renderer that opens a pi session's saved output read-only."""
    return PiLiveViewRenderer()


def native_session_id(job_id: str) -> str:
    """The pi session id the worker for ``job_id`` runs its model under."""
    return worker_session_id(job_id)
