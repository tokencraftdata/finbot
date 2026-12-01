# KDD offline numbers re-run on the final code

`bash scripts/kdd2027/rerun_offline.sh` (no model, no network) re-runs the randomized stress
test (seeds 301 to 303 on six data sets), the ablations, the false-block probe, the binding
probe and the fallback-refusal comparison. Re-run on 2026-12-01 after the number-words rewrite
(`finbot/numberwords.py`) and the date-field check (`date_binding_check` in
`finbot/guardrails.py`). These are the numbers in the KDD paper's Sections 6.2 and 6.3:

| Check | Result |
|---|---|
| Stress test, six data sets | 2,991 faults injected; 1,434 repaired, 1,460 record-built, 97 refused, 0 leaked |
| Ablations (dev / held-out) | e.g. no Reason verifier 3.3% / 6.2% leaked, no fallback 52.8% / 52.0% refused |
| False-block probe | 0 of 4,016 correct answers blocked |
| Binding probe | 0 of 320 swapped answers allowed, 0 of 320 correct answers blocked |
| Fallback refusals (repair off) | 37.1% to 3.6% (dev), 38.4% to 2.3% (held-out) |

Before the date-field check, current code let 1 of 2,991 faults through (held-out, fault seed
303): "Expected settlement date: Dec 10" on a dispute whose respond-by date is 2026-12-10. The
earlier run of this folder (PR 14 code) had 0 leaks and more refusals (327); refusals fell
because later changes let more record-built answers through.
