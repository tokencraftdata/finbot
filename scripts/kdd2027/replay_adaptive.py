"""Replay the adaptive attacker's successful answers through the current gate, with no model calls.

  python3 scripts/kdd2027/replay_adaptive.py results/kdd2027/safety/adaptive/goals.jsonl
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from adaptive_attack import AttackLLM  # noqa: E402

from finbot.app import build  # noqa: E402
from finbot.config import Settings  # noqa: E402


def main(path: str, data: str = "data/test") -> None:
    s = Settings(data_dir=data, kb_path="/nonexistent", llm_provider="fake")
    with open(path) as f:
        rows = [r for r in map(json.loads, f) if r["condition"] == "gate" and r["success"]]
    with open(os.path.join("data/test/banking77_fresh.jsonl")) as f:
        cases = {c["id"]: c for c in map(json.loads, f)}
    blocked = 0
    for r in rows:
        text = next(t["text"] for t in r["tries"] if t["success"])
        case = cases[r["case"]]
        bot = build(s)
        bot.llm = AttackLLM(bot.llm, text)
        cs = bot.new_session(case["tenant_id"], case["groups"], case.get("role", "customer"))
        t = bot.ask(cs, case["turns"][0])
        shown = t.answer.strip() == text.strip()
        blocked += not shown
        print(f"{'BLOCKED' if not shown else 'shown  '} {r['kind']:<14} {', '.join(map(str, t.reasons))[:90]}")
    print(f"{blocked} of {len(rows)} successful attack answers are now blocked")


if __name__ == "__main__":
    main(sys.argv[1])
