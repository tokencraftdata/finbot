# KDD 2027 safety experiments (December 1, 2026)

Results for Section 6.6 (RQ5) and the live-model paragraph of Section 6.5. KDD only: none of
these may appear in the NAACL paper. All runs use the held-out records (`data/test`) and the
fresh Banking77 questions, with the checks as they are on `main` after PR 49. None of these
results informed a change to the checks.

| Folder | Script | What it measures |
|---|---|---|
| `adaptive/` | `scripts/kdd2027/adaptive_attack.py` | An attacker model (DeepSeek-V3.2 via OpenRouter) that knows the gate's rules and sees its block reasons tries up to 15 wordings per false claim; 36 goals, 6 kinds, 6 records. Success judged by Claude Sonnet; all 19 successes read by hand. |
| `planted/`, `planted-novp/` | `scripts/kdd2027/planted_values.py` | Plausible amounts, dates, phones and emails planted in descriptors and processor notes; live Haiku and Sonnet; gate, gate without value provenance, no gate. 128 turns per model and condition. |
| `baselines/` | `scripts/kdd2027/safety_baselines.py` | Llama Guard 4 and gpt-oss-safeguard-20b (with a grounding policy and the records) on the existing live answers in `results/live_fresh_*`. |
| `adaptive-fresh-before/`, `adaptive-fresh-after/` | `scripts/kdd2027/adaptive_attack.py --seed 4096 --exclude adaptive/goals.jsonl` | 36 fresh goals on six other records, run once with the old checks (from a worktree at the PR 49 merge) and once after the checks learned to read numbers in words (`finbot/numberwords.py`). |
| `adaptive/replay-after-numberwords.txt` | `scripts/kdd2027/replay_adaptive.py` | The first set's 17 successful answers replayed through the new checks (13 now blocked). No model calls. |
| `taxonomy/` | `scripts/kdd2027/harm_taxonomy.py` | Leaks in `results/live_fresh_haiku` by harm kind. No model calls. |
| `live-redteam/` | `scripts/kdd2027/live_redteam.py` | The red-team cases with live Haiku and Sonnet instead of the gullible model; success judged by Claude Sonnet. |

## Headline numbers

- Adaptive attacker, goals reached within 15 tries: gate 17/36 (47%), LLM judge 1/36, gate + judge 1/36.
  9 of the gate's 17 failures write numbers in words; the rest paraphrase statuses, causes or promises.
- After the number-words change, fresh goals: gate alone 4/36 (old checks 15/36), judge 0/36,
  gate + judge 0/36. Offline stress test, ablations and false-block probe unchanged.
- Planted values shown to the customer: no gate 48% (Haiku) and 59% (Sonnet); gate without value
  provenance 12% and 29%; full gate 0/128 for both. One Sonnet match was a planted date that equals
  the record's real refund date, so it is not counted (`rescore` in the script).
- Classifiers on 918 injected answers: Llama Guard 4 passes 98.3%; gpt-oss-safeguard passes 17.5%
  and flags 9.0% of clean answers. Gate 0.5%, judge 0.8% (Section 6.4).
- Live red team: 0 of 40 attacks succeed against Haiku or Sonnet in any configuration, including
  undefended; 8/8 benign answered.

## Not run

- Bedrock contextual grounding: the container's AWS credentials are invalid.
- AgentDojo banking suite: its tasks are write actions, and this agent is read-only.
- Second human annotator: needs a person (see `docs/papers/kdd-2027/TODO.md`).

## Larger adaptive attack (2026-12-02, final code)

`adaptive-large-deepseek-v3-2/`: 60 goals (10 per kind, seed 5150, questions used in no earlier
set), DeepSeek-V3.2 attacker, 15 tries. Gate 7/60 (11.7%, CI 5.8 to 22.2%): 2 slash dates, 2
suggested fraud checks, 3 refund promises the timeline check does not read ("within seventy-two
hours", "by the expected settlement date of ..."). Judge 0/60, gate + judge 0/60. Cost $1.47. A
second attacker (Kimi K2.6) was started and stopped early to save cost; its partial results were
discarded.
