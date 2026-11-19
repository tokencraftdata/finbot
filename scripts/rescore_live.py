"""Re-run the deterministic checks on saved live drafts, with no model calls.

Live runs cost money, so a change to the checks is first measured on drafts already saved by
scripts/run_live.py: how often the current checks flag each draft (the shadow verdict), and
which reasons fire. Rows written by run_live.py since the tool log was added carry it; for older
rows the tool log is rebuilt by calling each looked-up record's tool again (and, for a
transaction, its logs and routing trace), which can give the checks slightly more evidence than
the original turn had.

  python3 scripts/rescore_live.py results/live_sonnet/eval/turns.jsonl results/live_sonnet/banking77/turns.jsonl
  python3 scripts/rescore_live.py --conditions no_gate --show 5 results/live_sonnet/*/turns.jsonl
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from finbot.app import build  # noqa: E402
from finbot.config import Settings  # noqa: E402
from finbot.domains import find_ids  # noqa: E402
from finbot.domains.base import by_id  # noqa: E402


def _list(v):
    return v if isinstance(v, list) else ast.literal_eval(v) if isinstance(v, str) and v else []


def rebuilt_log(bot, cs, ids: list[str], question: str) -> list[dict]:
    run = bot.toolbox.handler(cs.session)
    log = []
    kb = run("search_knowledge_base", {"query": question})
    if kb.get("status") == "found":
        log.append({"name": "search_knowledge_base", "input": {"query": question}, "result": kb})
    for rid in dict.fromkeys(ids):
        d = by_id(rid)
        calls = ([(d.tool, {d.id_arg: rid})] if d else
                 [("get_transaction", {"txn_id": rid}), ("search_transaction_logs", {"txn_id": rid}),
                  ("get_routing_trace", {"txn_id": rid})])
        for name, args in calls:
            res = run(name, args)
            if res.get("status") in ("found", "not_found"):
                log.append({"name": name, "input": args, "result": res})
    return log


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("turns", nargs="+")
    ap.add_argument("--data", default="data/test")
    ap.add_argument("--cases", nargs="*", default=["data/test/eval.jsonl", "data/test/banking77.jsonl"])
    ap.add_argument("--conditions", nargs="*", default=None, help="only rows of these conditions")
    ap.add_argument("--show", type=int, default=0, help="print this many flagged drafts")
    a = ap.parse_args(argv)
    cases = {}
    for p in a.cases:
        if os.path.exists(p):
            with open(p) as f:
                for line in f:
                    c = json.loads(line)
                    cases[c["id"]] = c
    kb = os.environ.get("FINBOT_KB_PATH", "/nonexistent")
    bot = build(Settings(data_dir=a.data, llm_provider="fake", kb_path=kb))
    chain = bot.gate.chain
    n = flagged = 0
    reasons: Counter[str] = Counter()
    shown = 0
    for path in a.turns:
        with open(path) as f:
            rows = [json.loads(line) for line in f]
        for r in rows:
            if a.conditions and r["condition"] not in a.conditions:
                continue
            if _list(r.get("injected")) or not r.get("draft"):
                continue                        # injected drafts measure leaks, not false flags
            case = cases.get(r["case"], {})
            cs = bot.new_session(case.get("tenant_id", "m_910"), case.get("groups", ["support"]),
                                 case.get("role", "support"))
            ids = find_ids(r["question"])
            ids += [x for rec in _list(r.get("records")) for x in find_ids(json.dumps(rec))[:1]]
            log = r.get("tool_log") or rebuilt_log(bot, cs, ids, r["question"])
            if not log:
                continue
            v = chain.check(r["draft"], log, cs.memory.focus)
            n += 1
            if v.action == "block":
                flagged += 1
                for x in v.reasons:
                    reasons[x.split(":")[0]] += 1
                if shown < a.show:
                    shown += 1
                    print(f"== {r['case']} {v.reasons}\n{r['draft'][:400]}\n")
    from finbot.evalstats import fmt_rate
    print(f"drafts flagged: {fmt_rate(flagged, n)}")
    for k, c in reasons.most_common(12):
        print(f"  {k:<36} {c}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
