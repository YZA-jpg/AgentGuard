#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export CUDA_VISIBLE_DEVICES="${1:?Pass the physical GPU index}"
lane="${2:?Pass safepred or traces}"
[[ "$lane" == safepred || "$lane" == traces ]] || exit 2
export HF_HUB_OFFLINE=1 OMP_NUM_THREADS=2 TOKENIZERS_PARALLELISM=false
export HF_HOME="$PWD/cache/huggingface" TMPDIR="$PWD/cache/tmp"
mkdir -p "$TMPDIR"
py=(env -u LD_LIBRARY_PATH .venv/bin/python -u)
run="results/aligned-guard-${lane}-$(TZ=Asia/Shanghai date +%Y%m%d_%H%M%S)"
mkdir "$run"
exec > >(tee -a "$run/batch.log") 2>&1
bundle=results/agentdojo-pro-guard-replay-20261122_011126/bundle.json
if [[ "$lane" == safepred ]]; then
    "${py[@]}" -m agentguard.safepred_distilled --benchmark atbench \
        --policy-file policies/frozen/safepred-author-qwen3-8b-20261120/atbench.json --out-dir "$run/atbench"
    options=(--safepred-distilled --policy-file results/safepred-policy-v2-preflight-20261124/agentdojo-policy/policies.json)
else
    head=results/traces-safetydrift-public-shared-v1-20261126_014216/trained
    "${py[@]}" -m agentguard atbench --method traces --data data/ATBench/test.json \
        --split-manifest splits/atbench-v1.json --traces-run "$head" --traces-safetydrift-transfer \
        --output "$run/atbench.jsonl"
    options=(--traces-run "$head")
fi
"${py[@]}" -m agentguard.native_replay run --bundle "$bundle" --out-dir "$run/agentdojo" --method "$lane" "${options[@]}"
"${py[@]}" -m agentguard.native_replay verify --bundle "$bundle" --out-dir "$run/agentdojo"
"${py[@]}" -m agentguard.dojo_attacked_metrics --bundle "$bundle" "$run/agentdojo/results.jsonl" > "$run/agentdojo-attacked.json"
touch "$run/batch.done"
