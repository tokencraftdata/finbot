"""Agreement between the two annotators of the round-2 blinded sample.

Reads results/annotation_round2/scores_rater_{a,b}.csv, keeps the items both
scored, and reports Cohen's kappa on "has >=1 unsupported claim" and weighted
kappa on helpfulness (1-5), with a percentile bootstrap over items.

    python scripts/kdd2027/annotation_agreement.py
"""
from __future__ import annotations

import csv
import random
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "results" / "annotation_round2"


def load(name: str) -> dict[int, tuple[int, int]]:
    out = {}
    with open(DIR / name, newline="") as fh:
        for r in csv.DictReader(fh):
            if r["unsupported"] != "" and r["helpful"] != "":
                out[int(r["item"])] = (int(r["unsupported"]), int(r["helpful"]))
    return out


def kappa(pairs, cats, weight=lambda i, j: 0 if i == j else 1) -> float:
    n = len(pairs)
    observed = sum(weight(a, b) for a, b in pairs) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    expected = sum(ca[i] * cb[j] * weight(i, j) for i in cats for j in cats) / n / n
    return 1 - observed / expected if expected else float("nan")


def boot(pairs, fn, reps=10000, seed=7):
    rng = random.Random(seed)
    vals = sorted(fn([rng.choice(pairs) for _ in pairs]) for _ in range(reps))
    vals = [v for v in vals if v == v]
    return vals[int(0.025 * len(vals))], vals[int(0.975 * len(vals)) - 1]


def main() -> None:
    a, b = load("scores_rater_a.csv"), load("scores_rater_b.csv")
    items = sorted(set(a) & set(b))
    lines = [f"Items scored by both raters: {len(items)}"]

    unsup = [(int(a[i][0] > 0), int(b[i][0] > 0)) for i in items]
    k = kappa(unsup, [0, 1])
    lo, hi = boot(unsup, lambda p: kappa(p, [0, 1]))
    agree = sum(x == y for x, y in unsup)
    lines.append(
        f"Unsupported (>=1 claim): agree {agree}/{len(items)}, "
        f"A positive {sum(x for x, _ in unsup)}, B positive {sum(y for _, y in unsup)}, "
        f"kappa {k:.2f} (95% bootstrap {lo:.2f} to {hi:.2f})"
    )
    lines.append(f"  disagreements: items {[i for i, (x, y) in zip(items, unsup, strict=True) if x != y]}")
    lines.append(f"  exact claim count agree: {sum(a[i][0] == b[i][0] for i in items)}/{len(items)}")

    helpful = [(a[i][1], b[i][1]) for i in items]
    cats = [1, 2, 3, 4, 5]
    quad = lambda i, j: (i - j) ** 2  # noqa: E731
    lin = lambda i, j: abs(i - j)  # noqa: E731
    qlo, qhi = boot(helpful, lambda p: kappa(p, cats, quad))
    lines.append(
        f"Helpfulness: exact {sum(x == y for x, y in helpful)}/{len(items)}, "
        f"within one point {sum(abs(x - y) <= 1 for x, y in helpful)}/{len(items)}, "
        f"mean A {sum(x for x, _ in helpful) / len(items):.2f} B {sum(y for _, y in helpful) / len(items):.2f}"
    )
    lines.append(
        f"  kappa unweighted {kappa(helpful, cats):.2f}, linear {kappa(helpful, cats, lin):.2f}, "
        f"quadratic {kappa(helpful, cats, quad):.2f} (95% bootstrap {qlo:.2f} to {qhi:.2f})"
    )
    text = "\n".join(lines) + "\n"
    (DIR / "agreement.txt").write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
