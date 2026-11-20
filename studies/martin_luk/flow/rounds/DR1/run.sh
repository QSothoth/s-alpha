#!/usr/bin/env bash
set -euo pipefail

out=/root/replication-jobs/dr1
module=studies.martin_luk.flow.rounds.DR1
python=/opt/opend-us-options/.venv/bin/python
root=$(dirname "$0")
guard=$PWD/studies/trader_replication/tests/selection_only

mkdir -p -m 700 "$out"
if [[ ! -f "$out/PREREG_CN.md" ]]; then
  cp -- "$root/PREREG_CN.md" "$out/"
  sha256sum "$out/PREREG_CN.md" > "$out/prereg.sha256"
fi

stage() {
  local unit=$1 entry=$2
  shift 2
  systemd-run --wait --collect --unit="dr1-$unit" --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -p "StandardOutput=append:$out/$unit.log" -p StandardError=inherit \
    -E RFLOW_SELECTION_ONLY=1 -E "PYTHONPATH=$guard" -E PYTHONUTF8=1 \
    -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
    "$python" -B -m "$module.$entry" "$@" >> "$out/stage-status.log" 2>&1
  printf '%s passed\n' "$unit" >> "$out/stage-status.log"
}

if [[ "${1:-all}" != all ]]; then
  stage "$@"
  exit
fi

if [[ ! -s "$out/manifest.json" ]]; then
  if [[ ! -s "$out/fit.json" ]]; then
    if [[ ! -s "$out/work/full/index.json" ]]; then
      stage build runtime build
    fi
    stage fit runtime fit
  fi
  rm -f -- "$out/work/full/"{features.npy,index.npz,index.json} "$out/work/labels.json"
  rmdir --ignore-fail-on-non-empty "$out/work/full" 2>/dev/null || [[ ! -d "$out/work/full" ]]
  stage replay run
fi
stage metrics report
if [[ -d "$out/work" ]]; then
  rm -f -- "$out/work/scores-pooled/"{PF1,S-a}.npy
  rmdir -- "$out/work/scores-pooled" "$out/work"
fi
for suite in round custody watch-script watch martin replication; do
  stage "test-$suite" runtime "$suite"
done
