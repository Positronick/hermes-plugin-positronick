#!/bin/sh
# Run the Hermes python on a stock Hermes tree so that nothing in the run can write into the live ~/.hermes.
#   scripts/run_stock.sh <stock tree> <python args...>
#   scripts/run_stock.sh ~/.hermes/hermes-agent -m unittest discover -s tests                     the suite (from the plugin root)
#   scripts/run_stock.sh ~/.hermes/hermes-agent -m unittest discover -s tests -p test_cards.py    one file
#   scripts/run_stock.sh ~/.hermes/hermes-agent /path/to/probe.py <its args>                      a probe
# On macOS the run and all its children are in a sandbox that denies every write under ~/.hermes, found by $HOME and by the account's entry
# (like live_roots() in tests/_live_home_guard.py). A temp HERMES_HOME alone is not enough: stock's launcher also writes tools and installs there.
# The sandbox also keeps out the logins of other tools: stock borrows and renews them, and a renewal signs the tool itself out. Nothing in the run can
# read or change Claude Code's .credentials.json, Codex's auth.json or Qwen's oauth_creds.json (same two homes; also $CLAUDE_CONFIG_DIR and $CODEX_HOME
# as they are when this script starts), start /usr/bin/security, or reach the macOS Keychain's services without it. As a second layer, the run's own
# home has a config.yaml that turns the borrowing off for Claude Code and Codex.
# Where sandbox-exec does not exist (Linux), it says so in one line and runs without that protection.
# HERMES_HOME and TMPDIR are fresh directories under $RUN_BASE (default ${XDG_CACHE_HOME:-~/.cache}/hermes-plugin-positronick-tests), removed on exit.
# The python is $HERMES_PY, else <stock tree>/venv/bin/python, else ~/.hermes/hermes-agent/venv/bin/python. The exit code is the run's own.
# TERM or INT to this script stops python too (KILL after about 2 s) and exits 143 or 130. KILL on this script cannot be caught: python then runs on, still in
# the sandbox, and the temp directory stays.
set -eu
if [ $# -lt 2 ]; then
  echo "usage: scripts/run_stock.sh <stock tree> <python args...>" >&2
  exit 2
fi
if [ ! -f "$1/hermes_constants.py" ]; then
  echo "run_stock.sh: not a Hermes tree (no hermes_constants.py): $1" >&2
  exit 2
fi
tree="$(cd "$1" && pwd)"
shift
py="${HERMES_PY:-$tree/venv/bin/python}"
[ -n "${HERMES_PY:-}" ] || [ -x "$py" ] || py="$HOME/.hermes/hermes-agent/venv/bin/python"
if ! command -v "$py" >/dev/null; then
  echo "run_stock.sh: no Hermes python at $py; set HERMES_PY" >&2
  exit 2
fi
base="${RUN_BASE:-${XDG_CACHE_HOME:-$HOME/.cache}/hermes-plugin-positronick-tests}"

# Prints the live home by $HOME, then by the account's entry (symlinks resolved), then both again with .hermes itself not resolved: when it is a
# symlink, the link must not be replaced either. Exits 3 when the temp base is inside one of them.
rc=0
roots="$("$py" -I -S -B -c '
import os, pwd, sys
links = [os.path.join(os.path.realpath(h), ".hermes") for h in (os.path.expanduser("~"), pwd.getpwuid(os.getuid()).pw_dir)]
roots = [os.path.realpath(link) for link in links]
print("\n".join(roots + links))
base = os.path.realpath(sys.argv[1])
sys.exit(3 if any(os.path.commonpath([base, r]) == r for r in roots) else 0)
' "$base")" || rc=$?
if [ "$rc" -eq 3 ]; then
  echo "run_stock.sh: the temp directory must be outside ~/.hermes ($base); set RUN_BASE" >&2
  exit 2
elif [ "$rc" -ne 0 ]; then
  echo "run_stock.sh: $py did not start (exit $rc)" >&2
  exit 2
fi
live_by_home="$(printf '%s\n' "$roots" | sed -n 1p)"
live_by_account="$(printf '%s\n' "$roots" | sed -n 2p)"
link_by_home="$(printf '%s\n' "$roots" | sed -n 3p)"
link_by_account="$(printf '%s\n' "$roots" | sed -n 4p)"

# Prints "F <path>" for each login file and "D <path>" for each directory on the way to it that must not be renamed or replaced: with all symlinks
# resolved, and again with the last name not resolved, because a link must not be replaced either. The files need not exist.
logins="$("$py" -I -S -B -c '
import os, pwd
def named(variable):
    value = os.environ.get(variable, "").strip()  # like stock: blank is unset, ~ is expanded
    return [os.path.expanduser(value)] if value else []
homes = [os.path.expanduser("~"), pwd.getpwuid(os.getuid()).pw_dir]
files = [os.path.join(d, ".credentials.json") for d in [os.path.join(h, ".claude") for h in homes] + named("CLAUDE_CONFIG_DIR")]
files += [os.path.join(d, "auth.json") for d in [os.path.join(h, ".codex") for h in homes] + named("CODEX_HOME")]
files += [os.path.join(h, ".qwen", "oauth_creds.json") for h in homes]
def both(path):
    path = os.path.abspath(path)
    return [os.path.realpath(path), os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))]
out = []
for file in files:
    out += ["F " + p for p in both(file)]
    out += ["D " + p for p in [os.path.dirname(os.path.realpath(file))] + both(os.path.dirname(file))]
if any("\n" in line for line in out):
    raise SystemExit("run_stock.sh: a line break in the path of one of the login files")
print("\n".join(dict.fromkeys(out)))
')" || { echo "run_stock.sh: could not find where the login files are; nothing was run" >&2; exit 2; }

mkdir -p "$base"
work=
trap '[ -z "$work" ] || rm -rf "$work"' EXIT
# Stops python, waits for it, and exits with $1; the EXIT trap then removes the temp directory. More signals do not break this off.
stop() {
  trap '' INT TERM
  set +u  # before python starts, $! is unset: with set -u, macOS's bash 3.2 breaks off here, even at ${!:-}, and the script exits 0
  if [ -n "$!" ]; then
    kill -TERM "$!" 2>/dev/null || :
    tries=4  # of 0.5 s: many short sleeps overrun (0.1 s takes 0.2 s on a Mac), and a job runner may send KILL after 3 s
    while [ "$tries" -gt 0 ] && kill -0 "$!" 2>/dev/null; do
      sleep 0.5
      tries=$((tries - 1))
    done
    kill -KILL "$!" 2>/dev/null || :
    wait "$!" 2>/dev/null || :
  fi
  exit "$1"
}
trap 'stop 130' INT
trap 'stop 143' TERM
# Made after the traps, so that a signal cannot leave it behind.
work="$(mktemp -d "$base/run-XXXXXX")"
mkdir "$work/home" "$work/tmp"
printf 'auth:\n  adopt_external_logins: false\n' > "$work/home/config.yaml"

unset HERMES_KANBAN_DB HERMES_KANBAN_BOARD HERMES_KANBAN_TASK
export HERMES_HOME="$work/home" TMPDIR="$work/tmp" PYTHONPATH="$tree" HERMES_AGENT_DIR="$tree"
export HERMES_DISABLE_LAZY_INSTALLS=1 PYTHONDONTWRITEBYTECODE=1

# Python runs in the background, because a shell runs its traps only after a foreground command has ended. It stays in this script's process group:
# A job runner stops a job by its group. The shell starts it with INT ignored, so stop() sends TERM for both signals. Its stdin goes through descriptor 3, because some shells (dash) give a background command /dev/null as stdin.
if { true 3<&0; } 2>/dev/null; then exec 3<&0; else exec 3</dev/null; fi
if [ -x /usr/bin/sandbox-exec ]; then
  # The paths go in as parameters (-D), so that no character in them can change the rules. file-read-data and not file-read*: stock asks whether a
  # login file exists before it reads it, and a refused stat raises there instead of reading as "no login".
  set -- "$py" "$@"
  n=0 files= dirs=
  while IFS= read -r line; do
    n=$((n + 1))
    set -- -D "LOGIN_$n=${line#? }" "$@"
    case "$line" in F*) files="$files (literal (param \"LOGIN_$n\"))" ;; *) dirs="$dirs (literal (param \"LOGIN_$n\"))" ;; esac
  done <<EOF
$logins
EOF
  rules='(version 1) (allow default) (deny file-write* (subpath (param "LIVE_BY_HOME")) (subpath (param "LIVE_BY_ACCOUNT")) (literal (param "LINK_BY_HOME")) (literal (param "LINK_BY_ACCOUNT")))'
  rules="$rules (deny file-read-data $files) (deny file-write* $files $dirs)"
  rules="$rules (deny process-exec* (literal \"/usr/bin/security\")) (deny mach-lookup (global-name \"com.apple.SecurityServer\") (global-name \"com.apple.securityd.xpc\"))"
  /usr/bin/sandbox-exec -p "$rules" -D LIVE_BY_HOME="$live_by_home" -D LIVE_BY_ACCOUNT="$live_by_account" -D LINK_BY_HOME="$link_by_home" -D LINK_BY_ACCOUNT="$link_by_account" \
    "$@" <&3 3<&- &
else
  echo "run_stock.sh: no sandbox-exec on this machine: nothing keeps this run from writing into ~/.hermes, or from reading and renewing the logins in ~/.claude/.credentials.json, ~/.codex/auth.json and ~/.qwen/oauth_creds.json" >&2
  "$py" "$@" <&3 3<&- &
fi
wait "$!" || rc=$?
trap '' INT TERM
exit "$rc"
