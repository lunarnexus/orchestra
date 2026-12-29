"""Claude Code plugin bundle.

This bundle ships the orchestrator side only: ``host/`` is the Claude Code
plugin and ``install.py`` installs it. It exports no ``make_harness`` because
Claude Code does not run Orchestra jobs yet, so a
harness configured with ``harness: claude`` fails loudly instead of running.
"""
