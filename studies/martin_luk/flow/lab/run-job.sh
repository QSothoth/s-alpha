#!/usr/bin/env bash
set -euo pipefail

mode=lab
effort=
out=
notify=
runtime=
while (( $# )); do
    case "$1" in
        --mode) mode=$2; shift 2 ;;
        --out) out=$2; shift 2 ;;
        --effort) effort=$2; shift 2 ;;
        --timeout) runtime=$2; shift 2 ;;
        --notify-paseo) notify=$2; shift 2 ;;
        --no-notify) notify=; shift ;;
        --) shift; break ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done
if [[ -z "$out" || $# == 0 ]]; then
    echo "Usage: run-job.sh --out DIR [--mode lab|codex] [--effort medium|high|xhigh] -- COMMAND ..." >&2
    exit 2
fi

limits=(-p AllowedCPUs=1 -p CPUQuota=80%)
environment=(--setenv=RFLOW_SELECTION_ONLY=1 --setenv=PYTHONDONTWRITEBYTECODE=1
             --setenv=OPENBLAS_NUM_THREADS=1 --setenv=OMP_NUM_THREADS=1 --setenv=MKL_NUM_THREADS=1)
case "$mode" in
    lab)
        [[ -z "$effort" ]] || exit 2
        limits+=(-p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1)
        ;;
    codex)
        limits+=(-p MemoryMax=1000M -p TasksMax=64)
        case "$effort" in
            '') ;;
            medium|high|xhigh)
                [[ ${1##*/} == codex && ${2:-} == exec ]] || exit 2
                shift 2
                set -- codex exec -c "model_reasoning_effort=\"$effort\"" "$@"
                ;;
            *) exit 2 ;;
        esac
        ;;
    *) exit 2 ;;
esac
if [[ -n "$runtime" ]]; then
    limits+=(-p "RuntimeMaxSec=$runtime")
fi

mkdir -p -- "$out"
out=$(realpath -- "$out")
helper="$(dirname "$(realpath -- "$0")")/job_result.py"
if [[ ! -f "$helper" ]]; then
    helper=/opt/opend-us-options/.claude/worktrees/gap-review/studies/martin_luk/flow/lab/job_result.py
fi
unit="replication-${mode}-$$-${RANDOM}.service"
started=$(/usr/bin/python3 -c 'from time import monotonic; print(monotonic())')
target="$out/job-result.json"
rm -f -- "$target"

stop_post=$(/usr/bin/python3 - "$helper" "$out" "$unit" "$started" <<'PY'
import json
import sys
print(':/usr/bin/python3 ' + ' '.join(json.dumps(s.replace('%', '%%'), ensure_ascii=False)
                                     for s in sys.argv[1:]))
PY
)

finish() {
    local rc=$?
    trap - EXIT
    /usr/bin/python3 "$helper" "$out" "$unit" "$started" "$rc"
    if [[ -n "$notify" ]]; then
        local summary
        summary=$(/usr/bin/python3 - "$target" <<'PY'
import json
import sys
p = sys.argv[1]
with open(p) as stream:
    r = json.load(stream)
print(f"Unit {r['unit']} completed with {r['result']} after {r['elapsed_s']:.2f}s. "
      f"Cgroup peak {r['cgroup_peak_mib']} MiB. Result {p}")
PY
)
        timeout 4s /opt/paseo-app/node_modules/.bin/paseo --home /var/lib/paseo/.paseo \
            send --no-wait "$notify" --prompt "$summary" || :
    fi
    exit "$rc"
}

stop() {
    # Stop only this wrapper's unit and let ExecStopPost record the result.
    if ! systemctl stop "$unit" 2>/dev/null; then
        kill "$runner" 2>/dev/null || :
        systemctl stop "$unit" 2>/dev/null || :
    fi
    wait "$runner" || :
    exit "$1"
}

trap finish EXIT
trap 'stop 143' TERM
trap 'stop 130' INT
printf '%s\n' "$unit" >&2
command=$1
shift
args=()
for arg; do
    # systemd 252 expands dollar expressions in ExecStart arguments.
    args+=("${arg//\$/\$\$}")
done
systemd-run --quiet --wait --collect --unit="$unit" --working-directory="$PWD" \
    "${limits[@]}" "${environment[@]}" -p "ExecStopPost=$stop_post" -- "$command" "${args[@]}" &
runner=$!
wait "$runner"
