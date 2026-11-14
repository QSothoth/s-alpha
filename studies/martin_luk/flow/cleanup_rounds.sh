#!/bin/bash
# Remove untracked, recomputable intermediates of closed rounds R001-R022 and their diagnose dirs.
# Keeps R020_DIAGNOSE_V4 (oracle diagnosis inputs). Leaves R023 onward (R023, R023_OCCUPANCY, R024, R024_ENGINE, R025, ...) and frozen inputs untouched.
set -e
cd "$(dirname "$0")/rounds"
dirs=$(ls -d R0[01][0-9]* R02[012]* PREFLIGHT* 2>/dev/null | grep -vx R020_DIAGNOSE_V4)
[ -n "$dirs" ] || { echo "nothing to clean"; exit 0; }
git clean -nd -- $dirs | wc -l | xargs echo "untracked entries to remove:"
git clean -fdq -- $dirs
cd .. && git clean -fdq -- tmp 2>/dev/null || true
du -sh rounds
