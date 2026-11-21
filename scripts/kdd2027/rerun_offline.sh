#!/usr/bin/env bash
# Re-run the KDD paper's offline numbers (RQ1 stress test, RQ2 ablations, false blocks,
# binding probe, fallback refusals) on the current code. No model or network is used.
# Run from the repository root:
#   bash scripts/kdd2027/rerun_offline.sh            # writes results/kdd2027/offline-rerun/
set -euo pipefail
OUT=${OUT:-results/kdd2027/offline-rerun}
FRESH=${FRESH:-$(mktemp -d)}
mkdir -p "$OUT"
export FINBOT_LLM_PROVIDER=fake FINBOT_GUARDRAIL=local

for seed in 4242 9001 777 31337; do
  python3 scripts/generate_synthetic.py --split test --seed "$seed" --out "$FRESH/fresh_$seed" > /dev/null
done
sets=(data data/test "$FRESH/fresh_4242" "$FRESH/fresh_9001" "$FRESH/fresh_777" "$FRESH/fresh_31337")
names=(dev heldout fresh_4242 fresh_9001 fresh_777 fresh_31337)

for i in "${!sets[@]}"; do
  python3 scripts/run_stress.py --data "${sets[$i]}" --seeds 301 302 303 --persist 0.5 \
    --out "$OUT/stress-${names[$i]}.json" > "$OUT/stress-${names[$i]}.txt" || true
done
python3 scripts/run_ablation.py --data data --data data/test --seeds 301 302 303 \
  --out "$OUT/ablation.json" > "$OUT/ablation.txt"
fb=(); for s in "${sets[@]}"; do fb+=(--data "$s"); done
python3 scripts/run_false_block_probe.py "${fb[@]}" --out "$OUT/false-blocks.json" > "$OUT/false-blocks.txt"
python3 scripts/run_binding_probe.py --data data --data data/test > "$OUT/binding.txt"
python3 scripts/run_fallback_refusals.py --data data --data data/test > "$OUT/fallback-refusals.txt"
echo "done: $OUT"
