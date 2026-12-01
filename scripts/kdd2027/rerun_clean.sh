#!/usr/bin/env bash
# The two offline data sets first used after the last change to the checks (seeds 60601 and 80808,
# fault seeds 401 to 403): stress test and false-block probe on the final code. No model or network.
#   bash scripts/kdd2027/rerun_clean.sh     # writes results/kdd2027/offline-clean/
set -euo pipefail
OUT=${OUT:-results/kdd2027/offline-clean}
FRESH=${FRESH:-$(mktemp -d)}
mkdir -p "$OUT"
export FINBOT_LLM_PROVIDER=fake FINBOT_GUARDRAIL=local
fb=()
for seed in 60601 80808; do
  python3 scripts/generate_synthetic.py --split test --seed "$seed" --out "$FRESH/fresh_$seed" > /dev/null
  python3 scripts/run_stress.py --data "$FRESH/fresh_$seed" --seeds 401 402 403 --persist 0.5 \
    --out "$OUT/stress-fresh_$seed.json" > "$OUT/stress-fresh_$seed.txt" || true
  fb+=(--data "$FRESH/fresh_$seed")
done
python3 scripts/run_false_block_probe.py "${fb[@]}" --out "$OUT/false-blocks.json" > "$OUT/false-blocks.txt"
sed -i "s#$FRESH/#\$FRESH/#" "$OUT/false-blocks.txt"
echo "done: $OUT"
