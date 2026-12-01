# Live Claude API spend (2026-11-18)

Measured from every API response's usage block (Haiku 5.5 $0.10/$0.50, Sonnet 5.5 $2/$10 per MTok).

| Run | Cost |
|---|---|
| Haiku 5.5 smoke + first full attempt (crashed on the injection bug, then hit the usage limit) | $0.09 |
| Sonnet 5.5 paper core (includes about $4.80 from shards lost to a container restart) | $18.98 (Haiku judge $0.37 of that) |
| Haiku 5.5 full plan (includes about $1.30 lost to the same restart) | $7.79 |
| **Total** | **$26.86** |

Haiku 5.5 is about $0.0007 per turn with --inject, and Sonnet 5.5 is about $0.0095 per turn.
`grounding_only` was not run: it needs the Bedrock contextual grounding guardrail and AWS credentials.

## Fresh Banking77 re-run (2026-11-18, after the gate fixes in 0e4bc5b)

data/test/banking77_fresh.jsonl: 310 questions from the Banking77 training split.

| Run | Cost |
|---|---|
| Sonnet 5.5: full, no_gate, llm_judge; 1 trial; Haiku 5.5 judge (results/live_fresh_sonnet) | $8.46 (judge $0.20) |
| Haiku 5.5: 5 conditions; 3 trials; --inject (results/live_fresh_haiku) | $4.18 |
| **Re-run total** | **$12.64** |

**Live spend across both rounds: $39.50**

## KDD safety experiments (2026-12-01)

Claude calls use TG_ANTHROPIC_API_KEY; open-weight models go through OpenRouter. Claude costs for
the planted-value and red-team runs are estimates from token counts; the Console has the exact figure.

| Run | Cost |
|---|---|
| Planted values: Haiku + Sonnet, 3 conditions, 768 turns (results/kdd2027/safety/planted*) | about $5 (3.2M tokens) |
| Live red team: Haiku + Sonnet, 3 configs, Sonnet judge (results/kdd2027/safety/live-redteam) | about $2 |
| Adaptive attacker: DeepSeek-V3.2 attacker, Sonnet success judge, Haiku gate judge | $0.77 |
| Safety classifiers: Llama Guard 4, gpt-oss-safeguard-20b (OpenRouter) | $0.24 |
| Adaptive attacker on fresh goals, before and after the number-words change | $1.32 |
| **Total** | **about $9** |
