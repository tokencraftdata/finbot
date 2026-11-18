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
