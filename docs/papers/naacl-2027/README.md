# NAACL 2027 demo submission workspace

Working title: **Finbot: Inspectable Verification and Recovery for Financial Support Conversations**.
Status: working paper with exploratory component results and automated interface evaluation;
human evaluation and live policy comparisons remain pending. Baseline: merged PR #12,
`26d6cb6492611156ca80612de5a84c89f1bdefdd`. Documentation branch: `abose/naccl-2027-demo-doc`.

## The first three documentation steps

1. [Contribution and evaluation plan](demo-plan.md): system contribution, users,
   research questions, baselines, measurement protocol and implementation status.
2. [ACL manuscript source](paper/main.tex): separate demo paper with architecture,
   walkthrough, related work, evaluation protocol, limitations, ethics and AI disclosure.
3. [Reviewer guide](reviewer-guide.md): no-key installation, eight reproducible scenarios,
   expected outcomes, trace interpretation and troubleshooting.

## Evaluation work completed locally

The [evaluation record](evaluation/README.md) contains the 32-case policy-component experiment,
audit of seven historical live-run artifacts, browser results before and after interface fixes,
and reproduction commands. The updated manuscript reports these measured results with their
limits. The [participant-study protocol](evaluation/participant-study.md) and prepared kit
support the next human evaluation; no participants or independent annotation results are claimed.

The final interface passed 18/18 engineering checks and had no reported axe violations across
ten scanned states (one incomplete contrast check per state still needs manual review). The
policy experiment retained its failures: eight valid paraphrases rejected and four unsupported
candidates allowed, of which two lacked a KB trigger. Read the report before interpreting
these component counts as evidence about the whole system.

The core research manuscript [../kdd-2027/paper.md](../kdd-2027/paper.md), attributed to Sandip Nandi, remains
unchanged. The software's MIT copyright notice also remains unchanged. Git commit identity
does not determine paper authorship. Authors, order, affiliations and corresponding author
must be agreed before replacing the explicit working-draft author placeholder.

## Official requirements

Checked November 19, 2026 against the [System Demonstrations call](https://2027.naacl.org/calls/system_demonstration/).
Use the call as the authority if it changes.

| Item | Requirement / action |
|---|---|
| Deadline | December 4, 2026, 23:59 AoE; December 5, 03:59 US/Pacific |
| Review | Single blind: include agreed authors and affiliations |
| Paper | Up to six content pages; up to two appendix pages; references and optional ethics/broader-impact material have extra space |
| Evaluation | Required; complete measured evaluation before submission |
| Video | At most 2.5 minutes; prepare an accessible screencast |
| Reviewer access | Accessible live demo or downloadable installable package |
| AI assistance | Disclose coding, research and writing assistance in acknowledgements |
| Originality | Resolve overlap with the core manuscript and any other archival submission |

Links: [conference](https://2027.naacl.org/),
[OpenReview demo track](https://openreview.net/group?id=aclweb.org/NAACL/2027/Demo_Track),
[official ACL style](https://github.com/acl-org/acl-style-files),
[publication ethics](https://www.aclweb.org/adminwiki/index.php/ACL_Policy_on_Publication_Ethics).
Create/verify OpenReview author profiles early; personal-email activation can take two weeks.

## Build the manuscript

The `paper/` directory is a standalone LaTeX project, suitable for a local TeX installation
or upload to Overleaf. It vendors unmodified official style files; their pinned source and
checksums are recorded in [TEMPLATE.md](paper/TEMPLATE.md).

From the repository root, with TeX Live/MacTeX and `latexmk` installed:

```sh
cd docs/naacl-2027/paper
latexmk -pdf -interaction=nonstopmode -halt-on-error main.tex
```

Alternatively run `pdflatex main`, `bibtex main`, then `pdflatex main` twice. The generated
`main.pdf` and auxiliary files are ignored by Git. Codex's built-in LaTeX editor can also
open and compile this folder without a terminal TeX installation.

The draft uses the official `preprint` option to retain authors and page numbers. The
template's `review` option anonymizes authors and is unsuitable for this single-blind call.
Confirm the final required option with the current track instructions. Do not change margins,
font sizes or style files to fit the limit. Pending results are explicitly identified in the
text; no fabricated result rows or invented author details are supplied.

Documentation validation on November 19, 2026: the manuscript compiled successfully with
the desktop editor's LaTeX compiler; all 19 demo tests and an HTTP smoke check of all eight
presets passed in a fresh Python 3.12 environment without third-party packages. Local links,
bibliography keys and the unmodified upstream style copies were checked. Final PDF page-count
and visual inspection remain part of submission preparation; compilation alone does not
establish layout or page-limit compliance.

## Submission blockers

- [ ] Agree authorship, affiliations, contact details and relationship to the core manuscript.
- [x] Prepare a versioned exploratory policy set, reproducible local runner and study protocol.
- [x] Audit existing live artifacts and document provenance/measurement gaps.
- [x] Complete automated interface evaluation, address findings and save evidence.
- [ ] Freeze independent evaluation cases, provider configuration and participant materials for collection.
- [ ] Complete independent scoring and policy-mode comparisons; report failures and uncertainty.
- [ ] Complete the planned interaction evaluation, or justify an alternative rigorous evaluation.
- [ ] Resolve provenance and dataset-exposure gaps before reusing core results for new claims.
- [x] Add measured local results and reproducibility details to the paper; retain remaining study plans.
- [ ] Provide a reviewer-accessible package/demo and replace the manuscript's access placeholder.
- [ ] Test that artifact from an account without private repository access; record checksum/revision.
- [ ] Record the video, add its link and confirm the duration.
- [ ] Confirm AI disclosure with all authors; remove all working-draft notes.
- [ ] Compile and visually inspect the final PDF; check content/appendix limits and all links.
- [ ] Confirm OpenReview profiles and submit only after author approval.

The repository is currently private. Its GitHub URL is not sufficient reviewer access.
No public release, hosted deployment, video, participant study or conference submission is
created by this documentation change. A live-model inspector is an optional enhancement;
the call permits an installable package, and the offline interface must remain labelled.
