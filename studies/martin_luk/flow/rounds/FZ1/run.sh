#!/usr/bin/env bash
set -euo pipefail
out=/root/replication-jobs/fz1
python=/opt/opend-us-options/.venv/bin/python
module=studies.martin_luk.flow.rounds.FZ1
mkdir -p -m 700 "$out/work"

stage() {
  local name=$1 entry=$2
  shift 2
  systemd-run --wait --collect --unit="fz1-$name" --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -p "StandardOutput=append:$out/$name.log" -p StandardError=inherit \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 \
    -E MALLOC_MMAP_THRESHOLD_=262144 -E MALLOC_TRIM_THRESHOLD_=131072 \
    -E "FZ1_SOURCE_REVISION=$(git rev-parse HEAD)" \
    "$python" -B -m "$module.$entry" "$@" 2>&1 | tee -a "$out/stage-status.log"
}

case ${1:-all} in
  all)
    if [[ ! -e "$out/FREEZE.json" ]]; then
      git ls-files -- '*.py' > "$out/tracked-python.txt"
      stage seal run seal
    fi
    stage score run score
    stage replay run replay
    stage report report
    rm -- "$out/work/"{PF1,S-a,M-c}.npy
    rmdir -- "$out/work"
    ;;
  seal)
    git ls-files -- '*.py' > "$out/tracked-python.txt"
    stage seal run seal
    ;;
  score|replay)
    stage "$1" run "$1"
    ;;
  report)
    stage report report
    ;;
  round|custody|watch-script|watch|martin|replication)
    stage "test-$1" verify "$1"
    ;;
  *)
    exit 2
    ;;
esac
