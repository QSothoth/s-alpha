#!/usr/bin/env bash
set -euo pipefail
out=/root/replication-jobs/sl4
python=/opt/opend-us-options/.venv/bin/python
module=studies.martin_luk.flow.rounds.SL4
root=$(dirname "$0")
mkdir -p -m 700 "$out"
if [[ ! -e "$out/PREREG_CN.md" ]]; then
  cp -- "$root/PREREG_CN.md" "$out/PREREG_CN.md"
  sha256sum "$out/PREREG_CN.md" > "$out/prereg.sha256"
fi
stage=$1
shift
systemd-run --wait --collect --unit="sl4-$stage" --working-directory="$PWD" \
  -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
  -p "StandardOutput=append:$out/$stage.log" -p StandardError=inherit \
  -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 \
  -E MKL_NUM_THREADS=1 -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
  "$python" -B -m "$module.$@" >> "$out/stage-status.log" 2>&1
