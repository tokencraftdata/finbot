# KDD offline numbers re-run on the final code

`bash scripts/kdd2027/rerun_offline.sh` (no model, no network) re-runs the randomized stress
test (seeds 301 to 303 on six data sets), the ablations, the false-block probe, the binding
probe and the fallback-refusal comparison after the record identity check, strict policy mode
and hybrid review were merged (PR 14). Every count matches the KDD paper's Sections 6.2 and 6.3:

| Check | Result |
|---|---|
| Stress test, six data sets | 2,991 faults injected; 1,427 repaired, 1,237 record-built, 327 refused, 0 leaked |
| Ablations (dev / held-out) | as in the paper, e.g. no Reason verifier 3.3% / 6.2% leaked, no fallback 53.7% / 52.2% refused |
| False-block probe | 0 of 4,016 correct answers blocked |
| Binding probe | 0 of 320 swapped answers allowed, 0 of 320 correct answers blocked |
| Fallback refusals (repair off) | 37.1% to 6.0% (dev), 38.4% to 7.7% (held-out) |

The re-run found one break: `scripts/run_ablation.py`'s template-only gate did not accept the
`extra_verifiers` argument the merged gate now passes. It now accepts and ignores it (template
answers are record-built, so the policy-document checks do not apply), which is what the
original run did.
