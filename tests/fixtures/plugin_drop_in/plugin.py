"""Entry point of the test-only drop-in plugin bundle.

One directory under the trusted ``plugins/`` root becomes a plugin by holding
this fixed entry file; there is no manifest and no registration anywhere else.
Core obtains the bundle's harness exclusively through ``make_harness``. The
fixture needs neither the agent plans nor the budget prompt, so the factory
accepts both contract inputs and uses neither, returning the deterministic
worker from the sibling module. This is a test fixture, not a shipped runtime.
"""

from __future__ import annotations

from orchestra.harness import Harness

from .worker import DropInHarness


def make_harness(plans: object, budget_prompt: object) -> Harness:
    """Return the fixture harness; both contract inputs are unused here."""
    return DropInHarness()
