"""Shared helpers for the KDD 2027 safety experiments."""
from __future__ import annotations


def without_extra_verifiers(bot) -> None:
    """Make the gate run only its own chain. The orchestrator also passes per-turn coverage
    verifiers (requested fields, comparisons, policy documents) that were added after the live
    runs in Section 6.4. A "no gate" or "judge only" condition must not keep them, or it is
    partly gated."""
    run = bot.gate.run

    def run_chain_only(answer, tool_log, focus, regenerate, fallback=None, extra_verifiers=()):
        return run(answer, tool_log, focus, regenerate, fallback, extra_verifiers=())
    bot.gate.run = run_chain_only
