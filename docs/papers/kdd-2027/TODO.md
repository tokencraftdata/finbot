# KDD 2027 paper: to do (January 2027)

Set aside on 2026-11-29 after the move to the ACM template (PR 48). The source is
`paper/main.tex` and `paper/references.bib`; build with `latexmk -pdf main.tex` in `paper/`.

## Deadline

- [ ] Confirm the KDD 2027 Research track deadline and page limit (estimated early February;
      unconfirmed).

## Anonymity (double-blind)

The NAACL demo is public under the name "Finbot", so the KDD paper must not reveal it.

- [ ] Rename the system throughout the text (it says "finbot" in many places, including code
      paths such as `finbot/faultgen.py` and `finbot/judge.py`).
- [ ] Replace the "anonymized repository will be linked here" line with an anonymized mirror
      link (for example anonymous.4open.science), with no tokencraftdata or soovadeep names.
- [ ] Cite the NAACL demo in the third person (the conclusion's "companion system
      demonstration").

## Safety framing (added 2026-12-01)

The title, abstract and introduction now frame the paper around the safety of LLM agents in
financial support; the contributions are unchanged. `safety-experiments.md` lists the experiments
that would back the safety claim (adaptive attacker, planted values at scale, safety-layer
baselines, harm taxonomy, a public injection benchmark, live multi-turn attacks).

- [x] Run the safety experiments and add them to Section 6 (done 2026-12-01; see
      `results/kdd2027/safety/README.md`).
- [ ] Decide whether to normalize numbers written in words in the checks (9 of the gate's 17
      adaptive-attack failures). If so, re-test on a fresh set of goals, not the same 36.
- [ ] Trim: the main text now runs onto page 11. Fit it to the page limit once confirmed.

## Evaluation

- [ ] Second annotator on at least 50 of the 100 blinded second-round answers
      (`results/annotation_round2/`), then report Cohen's kappa in Section 6.4 and Limitations.

## References and text

- [ ] Check every reference again; fix the arXiv:2605.11039 entry, whose author is "Anonymous".
- [ ] Section 6.4 says "(Section 6.4)" while referring to itself; point it at the right place.
- [ ] Check the wording of the table captions and the figure caption (added in the ACM move).
- [ ] `naacl-2027/demo-plan.md` still mentions the removed `kdd-2027/paper.md`; update it only
      after NAACL results (public NAACL material is frozen until then).
