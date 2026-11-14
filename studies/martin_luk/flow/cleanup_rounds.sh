#!/bin/bash
# Remove recomputable intermediates of closed rounds (keeps R023, which the running audit reads).
cd "$(dirname "$0")"
git clean -fd -- rounds ":!rounds/R023" && git clean -fd -- tmp && du -sh rounds
