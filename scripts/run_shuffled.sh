#!/bin/sh
# Run the test modules in a shuffled order (or `discover` for unittest's own order), under a temp HERMES_HOME and TMPDIR.
#   scripts/run_shuffled.sh <seed|discover>
# `cases <seed>` shuffles the single test cases across all modules instead (scripts/run_shuffled_cases.py):
#   scripts/run_shuffled.sh cases <seed>
# Uses the stock Hermes python and checkout (read only) on PYTHONPATH. Override: HERMES_PY, HERMES_AGENT_DIR.
# The temp dirs go under $SHUFFLE_BASE (default ${XDG_CACHE_HOME:-~/.cache}/hermes-plugin-positronick-shuffled), never under ~/.hermes: stock maps a home
# there to the live root (tests/_live_home_guard.py ends the run if it would be). They are removed on exit.
set -eu
usage="usage: scripts/run_shuffled.sh <seed|discover> | cases <seed>"
runner=run_shuffled.py
if [ "${1:-}" = cases ]; then
  runner=run_shuffled_cases.py
  shift
  seed="${1:?$usage}"
  case "$seed" in *[!0-9-]*|""|-) echo "cases mode needs an integer seed" >&2; exit 2 ;; esac
else
  seed="${1:?$usage}"
fi
here="$(cd "$(dirname "$0")/.." && pwd)"
agent="${HERMES_AGENT_DIR:-$HOME/.hermes/hermes-agent}"
py="${HERMES_PY:-$agent/venv/bin/python}"
base="${SHUFFLE_BASE:-${XDG_CACHE_HOME:-$HOME/.cache}/hermes-plugin-positronick-shuffled}"
mkdir -p "$base"
work="$(mktemp -d "$base/run-XXXXXX")"
trap 'rm -rf "$work"' EXIT INT TERM
mkdir "$work/home" "$work/tmp"
cd "$here"
HERMES_HOME="$work/home" TMPDIR="$work/tmp" PYTHONPATH="$agent" PYTHONDONTWRITEBYTECODE=1 \
  "$py" "$here/scripts/$runner" "$seed"
