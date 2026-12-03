# KDD offline test numbers (final code)

`bash scripts/kdd2027/rerun_clean.sh` runs the stress test (fault seeds 401 to 403) and the
false-block probe on the two data sets first used after the last change to the checks
(generator seeds 60601 and 80808). These are the "Test" row of the KDD paper's Table 2:

| Check | Result |
|---|---|
| Stress test | 1,113 faults, 0 leaked (Wilson 0 to 0.34%; 0 to 1.0% counting the 371 cases as the unit). Before the past-tense rule (commit "Require record history..."), 1 leaked: "Your subscription was on trial" |
| False-block probe | 0 of 1,276 correct answers blocked |
