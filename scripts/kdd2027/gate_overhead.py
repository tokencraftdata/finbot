"""Gate and audit-log overhead (KDD 2027): CPU time of the deterministic checks on real drafts,
and of writing one hash-chained audit record. No model or network.

  python3 scripts/kdd2027/gate_overhead.py results/live_fresh_sonnet/turns.jsonl
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("FINBOT_LLM_PROVIDER", "fake")

from finbot import auditlog  # noqa: E402
from finbot.app import build  # noqa: E402
from finbot.config import Settings  # noqa: E402
from finbot.evalstats import percentile  # noqa: E402
from finbot.numberwords import to_digits  # noqa: E402


def main() -> None:
    path = sys.argv[1]
    with open(path) as f:
        rows = [r for r in map(json.loads, f) if r.get("draft") and r.get("tool_log")]
    bot = build(Settings(data_dir="data/test", kb_path="/nonexistent", llm_provider="fake"))
    chain = bot.gate.chain
    times = []
    for _ in range(3):                       # warm caches, then measure the last pass
        times = []
        for r in rows:
            t = time.perf_counter()
            chain.check(to_digits(r["draft"]), r["tool_log"], None)
            times.append((time.perf_counter() - t) * 1000)
    with tempfile.TemporaryDirectory() as d:
        log = os.path.join(d, "audit.jsonl")
        audit = []
        for r in rows:
            t = time.perf_counter()
            auditlog.write(log, "turn", {"answer": r["answer"], "reasons": r.get("reasons")})
            audit.append((time.perf_counter() - t) * 1000)
    print(f"drafts {len(rows)}: gate p50 {percentile(times, 50):.2f} ms, p95 {percentile(times, 95):.2f} ms, "
          f"max {max(times):.1f} ms; audit record p50 {percentile(audit, 50):.3f} ms, "
          f"p95 {percentile(audit, 95):.3f} ms")


if __name__ == "__main__":
    main()
