#!/bin/sh
# Run the test modules in a shuffled order (or `discover` for unittest's own order), under a temp HERMES_HOME and TMPDIR.
#   scripts/run_shuffled.sh <seed|discover>
# Uses the stock Hermes python and checkout (read only) on PYTHONPATH. Override: HERMES_PY, HERMES_AGENT_DIR.
# The temp dirs go under $SHUFFLE_BASE (default ~/Dev/_scratch/plugin-shuffled), never under ~/.hermes: stock maps a home
# there to the live root (tests/_live_home_guard.py ends the run if it would be). They are removed on exit.
set -eu
seed="${1:?usage: scripts/run_shuffled.sh <seed|discover>}"
here="$(cd "$(dirname "$0")/.." && pwd)"
agent="${HERMES_AGENT_DIR:-$HOME/.hermes/hermes-agent}"
py="${HERMES_PY:-$agent/venv/bin/python}"
base="${SHUFFLE_BASE:-$HOME/Dev/_scratch/plugin-shuffled}"
mkdir -p "$base"
work="$(mktemp -d "$base/run-XXXXXX")"
trap 'rm -rf "$work"' EXIT INT TERM
mkdir "$work/home" "$work/tmp"
cd "$here"
HERMES_HOME="$work/home" TMPDIR="$work/tmp" PYTHONPATH="$agent" PYTHONDONTWRITEBYTECODE=1 \
  "$py" "$here/scripts/run_shuffled.py" "$seed"
