#!/bin/sh
# Run the test modules in a shuffled order (or `discover` for unittest's own order), under a temp HERMES_HOME and TMPDIR.
#   scripts/run_shuffled.sh <seed|discover>
# `cases <seed>` shuffles the single test cases across all modules instead (scripts/run_shuffled_cases.py):
#   scripts/run_shuffled.sh cases <seed>
# Runs through scripts/run_stock.sh, so on macOS the sandbox denies every write under ~/.hermes, and the temp dirs are made and removed there.
# Uses the stock Hermes checkout ~/.hermes/hermes-agent and its python. Override: HERMES_AGENT_DIR, HERMES_PY; SHUFFLE_BASE (or RUN_BASE) for the temp dirs.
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
[ -z "${SHUFFLE_BASE:-}" ] || export RUN_BASE="$SHUFFLE_BASE"
cd "$here"
exec sh "$here/scripts/run_stock.sh" "${HERMES_AGENT_DIR:-$HOME/.hermes/hermes-agent}" "$here/scripts/$runner" "$seed"
