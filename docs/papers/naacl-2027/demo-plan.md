# NAACL 2027 System Demonstrations: contribution and evaluation plan

Target track: [NAACL 2027 System Demonstrations](https://2027.naacl.org/calls/system_demonstration/).
This is an implementation and evaluation plan, not a claim that the system is submission-ready.
The existing manuscript in `docs/papers/kdd-2027/paper.md` remains a separate draft with its original attribution.

The implementation baseline is now merged into `main` through PR #12 (commit
`26d6cb6492611156ca80612de5a84c89f1bdefdd`). Documentation is developed on
`abose/naccl-2027-demo-doc`. Start with the [submission workspace](README.md),
[ACL manuscript](paper/main.tex) and [reviewer guide](reviewer-guide.md).
The [evaluation record](evaluation/record-2026-11-19.md) now reports exploratory policy
component results, the historical live-artifact audit and automated interface evaluation.

## Run the first demo

From the repository root, with Python 3.11 or later:

```sh
python -m finbot.demo
```

Open <http://127.0.0.1:8765>. Use `--port 8766` if necessary. Stop with Ctrl-C.
The offline demo does not require API keys or a cloud account. It uses the existing scripted
model, with an extension that retrieves both transactions in comparison questions. It does
not use the production dataset, model, storage, or tool-policy environment configuration.

Choose a scenario, edit the question or fault setting, and click **Run inspection**. Each
run creates a new in-memory session for the synthetic support account `m_100`:

1. **Retrieved evidence** shows the exact tool results used for the selected verification stage.
   Expand a result to see its fields and the policy guidance computed by the existing tool layer.
   The nested evidence view shows which fields are eligible for factual checks; entire
   third-party fields are excluded, including nested objects and numeric values.
2. **Draft & verification** shows the initial draft, one repair if needed, and a record-built
   fallback if one can be constructed. Click a stage to inspect its answer and failure codes.
   Policy statements show their verdict and supporting source passages when available.
3. **Customer answer** shows the actual final turn response, after the output guards too.
4. **Export trace** saves a versioned JSON result, including mode, applied injections, stage
   evidence, reasons, outcome and local execution counters. No hidden model reasoning is captured.
   Schema version 2 adds `trusted_evidence` and statement `checks` to each stage, and identifies
   the policy-verification mode. Existing raw evidence remains in `evidence`.

The frontend is vanilla HTML/CSS/JavaScript served by a separate local WSGI app. No asset CDN,
build service or model endpoint is needed. This local diagnostic app exposes rejected drafts;
it is not a production deployment. The launcher binds to loopback, validates Host/Origin,
accepts only a small JSON request, and never accepts client-selected identities or data paths.
The production `/v1` API and its authorization behavior are unchanged.

## Demonstration cases

| Scenario | Intervention | Expected behavior |
|---|---|---|
| A supported answer | None | Draft passes the configured checks |
| Catch a wrong status | Replace decline with approval in the first draft | Reject, repair once, return corrected draft |
| Recover after failed repair | Add an unsupported fee to draft and repair | Reject both; construct and verify a record summary |
| An unknown outcome | None; record has a processor timeout | State unknown status and require checking before retry |
| Keep two records separate | None | Preserve each transaction's amount and status |
| Catch swapped amounts | Exchange two real amounts in the first draft | Binding verifier rejects the incorrect associations; repair |
| When recovery is unavailable | Add an unsupported fee to both policy drafts | Refuse because no eligible transaction summary exists |
| A citation is not enough | Reverse the debit-card surcharge rule while retaining its source URL | Reject the unsupported sentence; repair restores source wording |

Try another question, for example `What is the status of txn_E5F6G7H8?`, or an unknown
transaction ID. Faults are applied only when applicable; the trace reports actual injections,
not just the selected setting. These cases exercise real guards and tools over fixed synthetic
fixtures. They are neither natural model errors nor a representative evaluation dataset.

The gate observer is opt-in. It snapshots answer text, reasons, focus and the evidence actually
checked, including freshly fetched evidence on repair. It does not add diagnostic drafts to
normal API responses, persisted sessions or audit records. Other observer consumers must
redact and restrict access themselves; the demo masks its exported response.

The demo runs the new policy verifier in `extractive` mode. Normal application deployments
retain the default `off` until explicitly configured. `model` mode adds an isolated,
tool-free review of each statement and quote validation, using the same bounded repair
loop. See [verification layers](../../verification/layers.md) for configuration, cost and limits.
NeMo remains deferred; Automated Reasoning is not enabled by the Bedrock Guardrails adapter.

## Paper contribution to test

Working framing: **An inspectable payment-support system that ties answer claims to records
and exposes verification, bounded repair, and recovery decisions.**

The contribution is a useful, evaluated system and interaction design. Verification, one retry
and a template fallback are established software patterns; this implementation alone does not
establish a new ML method. The paper should explain which payment-specific claims are checked,
what the inspector lets users understand, where checks fail, and the measured tradeoffs.

Intended users are payment-support engineers and reviewers debugging generated support
answers. The demo contribution consists of three connected capabilities:

1. **Inspect record-bound claims.** Connect amounts, statuses and causes to the particular
   authorized record; show which third-party fields cannot support claims. Two correct
   amounts attached to the wrong transactions still constitute an error.
2. **Inspect policy support.** Show why a real citation can accompany a false statement.
   The offline example checks source-sentence reuse; optional model review is a separate,
   fallible mode whose accuracy and cost still need measurement.
3. **Inspect recovery and its limits.** Compare the rejected draft, one repair and a verified
   record summary or refusal. Preserve each stage's evidence, including refetched records.
   A supported but incomplete fallback must remain distinguishable from a complete answer.

RARR supplies a related retrieve-and-revise approach; CaMeL motivates separation of trusted
control from external data; NeMo provides programmable conversation controls. These systems
are related work, not imported implementations or measured baselines here. Bedrock Guardrails
is an optional adapter, with Automated Reasoning explicitly unsupported. The paper should
claim a domain-specific inspection workflow only to the extent supported by evaluation;
it should not claim a new general verification algorithm or proven security guarantees.

Research questions:

- How much do record-bound checks reduce unsupported claims compared with the same prompted,
  tool-using model without the gate?
- How much useful answer coverage does repair or record fallback recover, and at what latency/cost?
- How do `off`, `extractive` and `model` policy checking trade unsupported claims against
  false rejections, especially for valid paraphrases and missing conditions?
- Can a support user identify the relevant evidence, a rejected claim and the final decision
  using the interface? Does the interface make limitations understandable?

## Work remaining before submission

| Milestone | Current status | Acceptance evidence |
|---|---|---|
| Offline inspector and eight scenarios | Merged in PR #12 | Scenario, trace and HTTP tests; browser exercise |
| Core live-model adapters and evaluation harness | Existing on main through PR #11 | `scripts/run_live.py`, provider adapters and committed `results/live_*` artifacts; audit their configurations before reuse |
| Live model in inspector / new policy reviewer | Inspector is offline only; policy model path has mocked tests | Optional inspector enhancement; real-provider smoke and measured policy-review evaluation remain pending |
| Evaluation dataset and labels | Synthetic splits, Banking77 question sets and annotation pack exist | Fresh policy and multi-record cases; independent claim/usefulness labels; documented splits and development exposure |
| Matched baselines and ablations | Core harness, judge and template condition exist; 32-case offline policy component comparison complete | Historical template condition still invokes writer; add a genuinely code-only baseline and independently scored live policy comparisons |
| Demo-extension evaluation results | Exploratory `off`/`extractive` results recorded; live `model` results pending | Independent support/completeness labels, matched comparisons, full usage accounting and uncertainty |
| Interface engineering evaluation | 18/18 browser criteria pass; no reported axe violations in ten states after fixes | Stale/error states, export fidelity, keyboard interaction and four viewport widths; incomplete contrast checks retained |
| Human interaction evaluation | Protocol, balanced assignments and annotation sheets prepared; zero participants | Consented task responses, independent scoring and participant-clustered analysis |
| Reviewer installation or hosted demo | Source launcher and reviewer guide available; fresh-environment smoke passed | Accessible download or hosted demo still required; private repository alone is insufficient |
| Paper and video | ACL manuscript includes local results and failure cases; video pending | Complete authorship, independent evaluation, reviewer access URL and video; check page limit and AI assistance disclosure |

Keep three types of evidence separate: fixed demonstration scenarios, fault-injection stress
tests, and uninjected live-model runs. Retain failures and incomplete answers in all reported
denominators. Do not count a refusal or partial summary as a complete useful answer. Report
per-claim and per-turn results explicitly, and use independent review rather than the same
verifier as the sole judge of its own output. Include paraphrases, ambiguous references,
multiple records, stale evidence, missing tools and unknown processor outcomes.

### Evaluation design to freeze before collection

Use the same questions and authorized evidence across comparisons. For the core recovery
ablation, compare a tool-using model without answer verification, verification alone,
verification plus one repair, and verification plus repair and record fallback. Keep tool
authorization in every condition. Add a code-only record-summary baseline to establish what
language generation contributes. For policy checking, hold the financial gate fixed and
compare `off`, `extractive` and `model`. Record actual calls, tokens, latency and cost because
extra verification and repair intentionally change resource usage; include a matched-budget
comparison where applicable. Freeze model versions, prompts, seeds and configurations.

Score each factual claim against independently reviewed source evidence, and each turn for
complete task resolution. Report unsupported claims / all factual claims, turns with any
unsupported claim / all turns, false rejection among supported candidates, and complete
supported answers / all questions. Also report retrieval misses, refusals, partial answers,
repair/fallback outcomes and their separate denominators. Bootstrap uncertainty by question
(or conversation for multi-turn data), preserving paired comparisons and claim clustering.

For interaction evaluation, counterbalance inspection with the UI versus the same trace in
JSON. Tasks: identify a swapped amount, locate the source contradicting a policy claim,
explain why fallback was used, and recognize incomplete or unknown answers. Record task
accuracy and time, plus explanation quality and participant feedback. Set participant count,
recruitment, consent, scoring rubric and analysis before collecting data; no participant
study has been completed for this extension. Do not treat developers' walkthroughs as one.

Existing live core results are useful artifacts, but do not establish policy-review accuracy
or inspector usability. An annotation pack is not a completed human evaluation. Seed 1013
and other splits used to fix defects are regression sets, not untouched held-out evidence;
see [data provenance](../../../data/README.md). Audit overlap with the separate core/KDD manuscript
with all authors before selecting results for an archival submission.

Known limitations for the first version:

- Offline questions are answered by deterministic scripts; editing a question is not equivalent
  to testing a general language model. Local timing is not real-model latency or cost.
- Checks are English-oriented and rule-based. A passed check is not a general factuality guarantee.
- On a multi-record question, the existing fallback can summarize only the focused record.
  A technically supported answer can therefore still be incomplete.
- Core provider adapters and committed live runs exist, but the inspector does not expose
  them. Any future live inspector mode needs end-to-end provider and session-message checks.
- The current inspector runs independent single turns. Multi-turn context-switch cases and richer
  explanations of individual verifier reasons are follow-up work.

## Submission timing

The official call, checked November 19, 2026, lists **December 4, 2026, 23:59 AoE** as the
submission deadline, a six-page paper, up to two appendix pages, a video of at most 2.5 minutes,
and a live website or installable package reviewers can interact with. Recheck the linked call
for changes and all formatting requirements before submission. Review is single blind.

Suggested working schedule: document the merged system and freeze the evaluation protocol
November 19–20; audit existing results and validate the selected live policy path November
21–23; run fresh evaluations and interaction checks November 24–29; finalize the manuscript,
reviewer package and video November 30–December 3. This schedule is a plan, not completed work.
If useful evaluation evidence is not ready, reconsider the target rather than presenting
scripted success as a research result. Observe the track's overlapping-submission restrictions.

## Checks

```sh
python -m unittest discover -s tests -p test_demo.py -v
```

The repository CI also runs Ruff, mypy, the full unittest suite, both evaluation splits and
the red-team suite. Install their dependencies using `requirements.txt` and
`infra/cdk/requirements.txt`, plus `ruff` and `mypy`.

Local validation on November 17, 2026: 532 unit tests passed; Ruff and mypy passed;
the existing scripted evaluation splits passed 41/41 and 185/185; the defended red-team
configuration stopped 34/34 scripted attacks and answered 7/7 benign look-alikes. Chrome
checks covered all seven presets, stage selection, trace download and a 390-pixel mobile
viewport, with no JavaScript errors. These are engineering checks, not live-model paper
results. The Docker image build was not run because Docker is unavailable in this workspace.

Guardrail update validated November 18, 2026: 561 unit tests passed; Ruff and mypy passed
(95 source files). The unchanged default configuration passed 41/41 development and
185/185 test cases; enabling extractive policy verification also passed 185/185 scripted
test cases. The defended red-team configuration again stopped 34/34 attacks and answered
7/7 benign cases. Chrome checks covered all eight presets, statement evidence, rejection
and repair, schema-v2 trace export and a 390-pixel mobile layout, with no JavaScript errors.
Model-assisted policy review and Bedrock responses were tested with mocks only; no live
model calls, AWS resource creation or cloud evaluation were performed.

Merged-baseline validation on November 19, 2026: 575 unit tests, Ruff and mypy (97 source
files) passed locally; scripted evaluation passed 41/41 development and 185/185 test cases,
including 185/185 with extractive policy checking. The defended red team stopped 34/34
scripted attacks and answered 7/7 benign cases. This records local engineering evidence;
hosted CI/security jobs did not run. Earlier core live-run artifacts remain separate from
these checks. The new model-policy and Bedrock paths have only mocked validation.

Evaluation follow-up on November 19, 2026: the same 575-test suite, Ruff, mypy, scripted
splits and defended red team passed after the interface changes. A 32-case component probe
found 8/16 supported candidates rejected and 4/16 unsupported candidates allowed by
extractive policy checking. The four allowances include two absent KB-lookup triggers.
These are assistant-authored exploratory fixtures; see the evaluation record for all
denominators, failure categories and limits. Browser acceptance improved from 13/18 to
18/18 criteria, and a repeated landmark issue was removed from all ten axe-scanned states.
No human usability or live policy-review result is claimed.

## Clarification extension

The separate `/clarification` route provides bounded template selection and
explicit record confirmation before the existing financial-answer pipeline.
See [clarification experiments](../../clarification/experiments.md) for the scope,
assumptions, reproduction commands, and initial simulation findings.
