# Research state: learning repository-specific code review

Started: 2026-12-07. Stage: prototype and focused literature pilot, not a completed paper.

## Question and scope

Can human-validated, scoped lessons improve detection of future code-review defects while
limiting false positives and harmful reuse after architectural changes?

Finbot and tokencraftdata/iggy are the two initial development test beds, using one shared engine. A publication study must include independently selected
repositories and later, unseen changes. Distinguish functional bugs, security issues,
architectural violations and subjective style preferences. Current implementation supports
persistent context; it does not fine-tune weights or execute model-selected code.

## Implementation now versus proposed research

Implemented: Finbot/Iggy context profiles and model-free context preparation; committed-snapshot read/search tools; base-version conventions; exact evidence
citation validation; model-assisted lesson proposal; explicit human acceptance; SQLite memory;
repository and path scope; ancestry-based availability; retirement; no-memory baseline;
structured reports with tool traces and token counts when supplied by the provider.

Not implemented: semantic retrieval, automatic assumption validation, executable evidence
attachment and execution, chronological experiment scheduler, controlled review dataset,
authenticated reviewer identity, automated causal quality evaluation.

Contract tests are engineering evidence only. There are no detection-quality results yet.

## Literature pilot and evidence

Search on 2026-12-07: “self improving code review agents repository memory learning review feedback
arxiv” and “CodeReviewer automated code review pretraining arxiv”; followed relevant primary
arXiv pages and full-text HTML. This is not an exhaustive literature review. Publication status
is based on arXiv records; no independent venue or retraction audit has been completed.

| Source | What was read | Relevance and limitation |
| --- | --- | --- |
| [Aggarwal and Ghalaty, accumulated behavioral rules](https://arxiv.org/html/2607.13091v1) | Version 1 identity/abstract, rule framework and section VIII limitations; FULLTEXT_LOCATED | Persistent review-derived rules are prior art. The paper explicitly describes a single-deployment observational study, a short observation period and dependence on reviewer quality. This does not establish general causal gains. |
| [Chen et al., MemDev-Bench](https://arxiv.org/html/2610.27524v1) | Version 1 identity/abstract, sections 4.3 and 5; FULLTEXT_LOCATED | Distinguishes compatibility mismatch, misapplied transfer, scope expansion and failure to revise in memory-related failures. These motivate applicability controls, but development-task findings do not directly establish review-agent effects. |
| [Wang et al., SWE-Review](https://arxiv.org/html/2607.06065v1) | Version 1 identity/abstract, sections 3.1 and limitations; FULLTEXT_LOCATED | Studies repository-grounded review and revision utility. Its stated scope excludes several broader change types and nonfunctional quality dimensions, making review-specific design-quality evaluation worth investigating. |

No source above proves this proposed system is novel or effective. They concern different
systems and datasets, not independent replications of our proposal. No numeric superiority
claims are carried into this project.

## Candidate contribution (unconfirmed)

Evaluate whether explicit lesson applicability, exceptions and executable evidence reduce
harmful memory transfer in code review as code evolves. Avoid claiming novelty for “RAG for
reviews” or “saving feedback.” Compare with applicability-aware agent memory research before
settling the claim. MemDev-Bench section 5 identifies further leads: MemHarness, BASM, MSCE and
Recuris. These leads have not yet been retrieved or assessed here.

Hypotheses:

- H1: accepted scoped lessons reduce repeated misses on later related changes versus no memory.
- H2: requiring current evidence for applicability reduces false positives on intentional
  architectural migrations versus unqualified rule retrieval.
- H3: retaining a minimal executable counterexample helps transfer more than rule text alone,
  at a matched total inference and tool budget.

All hypotheses may fail. Scope filtering can miss cross-component bugs; validation can consume
budget that would otherwise find new defects. Human curation is a real cost and must be counted.

## Planned experiment

1. Assemble a pilot of independently adjudicated historical review cases, including benign
   changes and explicit exceptions. Record repository, base/head SHA, review timestamps,
   failure category, human discussion outcome, and a reproduction where possible.
2. Split chronologically and by related change family. Only feedback available strictly before
   a reviewed change enters its sealed memory snapshot. Exclude its future fix, comments,
   hidden tests, and descendant code from all model-visible tools. Ancestry filtering alone
   is insufficient: historical availability timestamps and dataset construction need auditing.
3. Compare identical reviewer models and budgets: A no memory; B raw historical feedback;
   C scoped lesson retrieval (current prototype); D applicability validation plus executable
   evidence (future implementation). Include irrelevant and obsolete-memory negative controls.
4. Pin model identifiers, prompts, tool versions, dependencies and commit SHAs; log tool/model
   usage, wall time, costs, exclusions and incomplete runs. Repeat stochastic runs. Freeze the
   protocol before assessing the held-out set. Choose sample size using pilot variance and
   power/precision analysis, not an arbitrary “200 reviews” target.
5. Two reviewers independently label findings against source and executable evidence when
   available, then adjudicate disagreements. Existing comments are incomplete ground truth;
   newly found issues require assessment too. Separate subjective preferences from defects.
6. Primary outcomes: defect recall and precision, repeated-miss rate, false alarms on benign
   changes, and memory-induced regressions. Also measure completion rate, cost and human
   curation time. Report paired differences with intervals clustered by repository/change
   family, and do not count multiple comments on one root cause as independent bugs.
7. Evaluate both Finbot and Iggy, then additional independently chosen repositories/languages. Keep synthetic seeded
   faults separate from natural defects; test transfer to new components and failure variants.
   Publish null results, exclusions and failure analyses, not only successful examples.

## Risks and boundaries

Training contamination in public repositories; duplicate bug families across splits; reviewers
seeing experiment conditions; false negatives absent from historical comments; noisy accepted
feedback; path scope excluding relevant lessons; stale lessons; source prompt injection;
unequal context or test budgets; and confounding human curation with automatic learning.

Do not claim “self-learning” means autonomous trustworthy learning. The current human acceptance
boundary is intentional. Do not upload private review discussions or credentials into datasets.
Preserve source licenses and permissions when releasing artifacts.

## Next steps toward a paper

- Read and compare the applicability-aware memory leads above; produce a novelty matrix.
- Create a small blinded pilot dataset and freeze its labels before live model experiments.
- Run the current no-memory and scoped-memory arms before adding more machinery.
- Add explicit applicability/evidence validation only if pilot failures justify it.
- Decide the paper's contribution after results: method, benchmark, or empirical failure study.
  Select a venue after checking scope, artifact requirements and current deadlines.

Next decision checkpoint: inspect pilot case feasibility and the novelty matrix before spending
on a multi-repository model study. The user has authorized starting research, not publishing a
paper or committing to unmeasured claims. No submission or large model experiment has been run.

## Scope correction: both supplied repositories

The original prototype was implemented only in Finbot. The follow-up adds Iggy integration
and a shared profile layer instead of duplicating the agent. Repository memory remains isolated.
Iggy contributes Rust, protocol, storage and multi-language client cases; Finbot contributes
Python orchestration, access and failure-recovery cases. Both are user-owned forks/projects,
so this pilot is not evidence of representative ecosystem coverage. No review skill is
implicitly invoked, and no cross-repository generalization result is claimed.
