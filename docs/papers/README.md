# Papers

Two papers describe Finbot. They share the codebase but no results: no table, figure or
number appears in both, and each cites the other for what it does not report.

| Paper | Folder | Claims | Deadline |
|---|---|---|---|
| KDD 2027 Research (double-blind) | [kdd-2027/](kdd-2027/paper.md) | Record-grounded verification, value provenance, the declarative domain format, and the evaluation that tests them: randomized faults, ablations, false blocks, live models, prompt injection, human annotation | About early February 2027 (unconfirmed) |
| NAACL 2027 System Demonstrations (single-blind) | [naacl-2027/](naacl-2027/README.md) | The interactive clarify-then-verify system: Bayesian clarification of which record the customer means, confirmation and corrections, the evidence inspector, and its evaluation with simulated customers and interface checks | December 4, 2026, 23:59 AoE |

## What goes where

| Material | KDD | NAACL |
|---|---|---|
| Gate, verifier chain, repair and record fallback | Full detail and all results | One paragraph, cites KDD |
| Value provenance | Core contribution | One sentence |
| Record identity check and strict policy mode | Part of the method | Shown in the demo, no numbers |
| Hybrid LLM policy review | Future work | Shown as an option, not evaluated |
| Stress test, ablations, false-block probe, live runs (`results/live_*`), annotation (`results/annotation_round2/`) | Reported | Not reported |
| Clarification (`docs/clarification/`, `results/clarification/`) | One sentence of future work | Core contribution |
| Interface and accessibility evaluation (`results/naacl2027/`) | Not reported | Reported |

`results/naacl2027/live-artifact-audit.json` audits the KDD live runs. It stays in the
repository as provenance, but its findings belong to the KDD paper, not the NAACL one.

Before either submission, check that the NAACL paper's public repository link does not
break KDD's double-blind review (use an anonymized mirror for KDD).
