#!/usr/bin/env bash
set -euo pipefail
out=/root/replication-jobs/sl1
python=/opt/opend-us-options/.venv/bin/python
module=studies.martin_luk.flow.rounds.SL1

stage() {
  local unit=$1 entry=$2
  shift 2
  systemd-run --wait --collect --unit="sl1-$unit" --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -p "StandardOutput=append:$out/$unit.log" -p StandardError=inherit \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 \
    -E MKL_NUM_THREADS=1 -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
    "$python" -B -m "$module.$entry" "$@" >> "$out/stage-status.log" 2>&1
  printf '%s passed\n' "$unit" >> "$out/stage-status.log"
}

case "${1:-all}" in
  all)
    while systemctl is-active --quiet sl1-build-full.service; do
      sleep 15
    done
    if [[ ! -s "$out/work/full/index.json" ]]; then
      stage build-full build full
    fi
    stage fit-pooled fit pooled
    stage replay-pooled replay pooled
    rm -- "$out/work/scores-pooled/"{PF1,S-a,S-b,S-c}.npy
    rmdir -- "$out/work/scores-pooled"
    stage fit-forward fit forward
    stage fit-reverse-warm fit reverse-warm
    stage build-cold build cold
    stage fit-reverse fit reverse
    rm -- "$out/work/"{full,cold}/{features.npy,index.npz,index.json}
    rm -- "$out/work/labels.json"
    rmdir -- "$out/work/"{full,cold}
    stage replay-cross replay cross
    for fold in forward reverse reverse-warm; do
      rm -- "$out/work/scores-$fold/"{PF1,S-a,S-b,S-c}.npy
      rmdir -- "$out/work/scores-$fold"
    done
    rmdir -- "$out/work"
    for suite in round custody watch-script watch martin replication; do
      stage "test-$suite" verify "$suite"
    done
    stage report report
    ;;
  stage)
    shift
    stage "$@"
    ;;
  *)
    exit 2
    ;;
esac
