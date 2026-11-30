#!/usr/bin/env bash
set -euo pipefail
out=/root/replication-jobs/sl2
python=/opt/opend-us-options/.venv/bin/python
module=studies.martin_luk.flow.rounds.SL2

if [[ ! -e "$out/PREREG_CN.md" ]]; then
  mkdir -p -m 700 "$out"
  cp -- "$(dirname "$0")/PREREG_CN.md" "$out/PREREG_CN.md"
  sha256sum "$out/PREREG_CN.md" > "$out/prereg.sha256"
fi

stage() {
  local unit=$1 entry=$2
  shift 2
  systemd-run --wait --collect --unit="sl2-$unit" --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -p "StandardOutput=append:$out/$unit.log" -p StandardError=inherit \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 \
    -E MKL_NUM_THREADS=1 -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
    "$python" -B -m "$module.$entry" "$@" >> "$out/stage-status.log" 2>&1
  printf '%s passed\n' "$unit" >> "$out/stage-status.log"
}

if [[ "${1:-all}" != all ]]; then
  stage "$@"
  exit
fi

if [[ ! -s "$out/work/full/index.json" && ! -s "$out/fit-reverse-warm.json" ]]; then
  stage build runtime build
fi
for fold in pooled forward reverse-warm; do
  if [[ ! -s "$out/fit-$fold.json" ]]; then
    stage "fit-$fold" fit "$fold"
  fi
  if [[ "$fold" == reverse-warm && -d "$out/work/full" ]]; then
    rm -- "$out/work/full/"{features.npy,index.npz,index.json} "$out/work/labels.json"
    rmdir -- "$out/work/full"
  fi
  if [[ ! -s "$out/replay-$fold.json" ]]; then
    stage "replay-$fold" replay "$fold"
  fi
  if [[ -d "$out/work/scores-$fold" ]]; then
    rm -- "$out/work/scores-$fold/"{PF1,S-a,S-b+,S-c+}.npy
    rmdir -- "$out/work/scores-$fold"
  fi
done
if [[ -d "$out/work" ]]; then
  rmdir -- "$out/work"
fi
for suite in round custody watch-script watch martin replication; do
  stage "test-$suite" runtime "$suite"
done
