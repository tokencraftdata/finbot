#!/usr/bin/env bash
# Two offline test data sets generated only after the last change to the checks (the post-test
# past-tense rule): seeds 70707 and 90909, fault seeds 501 to 503. Stress test and false-block probe.
#   bash scripts/kdd2027/rerun_heldout.sh     # writes results/kdd2027/offline-heldout/
set -euo pipefail
OUT=${OUT:-results/kdd2027/offline-heldout}
FRESH=${FRESH:-$(mktemp -d)}
mkdir -p "$OUT"
export FINBOT_LLM_PROVIDER=fake FINBOT_GUARDRAIL=local
fb=()
for seed in 70707 90909; do
  python3 scripts/generate_synthetic.py --split test --seed "$seed" --out "$FRESH/fresh_$seed" > /dev/null
  python3 scripts/run_stress.py --data "$FRESH/fresh_$seed" --seeds 501 502 503 --persist 0.5 \
    --out "$OUT/stress-fresh_$seed.json" > "$OUT/stress-fresh_$seed.txt" || true
  fb+=(--data "$FRESH/fresh_$seed")
done
python3 scripts/run_false_block_probe.py "${fb[@]}" --out "$OUT/false-blocks.json" > "$OUT/false-blocks.txt"
sed -i "s#$FRESH/#\$FRESH/#" "$OUT/false-blocks.txt"
echo "done: $OUT"
