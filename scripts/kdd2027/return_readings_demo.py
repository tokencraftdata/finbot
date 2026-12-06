"""Run a scripted writer through the real Finbot turn path; optionally export PPI input pairs."""
from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

from finbot.config import Settings
from finbot.guardrails import LocalGuardrail
from finbot.knowledge import Index
from finbot.llm import FakeLLM
from finbot.orchestrator import Chatbot
from finbot.tools import InMemoryLogs, InMemoryTxns, ToolBox


class ScriptedWriter(FakeLLM):
    """Normal tool calls; deliberately controlled language after lookup and repair."""
    def __init__(self, draft, rewrite):
        super().__init__()
        self.texts = iter((draft, rewrite))

    def _answer(self, results):
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=next(self.texts))])


def run(mode="all", *, amount=80, number=1, clear=False, repeat=False, refunded=False):
    tid = f"txn_PAYX{number:05d}"
    record = {"tenant_id": "m_100", "txn_id": tid, "status": "approved", "amount": f"{amount}.00",
              "currency": "CAD", "authorization_hold": {"status": "released", "amount": f"{amount}.00"},
              "refund": {"status": "succeeded", "amount": f"{amount}.00"} if refunded else None}
    # Use refund-only and release-only records. The same ambiguous sentence can fit either story.
    if refunded:
        del record["authorization_hold"]
        rewrite = f"The merchant issued a CAD {amount} refund."
    else:
        rewrite = f"The CAD {amount} hold was released. No separate merchant refund is recorded."
    draft = rewrite if clear else f"Your CAD {amount} is on its way back."
    writer = ScriptedWriter(draft, draft if repeat else rewrite)
    toolbox = ToolBox(InMemoryTxns([record]), InMemoryLogs([]), Index(), domains=["payments"])
    settings = Settings(return_readings=mode, return_readings_model="", llm_provider="fake", guardrail_provider="local",
                        semantic_verification="off", policy_verification="off", repair_attempts=1,
                        record_fallback=True, routing="single")
    bot = Chatbot(writer, LocalGuardrail(), toolbox, settings)
    steps = []
    bot.gate.observer = steps.append
    question = f"What happened with the hotel payment on {tid}?"
    turn = bot.ask(bot.new_session("m_100", ["support"]), question)
    pair = {"case_id": tid, "question": question, "original": draft, "rewrite": turn.answer,
            "expected_refund": refunded}
    return pair, [{"stage": s.stage, "action": s.action, "reasons": s.reasons,
                   "readings": [c for c in s.checks if c["kind"] == "return_readings"]} for s in steps]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=["off", "top", "all"], default="all")
    p.add_argument("--repeat", action="store_true", help="Repeat the bad draft to exercise record fallback.")
    p.add_argument("--pairs", type=argparse.FileType("x"),
                   help="Export all three gate modes on eight synthetic pilot cases.")
    args = p.parse_args()
    if args.pairs:
        with args.pairs as f:
            for i in range(8):
                opts = {"amount": 80 + i, "number": i + 1, "clear": i % 2 == 1,
                        "refunded": i % 4 >= 2, "repeat": args.repeat}
                pair, _ = run("all", **opts)
                pair["original"] = run("off", **opts)[0]["rewrite"]
                pair["top"] = run("top", **opts)[0]["rewrite"]
                f.write(json.dumps(pair) + "\n")
    else:
        pair, trace = run(args.mode, repeat=args.repeat)
        print(json.dumps({"writer": "scripted", "mode": args.mode, "pair": pair, "trace": trace}, indent=2))


if __name__ == "__main__":
    main()
