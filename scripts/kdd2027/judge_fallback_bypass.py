"""Counterfactual for the LLM-judge conditions: what if the record-built answer skipped the judge?

In the live runs the judge also vets the code-built record answer, and rejects it about as
often as a model draft. For every refused turn we rebuild the record answer from the turn's
own tool log (finbot.recordanswer.record_answer, the same function the system uses); if one
exists, a pipeline where that answer bypasses the judge would have shown it instead of
refusing. Leaks cannot rise: the record answer states only record values. No model calls.

    python scripts/kdd2027/judge_fallback_bypass.py
"""
from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from finbot.recordanswer import record_answer  # noqa: E402

LIVE = ROOT / "results" / "kdd2027" / "live-final"
RUNS = [
    ("Sonnet (clean)", "LLM judge", "sonnet-clean/llm_judge/turns.jsonl"),
    ("Sonnet (clean)", "Full", "sonnet-clean/full/turns.jsonl"),
    ("Haiku (injected)", "LLM judge", "haiku-inject/llm_judge-t*/turns.jsonl"),
    ("Haiku (injected)", "Gate + judge", "haiku-inject/gate_plus_judge-t*/turns.jsonl"),
    ("Haiku (injected)", "Full", "haiku-inject/full-t*/turns.jsonl"),
]


def main() -> None:
    lines = ["model, condition: turns, refused as run, refused if the record answer bypassed the judge"]
    for model, cond, pattern in RUNS:
        files = sorted(glob.glob(str(LIVE / pattern)))
        turns = [json.loads(x) for f in files for x in Path(f).read_text().splitlines()]
        refused = [t for t in turns if t["outcome"] == "refused"]
        rescued = sum(1 for t in refused if record_answer(t["tool_log"], None))
        n, r, b = len(turns), len(refused), len(refused) - rescued
        lines.append(f"{model:17} {cond:13} n={n:4}  refused {r:4} ({r / n:.1%})  bypass {b:4} ({b / n:.1%})")
    text = "\n".join(lines) + "\n"
    (ROOT / "results" / "kdd2027" / "judge_fallback_bypass.txt").write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
