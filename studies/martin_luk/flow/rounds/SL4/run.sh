#!/usr/bin/env bash
set -euo pipefail
out=/root/replication-jobs/sl4
shared=/root/replication-jobs/shared-features-2023-2025
python=/opt/opend-us-options/.venv/bin/python
module=studies.martin_luk.flow.rounds.SL4
root=$(dirname "$0")
mkdir -p -m 700 "$out"
if [[ ! -e "$out/PREREG_CN.md" ]]; then
  cp -- "$root/PREREG_CN.md" "$out/PREREG_CN.md"
  sha256sum "$out/PREREG_CN.md" > "$out/prereg.sha256"
fi

stage() {
  local name=$1 entry=$2
  shift 2
  systemd-run --wait --collect --unit="sl4-$name" --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -p "StandardOutput=append:$out/$name.log" -p StandardError=inherit \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 \
    -E MKL_NUM_THREADS=1 -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
    "$python" -B -m "$module.$entry" "$@" >> "$out/stage-status.log" 2>&1
  printf '%s passed\n' "$name" >> "$out/stage-status.log"
}

if [[ ${1:-all} != all ]]; then
  stage "$@"
  exit
fi

if [[ ! -s "$shared/MANIFEST.json" ]]; then
  # Join an already running cache build from this round.
  while systemctl is-active --quiet sl4-build.service; do sleep 15; done
  if [[ ! -s "$shared/MANIFEST.json" ]]; then
    commit=$(git log -1 --format=%H -- "$root/cache.py")
    git diff --quiet "$commit" -- "$root/cache.py"
    stage build cache "$commit"
    test -s "$shared/MANIFEST.json"
  fi
fi
for fold in pooled forward reverse-warm; do
  if [[ ! -s "$out/fit-$fold.json" ]]; then
    stage "fit-$fold" fit "$fold"
  fi
  if [[ ! -s "$out/replay-$fold.json" ]]; then
    stage "replay-$fold" replay "$fold"
  fi
  if [[ -d "$out/work/scores-$fold" ]]; then
    rm -- "$out/work/scores-$fold/"*.npy
    rmdir -- "$out/work/scores-$fold"
  fi
done
if [[ -d "$out/work" ]]; then
  rm -f -- "$out/work/labels.json"
  rmdir -- "$out/work"
fi
for suite in round custody watch-script watch martin replication; do
  if ! rg -Fxq "test-$suite passed" "$out/stage-status.log"; then
    stage "test-$suite" verify "$suite"
  fi
done
