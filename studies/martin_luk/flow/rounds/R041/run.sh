#!/bin/sh
set -eu
export RFLOW_SELECTION_ONLY=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
export PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
module=${1:?Expected r041_run, r041_search, r041_verify, or r041_report}
shift
case "$module" in
    r041_run|r041_search|r041_verify|r041_report) ;;
    *) exit 2 ;;
esac
exec /opt/opend-us-options/.venv/bin/python -B -m "studies.martin_luk.flow.$module" "$@"
