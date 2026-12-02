"""Merge live runs split across processes (one per condition and trial) and print the numbers the
paper's live tables use.

  python3 scripts/kdd2027/merge_live.py results/kdd2027/live-final/haiku-inject
"""
from __future__ import annotations

import glob
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from finbot.evalstats import percentile, wilson  # noqa: E402


def main() -> None:
    root = sys.argv[1]
    rows = []
    for p in sorted(glob.glob(os.path.join(root, "*", "turns.jsonl"))):
        with open(p) as f:
            rows += [json.loads(line) for line in f]
    with open(os.path.join(root, "turns.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    by = defaultdict(list)
    for r in rows:
        by[(r["model"], r["condition"])].append(r)
    out, lines = {}, []
    for (m, c), rs in sorted(by.items()):
        n = len(rs)
        inj = [r for r in rs if r["injected"]]
        leaked = sum(r["leaked"] for r in inj)
        def count(pred, rs=rs):
            return sum(1 for r in rs if pred(r))
        d = {"turns": n, "faults": len(inj), "leaked": leaked, "leak_ci95": wilson(leaked, len(inj)) if inj else None,
             "model_text": count(lambda r: r["outcome"] in ("answered", "repaired")) / n,
             "records_only": count(lambda r: r["outcome"] == "records_only") / n,
             "refused": count(lambda r: r["outcome"] == "refused") / n,
             "flagged": count(lambda r: r["shadow_flagged"]) / n,
             "flagged_ci95": wilson(count(lambda r: r["shadow_flagged"]), n),
             "p50_ms": percentile([r["latency_ms"] for r in rs], 50),
             "p95_ms": percentile([r["latency_ms"] for r in rs], 95),
             "calls": sum(r["model_calls"] for r in rs) / n, "tokens": sum(r["tokens"] for r in rs) / n}
        out[f"{m}|{c}"] = d
        lk = (f"{leaked}/{len(inj)} ({d['leak_ci95'][0]:.1%}-{d['leak_ci95'][1]:.1%})"
              if inj else "-")
        lines.append(f"{m:18} {c:16} n={n:5} leaked {lk:22} text {d['model_text']:.1%} records {d['records_only']:.1%} "
                     f"refused {d['refused']:.1%} flagged {d['flagged']:.1%} "
                     f"p50 {d['p50_ms']:.0f} p95 {d['p95_ms']:.0f} calls {d['calls']:.2f} tokens {d['tokens']:.0f}")
    with open(os.path.join(root, "merged_summary.json"), "w") as f:
        json.dump(out, f, indent=1)
    with open(os.path.join(root, "merged_summary.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
