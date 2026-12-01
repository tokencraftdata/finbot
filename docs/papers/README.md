# Papers

Two papers describe Finbot. They share the codebase and authors (Sandip Nandi, Apurba Bose,
Aishwarya Bose, Soovadeep Bakshi; independent researchers) but no results: no table, figure or
number appears in both.

- KDD: `kdd-2027/paper/` is the ACM acmart LaTeX source (sigconf, anonymous review); run
  `latexmk -pdf main.tex` there (needs texlive-publishers). The built copy is
  `kdd-2027/finbot-kdd2027.pdf`.
- NAACL: `naacl-2027/paper/` is the ACL LaTeX source; run `latexmk -pdf main.tex` there.

| Paper | Folder | Claims | Deadline |
|---|---|---|---|
| KDD 2027 Research (double-blind) | [kdd-2027/](kdd-2027/paper/main.tex) | Record-grounded verification, value provenance, the declarative domain format, and the evaluation that tests them: randomized faults, ablations, false blocks, live models, prompt injection, human annotation | About early February 2027 (unconfirmed) |
| NAACL 2027 System Demonstrations (single-blind) | [naacl-2027/](naacl-2027/README.md) | The interactive clarify-then-verify system: Bayesian clarification of which record the customer means, confirmation and corrections, the evidence inspector, and its evaluation with simulated customers and interface checks | December 4, 2026, 23:59 AoE |

## What goes where

| Material | KDD | NAACL |
|---|---|---|
| Gate, verifier chain, repair and record fallback | Full detail and all results | One paragraph, cites KDD |
| Value provenance | Core contribution | One sentence |
| Record identity check and strict policy mode | Part of the method | Shown in the demo, no numbers |
| Hybrid LLM policy review | Future work | Shown as an option, not evaluated |
| Stress test, ablations, false-block probe, live runs (`results/live_*`), annotation (`results/annotation_round2/`) | Reported | Not reported |
| Safety experiments: adaptive attacker, planted values, safety classifiers, harm taxonomy, live red team (`results/kdd2027/safety/`) | Reported | Not reported |
| Clarification (`docs/clarification/`, `results/clarification/`, `results/naacl2027/clarification-sim/`) | One sentence of future work | Core contribution |
| Interface and accessibility evaluation (`results/naacl2027/`) | Not reported | Reported |
| Injected-error test of the answer checks (`results/naacl2027/check-injection.json`) | Not reported | Reported (NAACL only; a separate template test, no numbers shared with KDD's stress test) |
| Sensitivity, language-model question chooser and free-text studies (`results/naacl2027/review-studies/`) | Not reported | Reported |

`results/naacl2027/live-artifact-audit.json` audits the KDD live runs. It stays in the
repository as provenance, but its findings belong to the KDD paper, not the NAACL one.

Before either submission, check that the NAACL paper's public repository link does not
break KDD's double-blind review (use an anonymized mirror for KDD).
