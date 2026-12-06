# Verifying a payment reply with more than one reading

In the example, the transaction records a released CAD 80 authorization hold and an explicit null refund. The writer drafts “Your CAD 80 is on its way back.” That amount could refer to money previously reserved on the card or to a separate merchant refund credit. A customer who expects the credit could look for a second entry that will never appear for this synthetic payment.

| Step | What happens in this example |
| --- | --- |
| Fetch the record | The usual tenant-scoped transaction tool returns the ledger fields to the writer. |
| Interpret the draft | A BM25 search ranks a small catalog of claim definitions. The phrase matches examples for both hold release and merchant refund. |
| Check the facts | The released hold matches CAD 80. The transaction has no successful refund. |
| Decide | The top-ranked reading passes. Checking both readings blocks the draft. |
| Repair | “The CAD 80 hold was released. No separate merchant refund is recorded.” Each clause passes verification. A repeated bad draft triggers a checked record-built fallback. |
| Evaluate interpretation | Later, blinded readers see one reply and answer whether they expect a separate merchant credit. |

Run these from the repository root in a Python 3.11+ environment with the Finbot dependencies installed.

```sh
python -m scripts.kdd2027.return_readings_demo --mode top
python -m scripts.kdd2027.return_readings_demo --mode all
python -m scripts.kdd2027.return_readings_demo --mode all --repeat
```

`FINBOT_RETURN_READINGS` accepts `off` (default), `top` or `all` in the normal chatbot. All three modes retain the existing evidence gate. BM25 ranks all three schemas. The deterministic extractor collects every matching catalog interpretation, and only the first is used in `top`. An optional local model, selected with `FINBOT_RETURN_READINGS_MODEL`, can suggest interpretations of unfamiliar wording for repair. Only catalog-recognized clauses can pass an active check.

**Scope.** This is a prototype for English return-related wording about one identified payment. Activation uses a limited set of cues. Unrecognized clauses on active turns can trigger unnecessary rewrites. Each accepted event must match the latest scoped transaction lookup. A release requires `authorization_hold.status == "released"`. A refund requires `refund.status == "succeeded"`. A stated amount must match the event amount and currency. Omission of event currency inherits the transaction currency. “No separate merchant refund is recorded” requires an explicit null refund and no conflicting refund status or amount. A missing refund key, a hold release date, and a processor note cannot establish those facts. Card posting and deadline promises are outside this catalog. The experiment addresses outgoing wording after a record is identified. The NAACL demo studies how the conversation identifies the record.

## Measure what readers infer

The reader study runs offline. Each JSONL case contains a unique neutral `case_id`, a customer `question`, the final customer-visible `original` and `rewrite` replies, and a boolean ledger label `expected_refund`. Include `top` on every row for the three-arm comparison. Use the same initially generated draft and evidence for the existing gate (`original`), top-reading gate (`top`), and all-readings gate (`rewrite`). Keep refusals, clear drafts and unchanged replies in the study population.

The following commands rehearse the workflow with eight scripted cases. Start a local OpenAI-compatible model supporting JSON schema at `127.0.0.1:11434`. The example model name below is the usual Ollama tag.

```sh
study_dir=$(mktemp -d)
python -m scripts.kdd2027.return_readings_demo --pairs "$study_dir/cases.jsonl"
python -m scripts.kdd2027.reader_study predict "$study_dir/cases.jsonl" "$study_dir/predictions.jsonl" --model qwen2.5:7b
python -m scripts.kdd2027.reader_study prepare "$study_dir/predictions.jsonl" "$study_dir/audit" --per-arm 2 --seed 1205
```

The coordinator keeps the predictions and `private-key.json`. Give each reader one row from `readers.csv`, with only the customer question, reply and reader question. Use a different independent reader for each assigned row. Record their pseudonymous ID and their own `yes` or `no` choice. Complete the original CSV before scoring.

```sh
python -m scripts.kdd2027.reader_study score "$study_dir/predictions.jsonl" "$study_dir/audit"
```

For each arm, let `p` be the model's probability of a “yes” response. Predicted error is `1 − p` when a separate credit is warranted and `p` otherwise. Human error is 1 when the response disagrees with the record label and 0 otherwise. The prediction-powered estimate is the mean predicted error across all cases plus the mean of **human error minus predicted error** on randomly assigned audited cases. The report also gives the direct human sample mean. A positive baseline-minus-rewrite difference favors the all-readings gate.

Predictions are fixed before randomization. Each arm receives an equal-sized random sample, and each case appears in at most one human assignment. Scoring checks the population fingerprint, displayed wording and complete responses. The difference intervals use simultaneous 95% Hoeffding bounds on the arm corrections. They can span the full range in a pilot. The estimate concerns this fixed case population and the sampled reader population. [Prediction-powered inference](https://arxiv.org/abs/2301.09633)

For the paper, freeze the policy and collect fresh model-written drafts plus independently checked record labels. Include cases with an actual refund, release-only cases and clearly worded controls. Distinguish mistaken expectations of a credit from missed real refunds when interpreting the overall error rate. Report the rewrite and refusal rates on already-clear replies as well. The scripted cases and proxy predictions demonstrate execution only.
