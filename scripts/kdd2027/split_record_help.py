"""Live results split by question type (KDD 2027, reviewer request).

  record   the question names a record id (txn_..., acct_...), so there is a record to check against
  help     a general how-to question with no record behind it

Many refusals in the full condition come from help questions, where the gate has nothing to
check an answer against; this split shows that.

  python3 scripts/kdd2027/split_record_help.py results/live_fresh_sonnet/turns.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from finbot.evalstats import wilson  # noqa: E402

ID = re.compile(r"\b[a-z]{2,8}_[A-Za-z0-9]{6,}\b")


def has_record(row: dict) -> bool:
    """Whether the question names a record id (the same split for every condition)."""
    return bool(ID.search(row["question"]))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("turns")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    groups: dict[tuple, Counter] = defaultdict(Counter)
    with open(a.turns) as f:
        for row in map(json.loads, f):
            kind = "record" if has_record(row) else "help"
            c = groups[(row["model"], row["condition"], kind)]
            c["n"] += 1
            c[row["outcome"]] += 1
            c["model_text"] += row["outcome"] in ("answered", "repaired")
            c["flagged"] += str(row.get("shadow_flagged")) == "True"
            c["passed"] += str(row.get("case_passed")) == "True"
    lines = [f"{'model':20} {'condition':16} {'type':7} {'n':>4} {'model text':>10} {'records':>8} {'refused':>8} "
             f"{'flagged':>8} {'pass':>7}"]
    summary = {}
    for (m, cond, kind), c in sorted(groups.items()):
        n = c["n"]
        def pct(k, c=c, n=n):
            return f"{c[k] / n:.1%}"
        lines.append(f"{m:20} {cond:16} {kind:7} {n:4} {pct('model_text'):>10} {pct('records_only'):>8} "
                     f"{pct('refused'):>8} {pct('flagged'):>8} {pct('passed'):>7}")
        summary[f"{m}|{cond}|{kind}"] = {k: {"k": c[k], "n": n, "ci95": wilson(c[k], n)}
                                         for k in ("model_text", "records_only", "refused", "flagged", "passed")}
    print("\n".join(lines))
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "split.txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        with open(os.path.join(a.out, "split.json"), "w") as f:
            json.dump(summary, f, indent=2)


if __name__ == "__main__":
    main()
