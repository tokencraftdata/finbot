# KDD 2027 paper: to do (January 2027)

Set aside on 2026-11-29 after the move to the ACM template (PR 48). The source is
`paper/main.tex` and `paper/references.bib`; build with `latexmk -pdf main.tex` in `paper/`.

## Deadline

- [ ] Confirm the KDD 2027 Research track deadline and page limit (estimated early February;
      unconfirmed).

## Anonymity (double-blind)

The NAACL demo is public under the name "Finbot", so the KDD paper must not reveal it.

- [x] Rename the system throughout the text (done in the 2026-12-01 restructure) (it says "finbot" in many places, including code
      paths such as `finbot/faultgen.py` and `finbot/judge.py`).
- [ ] Replace the "anonymized repository will be linked here" line with an anonymized mirror
      link (for example anonymous.4open.science), with no tokencraftdata or soovadeep names.
- [x] Cite the NAACL demo in the third person: arXiv:2611.40576 (`nandi2026finbot`), cited in
      Related work (2026-12-01). Update to the NAACL proceedings entry if it is accepted.

## Safety framing (added 2026-12-01)

The title, abstract and introduction now frame the paper around the safety of LLM agents in
financial support; the contributions are unchanged. `safety-experiments.md` lists the experiments
that would back the safety claim (adaptive attacker, planted values at scale, safety-layer
baselines, harm taxonomy, a public injection benchmark, live multi-turn attacks).

- [x] Run the safety experiments and add them to Section 6 (done 2026-12-01; see
      `results/kdd2027/safety/README.md`).
- [x] Read numbers written in words in the checks (`finbot/numberwords.py`, 2026-12-01); fresh
      goals 15/36 -> 4/36 with the gate alone.
- [ ] Remaining adaptive gaps on the fresh set: slash dates ("03/12/2026") are not checked, and
      "expected" is not in the timeline check's future-tense list. Any fix needs another fresh goal set.
- [x] Stress-test leak of 1 of 2,991 on current `main` ("Expected settlement date: Dec 10" on a
      dispute whose respond-by date is 12-10): fixed by `date_binding_check`; offline numbers re-run
      and Sections 6.2 and 6.3 updated (refusals fell from 327 to 97 with later code).
- [x] Story review (2026-12-01, restructured the same day): (1) contributions list omits the RQ5 safety results, and Scope says
      "we do not claim robustness to adaptive attackers" while RQ5 tests it; (2) Section 6 reads as a
      development log (rounds, fixes, intermediate versions): lead with the final system on clean sets,
      fold the history into one paragraph; (3) say in the intro that the gate is the first of two
      layers (gate + judge: 0 of 36 adaptive goals); (4) rename the system for anonymity.
- [x] Trim: restructure brought the main text to about 6.5 pages (references start on page 7).
- [x] Trust-boundary figure added (2026-12-02). Second annotator's kappa added 2026-12-03.
- [ ] Before submission: the anonymized repository must also not say "finbot" (package name, paths).

## Evaluation

- [x] Second annotator on 53 of the 100 blinded second-round answers (2026-12-03,
      `results/annotation_round2/scores_rater_b.csv`, `agreement.txt`,
      `scripts/kdd2027/annotation_agreement.py`): kappa 0.79 on unsupported, 0.73 quadratic on
      helpfulness; reported in Section 6 and Limitations.

## References and text

- [ ] Check every reference again; fix the arXiv:2605.11039 entry, whose author is "Anonymous".
- [ ] Section 6.4 says "(Section 6.4)" while referring to itself; point it at the right place.
- [ ] Check the wording of the table captions and the figure caption (added in the ACM move).
- [ ] `naacl-2027/demo-plan.md` still mentions the removed `kdd-2027/paper.md`; update it only
      after NAACL results (public NAACL material is frozen until then).

## Revision after two external reviews (2026-12-02)

- [x] Past-tense transient status needs record history (post-test change, disclosed in 6.2).
- [x] Trust-boundary figure, domain table, binding definition, audit log and gate overhead.
- [x] Record vs. help-question split (`scripts/kdd2027/split_record_help.py`).
- [x] Error analysis of clean answers marked unsupported (`results/annotation_round2/error_analysis.md`).
- [ ] Live Claude runs on the final code (`results/kdd2027/live-final/`), then update Tables 4, 5, 8,
      the latency/cost table (`tab:cost`) and RQ3 text.
- [ ] Open-model runs (Qwen 2.5 7B agent, Llama 3.1 8B judge) from branch `kdd/ollama-runs`.
- [ ] Larger adaptive attack (60 goals, DeepSeek-V3.2) -> Table 6.
- [ ] MiniCheck baseline on fact-bearing sentences -> Table 8.
- [ ] Anonymized repository link (needs the user).

## Third review (2026-12-03, weak accept / accept)

- [x] Held-out offline sets after the post-test past-tense rule (seeds 70707, 90909; `scripts/kdd2027/rerun_heldout.sh`): 0/1,149 leaks, 0/1,276 false blocks; Table 3 also shows the pre-rule 1/1,113.
- [x] Judge with the record-built answer bypassing it (`scripts/kdd2027/judge_fallback_bypass.py`): refusals 20.9% Haiku, 22.9% Sonnet; draft-level comparison (11.3% vs 71.3%) in Section 6.4.
- [x] Completeness check described in Section 3; Table 10 prose matches its caption.
- [ ] Anonymized repository link (page 1 placeholder).
