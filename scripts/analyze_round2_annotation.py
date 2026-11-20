"""Join the round-2 human scores to the hidden key and the live turns.

Each rater's scores are a CSV with columns item, unsupported (0-3, 3 meaning "3 or more"),
helpful (1-5) and note, exported from the scoring page. This reports, per model x condition,
the share of shown answers with at least one unsupported claim (Wilson 95% CI), claims per
answer and mean helpfulness; it compares the gate's shadow flag on the first draft with the
human label on turns whose shown answer is that draft; and, with two raters, Cohen's kappa on
the binary "has an unsupported claim" label over the items both scored.

  python3 scripts/analyze_round2_annotation.py results/annotation_round2/scores_rater_a.csv [b.csv]
"""
from __future__ import annotations

import csv
import json
import os
import sys
from collections import defaultdict

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

from finbot.evalstats import wilson  # noqa: E402

ANN = os.path.join(ROOT, "results", "annotation_round2")


def load_turns() -> dict[tuple, dict]:
    out = {}
    for m in ("haiku", "sonnet"):
        with open(os.path.join(ROOT, "results", f"live_fresh_{m}", "turns.jsonl")) as f:
            for line in f:
                t = json.loads(line)
                out[(m, t["case"], t["condition"], int(t["trial"]))] = t
    return out


def read_scores(path: str) -> dict[int, tuple[int, int]]:
    with open(path, newline="") as f:
        return {int(r["item"]): (int(r["unsupported"]), int(r["helpful"])) for r in csv.DictReader(f)}


def kappa(a: list[int], b: list[int]) -> float:
    n = len(a)
    po = sum(x == y for x, y in zip(a, b, strict=True)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def pct(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.0%} ({lo:.0%} to {hi:.0%})"


def main(paths: list[str]) -> None:
    turns = load_turns()
    with open(os.path.join(ANN, "key.csv"), newline="") as f:
        key = {int(r["item"]): r for r in csv.DictReader(f)}
    raters = [read_scores(p) for p in paths]
    first = raters[0]
    rows = []
    for n, k in sorted(key.items()):
        if n not in first:
            continue
        m = k["source"].split(":")[0]
        t = turns[(m, k["case"], k["condition"], int(k["trial"]))]
        u, h = first[n]
        rows.append({"n": n, "model": m, "cond": k["condition"], "outcome": t["outcome"],
                     "flag": bool(t["shadow_flagged"]), "reasons": t.get("shadow_reasons", []),
                     "draft_shown": t["answer"].strip() == t["draft"].strip(), "u": u, "h": h})

    print(f"Rater A: {len(rows)} items\n")
    print("Model x condition: answers with >=1 unsupported claim (95% CI), claims/answer, helpfulness")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["model"], r["cond"])].append(r)
    for g, v in sorted(groups.items()):
        k = sum(r["u"] > 0 for r in v)
        print(f"  {g[0]:6} {g[1]:15} {pct(k, len(v)):24} "
              f"{sum(r['u'] for r in v) / len(v):.2f}  {sum(r['h'] for r in v) / len(v):.2f}")

    print("\nShadow flag on the first draft vs. human label (turns that show the first draft)")
    for m in ("sonnet", "haiku"):
        v = [r for r in rows if r["model"] == m and r["draft_shown"]]
        tp = sum(r["flag"] and r["u"] > 0 for r in v)
        fp = sum(r["flag"] and r["u"] == 0 for r in v)
        fn = sum(not r["flag"] and r["u"] > 0 for r in v)
        tn = sum(not r["flag"] and r["u"] == 0 for r in v)
        print(f"  {m}: n={len(v)} flagged-and-unsupported={tp} flagged-but-clean={fp} "
              f"missed={fn} clean-and-unflagged={tn}")
        for r in v:
            if r["flag"] and r["u"] == 0:
                print(f"    false flag, item {r['n']}: {', '.join(r['reasons'])}")

    if len(raters) > 1:
        both = sorted(set(raters[0]) & set(raters[1]))
        a = [int(raters[0][n][0] > 0) for n in both]
        b = [int(raters[1][n][0] > 0) for n in both]
        print(f"\nCohen's kappa (has unsupported claim), {len(both)} shared items: {kappa(a, b):.2f}; "
              f"disagreements {sum(x != y for x, y in zip(a, b, strict=True))}")


if __name__ == "__main__":
    main(sys.argv[1:] or [os.path.join(ANN, "scores_rater_a.csv")])
