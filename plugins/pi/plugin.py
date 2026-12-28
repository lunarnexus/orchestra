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

The optional plugin metrics contract is also exported here: ``session_usage``
returns normalized usage numbers for one native pi session (see
``contracts/plugin-usage.md``), implemented by the sibling ``worker`` module.
"""

from __future__ import annotations

from collections.abc import Mapping

from orchestra.harness import AgentPlan, Harness
from orchestra.liveview import RendererAdapter

from .worker import (
    PiHarness,
    PiLiveViewRenderer,
    worker_session_id,
    worker_session_usage,
)


def make_harness(plans: Mapping[str, AgentPlan], budget_prompt: str) -> Harness:
    """Return the Pi harness for one run's pi-runtime agent plans."""
    return PiHarness(plans, budget_prompt)


def make_renderer() -> RendererAdapter:
    """Return the renderer that opens a pi session's saved output read-only."""
    return PiLiveViewRenderer()


def native_session_id(job_id: str) -> str:
    """The pi session id the worker for ``job_id`` runs its model under."""
    return worker_session_id(job_id)


def session_usage(session_id: str) -> dict[str, float | int | None] | None:
    """Optional plugin metrics contract: usage observation for one pi session.

    Returns canonical usage numbers (``input_tokens``, ``output_tokens``,
    ``cache_read_tokens``, ``cache_write_tokens``, ``reasoning_tokens``,
    ``total_tokens``, ``cost_usd``) summed from the native session's saved
    transcripts, or None when pi has no session source for that ID.
    ``provider_calls`` is omitted; core reports it as unavailable because Pi
    transcripts do not expose an authoritative provider-call count.
    """
    return worker_session_usage(session_id)
