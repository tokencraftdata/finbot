# NAACL 2027 System Demonstrations: working branch

Target track: [NAACL 2027 System Demonstrations](https://2027.naacl.org/calls/system_demonstration/).
This is an implementation and evaluation plan, not a claim that the system is submission-ready.
The existing manuscript in `docs/paper.md` remains a separate draft with its original attribution.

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
loop. See [verification layers](verification-layers.md) for configuration, cost and limits.
NeMo remains deferred; Automated Reasoning is not enabled by the Bedrock Guardrails adapter.

## Paper contribution to test

Working framing: **An inspectable payment-support system that ties answer claims to records
and exposes verification, bounded repair, and recovery decisions.**

The contribution is a useful, evaluated system and interaction design. Verification, one retry
and a template fallback are established software patterns; this implementation alone does not
establish a new ML method. The paper should explain which payment-specific claims are checked,
what the inspector lets users understand, where checks fail, and the measured tradeoffs.

Research questions:

- How much do record-bound checks reduce unsupported claims compared with the same prompted,
  tool-using model without the gate?
- How much useful answer coverage does repair or record fallback recover, and at what latency/cost?
- Can a support user identify the relevant evidence, a rejected claim and the final decision
  using the interface? Does the interface make limitations understandable?

## Work remaining before submission

| Milestone | Current status | Acceptance evidence |
|---|---|---|
| Offline inspector and reproducible scenarios | Implemented on this branch | Scenario, trace and HTTP tests; browser exercise |
| Real-model integration | Pending provider choice and access | Provider-compatible request history, bounded calls, successful end-to-end smoke runs; accurate mode labels |
| Evaluation dataset | Pending | Held-out questions and independently reviewed claim/usefulness labels; publish construction and splits |
| Matched baselines and ablations | Pending | Same data, model, prompt and budget: ungated, verification only, +repair, +record fallback |
| Evaluation results | Pending | Unsupported-claim rate, false rejection, useful/complete answer rate, abstention, repair/fallback rates, p50/p95 latency, tokens/cost; denominators and uncertainty |
| Interaction evaluation | Pending | Defined inspection tasks, task success and user feedback with appropriate participant consent |
| Reviewer installation or hosted demo | Local source launcher available | Clean-machine installation test and reviewer instructions; a hosted version needs separate access/data controls |
| Paper and video | Pending | Track-compliant manuscript, limitations, reproducibility details, short demo video and AI assistance disclosure |

Keep three types of evidence separate: fixed demonstration scenarios, fault-injection stress
tests, and uninjected live-model runs. Retain failures and incomplete answers in all reported
denominators. Do not count a refusal or partial summary as a complete useful answer. Report
per-claim and per-turn results explicitly, and use independent review rather than the same
verifier as the sole judge of its own output. Include paraphrases, ambiguous references,
multiple records, stale evidence, missing tools and unknown processor outcomes.

Known limitations for the first version:

- Offline questions are answered by deterministic scripts; editing a question is not equivalent
  to testing a general language model. Local timing is not real-model latency or cost.
- Checks are English-oriented and rule-based. A passed check is not a general factuality guarantee.
- On a multi-record question, the existing fallback can summarize only the focused record.
  A technically supported answer can therefore still be incomplete.
- Existing provider handling of internal session-state messages needs an explicit compatibility
  check before enabling live mode; successful scripted tests do not establish provider support.
- The current inspector runs independent single turns. Multi-turn context-switch cases and richer
  explanations of individual verifier reasons are follow-up work.

## Submission timing

The official call, checked November 16, 2026, lists **December 4, 2026, 23:59 AoE** as the
submission deadline, a six-page paper, up to two appendix pages, a video of at most 2.5 minutes,
and a live website or installable package reviewers can interact with. Recheck the linked call
for changes and all formatting requirements before submission. Review is single blind.

Suggested working schedule: finish the local inspection experience November 17–20; integrate
and smoke-test a real model November 21–23; run held-out evaluations and interaction checks
November 24–29; finalize the paper, installation instructions and video November 30–December 3.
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

## Clarification extension

The separate `/clarification` route provides bounded template selection and
explicit record confirmation before the existing financial-answer pipeline.
See [clarification experiments](clarification-experiments.md) for the scope,
assumptions, reproduction commands, and initial simulation findings.
