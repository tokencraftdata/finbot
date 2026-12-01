# KDD offline test numbers (final code)

`bash scripts/kdd2027/rerun_clean.sh` runs the stress test (fault seeds 401 to 403) and the
false-block probe on the two data sets first used after the last change to the checks
(generator seeds 60601 and 80808). These are the "Test" row of the KDD paper's Table 2:

| Check | Result |
|---|---|
| Stress test | 1,113 faults; 544 repaired, 527 record-built, 41 refused, 1 leaked ("Your subscription was on trial": a past-tense transient status, allowed by design) |
| False-block probe | 0 of 1,276 correct answers blocked |
