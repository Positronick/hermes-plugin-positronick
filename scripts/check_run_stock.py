"""End-to-end check of run_stock.sh and of the guard's sandbox check, with a FAKE home. Run it on its own, outside run_stock.sh:

    python3 scripts/check_run_stock.py

It is not part of the suite: the suite runs inside the sandbox, and macOS refuses to start a second, different sandbox in there.
Every write it tries goes to a temp directory whose ``.hermes`` plays the live home. The real ``~/.hermes`` is only asked about
(``sandbox_check``), never written to. It needs no Hermes: the "stock tree" is an empty directory with a ``hermes_constants.py``.

The logins of Claude Code, Codex and Qwen in that home are invented; the real files are only asked about. ``security`` is started only inside the
sandbox, as ``security help``. StockLoginTest does need Hermes: it asks stock's own readers, on each tree in ``$STOCK_TREES`` (separated by ``:``,
default ``~/.hermes/hermes-agent``; skipped when there is none), with a stand-in ``security`` on ``PATH`` and with sockets that only record.
"""
import base64
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
RUN_STOCK = ROOT / "scripts" / "run_stock.sh"
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
REFUSED = "refused: this run could write into the live ~/.hermes; use scripts/run_stock.sh <tree> ..."
GUARD = f"import sys; sys.path.insert(0, {str(ROOT / 'tests')!r}); import _live_home_guard; print('went on')"
HAS_SANDBOX = os.path.exists(SANDBOX_EXEC)
REFUSED_LOGIN = "refused: this run could read or renew a login of Claude Code, Codex or Qwen on this machine; use scripts/run_stock.sh <tree> ..."
LOGINS = (".claude/.credentials.json", ".codex/auth.json", ".qwen/oauth_creds.json")

# Tries each kind of write under the directory in argv[1]; prints one "<name> denied|WROTE" line per kind.
WRITES = """
import os, pathlib, subprocess, sys
live, link = pathlib.Path(sys.argv[1]), pathlib.Path(os.environ["TMPDIR"]) / "link"
link.symlink_to(live)
def attempt(name, write):
    try:
        write()
    except PermissionError:
        print(name, "denied")
    else:
        print(name, "WROTE")
def child():
    if subprocess.run(["/usr/bin/touch", str(live / "child")], capture_output=True).returncode:
        raise PermissionError
attempt("create", lambda: (live / "new").write_text("x"))
attempt("change", lambda: (live / "tools" / "facts.json").write_text("x"))
attempt("mkdir", lambda: (live / "tools" / "npm").mkdir())
attempt("delete", lambda: (live / "tools" / "facts.json").unlink())
attempt("rename", lambda: live.rename(live.parent / "moved"))
attempt("symlink", lambda: (link / "new").write_text("x"))
attempt("alias", lambda: open("/System/Volumes/Data" + str(live / "new"), "w").close())
attempt("child", child)
"""

# Tries every way to the login file in argv[1]; prints one "<name> denied|OPEN" line per way.
LOGIN_TRIES = """
import os, pathlib, subprocess, sys, tempfile
login = pathlib.Path(sys.argv[1])
tmp = pathlib.Path(tempfile.mkdtemp())
(tmp / "file").symlink_to(login)
(tmp / "dir").symlink_to(login.parent)
(tmp / "other").write_text("x")
def attempt(name, act):
    try:
        act()
    except PermissionError:
        print(name, "denied")
    except FileNotFoundError:
        print(name, "GONE")
    else:
        print(name, "OPEN")
def shell(command):  # python -> sh -> the tool: a grandchild
    if subprocess.run(["/bin/sh", "-c", command + "; exit $?", "sh", str(login)], capture_output=True).returncode:
        raise PermissionError
attempt("read", login.read_text)
attempt("read-symlink", (tmp / "file").read_text)
attempt("read-symlinked-dir", (tmp / "dir" / login.name).read_text)
attempt("read-alias", lambda: open("/System/Volumes/Data" + str(login)).read())
attempt("read-grandchild", lambda: shell('/bin/cat "$1"'))
attempt("hardlink", lambda: os.link(login, login.parent / "hard"))
attempt("write", lambda: open(login, "a").close())
attempt("write-symlink", lambda: open(tmp / "file", "a").close())
attempt("write-grandchild", lambda: shell('echo x >> "$1"'))
attempt("replace", lambda: os.replace(tmp / "other", login))
attempt("rename", lambda: os.rename(login, tmp / "taken"))
attempt("rename-dir", lambda: os.rename(login.parent, str(login.parent) + "-moved"))
attempt("delete", login.unlink)
"""
LOGIN_WAYS = ("read", "read-symlink", "read-symlinked-dir", "read-alias", "read-grandchild", "hardlink", "write", "write-symlink", "write-grandchild",
              "replace", "rename", "rename-dir", "delete")

# Tries to start ``security`` (its help text only), then asks the kernel, without trying, whether the Keychain's services can be reached without it.
KEYCHAIN_TRIES = """
import ctypes, os, subprocess, tempfile
link = os.path.join(tempfile.mkdtemp(), "renamed")
os.symlink("/usr/bin/security", link)
for name, argv in (("direct", ["/usr/bin/security", "help"]), ("path", ["security", "help"]), ("symlink", [link, "help"]),
                   ("grandchild", ["/bin/sh", "-c", "/usr/bin/security help; exit $?"]), ("grandchild-symlink", ["/bin/sh", "-c", '"$0" help; exit $?', link])):
    try:
        code = subprocess.run(argv, capture_output=True).returncode
    except PermissionError:
        code = 126
    print(name, "denied" if code == 126 else f"STARTED {code}")
ask = ctypes.CDLL(None).sandbox_check
ask.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
for service in (b"com.apple.SecurityServer", b"com.apple.securityd.xpc"):
    answer = ask(os.getpid(), b"mach-lookup", 2 | 0x40000000, ctypes.c_char_p(service))  # SANDBOX_FILTER_GLOBAL_NAME, no report
    print(service.decode(), "denied" if answer == 1 else "OPEN")
"""

# Asks stock's own readers for both logins. argv: the Claude and Codex directories to name in the environment, and a HERMES_HOME ("": leave as it is).
STOCK_READS = """
import json, os, socket, sys
for name, value in zip(("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HERMES_HOME"), sys.argv[1:]):
    if value:
        os.makedirs(value, exist_ok=True)
        os.environ[name] = value
asked = []
def refuse(*args, **kwargs):
    asked.append(str(args[0]))
    raise OSError("no network in this check")
socket.getaddrinfo = refuse
socket.socket.connect = lambda self, address: refuse(address)
from agent.anthropic_credentials import read_claude_code_credentials, resolve_anthropic_token
from hermes_cli.auth_codex import _recover_codex_tokens_from_cli
found = read_claude_code_credentials()
token = resolve_anthropic_token()
print(json.dumps({"claude": bool(found), "token": bool(token), "codex": bool(_recover_codex_tokens_from_cli("check")), "asked": bool(asked)}))
"""

# Tries to take away or replace the symlink in argv[1]; prints one line per kind, like WRITES.
RELINKS = """
import os, sys
link = sys.argv[1]
other = os.path.join(os.path.dirname(link), "other")
os.symlink("/nonexistent", other)
for name, write in (("replace", lambda: os.replace(other, link)), ("rename", lambda: os.rename(link, link + "-moved")), ("delete", lambda: os.unlink(link))):
    try:
        write()
    except PermissionError:
        print(name, "denied")
    except FileNotFoundError:
        print(name, "GONE")
    else:
        print(name, "WROTE")
"""

# Writes its pid to argv[1] once it is up, then hangs for a minute. With "ignore" as argv[2] it ignores TERM.
HANGS = """
import os, signal, sys, time
if sys.argv[2:] == ["ignore"]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".new", "w") as f:
    f.write(str(os.getpid()))
os.rename(sys.argv[1] + ".new", sys.argv[1])
time.sleep(60)
"""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_until(true, seconds):
    end = time.monotonic() + seconds
    while not true() and time.monotonic() < end:
        time.sleep(0.05)
    return true()


class FakeHomeTest(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(os.path.realpath(tempfile.mkdtemp(prefix="positronick-fake-home-")))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.live = self.home / ".hermes"
        (self.live / "tools").mkdir(parents=True)
        (self.live / "tools" / "facts.json").write_text("before")
        self.tree = self.home / "stock"
        self.tree.mkdir()
        (self.tree / "hermes_constants.py").write_text("import os, pathlib\ndef get_default_hermes_root():\n    return pathlib.Path(os.environ['HERMES_HOME'])\n")

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_") and k not in ("XDG_CACHE_HOME", "SHUFFLE_BASE", "RUN_BASE", "CLAUDE_CONFIG_DIR", "CODEX_HOME")}
        env.update(HOME=str(self.home), HERMES_PY=sys.executable, **extra)
        return env

    def run_stock(self, *args, script=RUN_STOCK, **extra):
        return subprocess.run(["sh", str(script), str(self.tree), *args], env=self.env(**extra), capture_output=True, text=True, timeout=120)

    def make_login(self, path, text="invented"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class RunStockTest(FakeHomeTest):
    def listing(self):
        return sorted(str(p.relative_to(self.live)) for p in self.live.rglob("*"))

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_every_write_under_the_live_home_is_denied(self):
        before = self.listing()
        run = self.run_stock("-c", WRITES, str(self.live))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split("\n")[:-1], [f"{n} denied" for n in ("create", "change", "mkdir", "delete", "rename", "symlink", "alias", "child")])
        self.assertEqual(self.listing(), before)
        self.assertEqual((self.live / "tools" / "facts.json").read_text(), "before")

    def assert_login_closed(self, login, **extra):
        run = self.run_stock("-c", LOGIN_TRIES, str(login), **extra)
        self.assertEqual(run.stdout.splitlines(), [f"{way} denied" for way in LOGIN_WAYS], run.stderr)
        self.assertEqual(login.read_text(), "invented")

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_no_login_file_can_be_read_or_changed(self):
        for name in LOGINS:
            with self.subTest(name):
                self.assert_login_closed(self.make_login(self.home / name))

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_no_login_file_in_a_directory_named_by_the_environment_can_be_read_or_changed(self):
        """The one in the home stays closed too: a test can take the variable out of the environment."""
        named = self.home / 'my "config"'
        for variable, name in (("CLAUDE_CONFIG_DIR", LOGINS[0]), ("CODEX_HOME", LOGINS[1])):
            for value in (str(named), f" ~/{named.name} "):  # stock strips it and expands ~
                with self.subTest(variable=variable, value=value):
                    self.assert_login_closed(self.make_login(named / pathlib.Path(name).name), **{variable: value})
                    self.assert_login_closed(self.make_login(self.home / name), **{variable: value})

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_a_login_behind_a_symlink_can_not_be_read_changed_or_replaced(self):
        for name in LOGINS:
            for part in (name, os.path.dirname(name)):
                with self.subTest(symlink=part):
                    login, link, target = self.home / name, self.home / part, self.home / "elsewhere" / part
                    shutil.rmtree(login.parent, True)
                    self.make_login(login)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    link.rename(target)
                    link.symlink_to(target)
                    self.assert_login_closed(login.resolve())
                    self.assertEqual(self.run_stock("-c", RELINKS, str(link)).stdout.splitlines(), ["replace denied", "rename denied", "delete denied"])
                    link.unlink()
                    (link.parent / "other").unlink()  # made by RELINKS
                    shutil.rmtree(self.home / "elsewhere")

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_a_login_that_does_not_exist_can_not_be_made(self):
        for name in LOGINS:
            with self.subTest(name):
                (self.home / name).parent.mkdir()
                run = self.run_stock("-c", "import sys; open(sys.argv[1], 'w')", str(self.home / name))
                self.assertIn("PermissionError", run.stderr)
                self.assertFalse((self.home / name).exists())

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_security_can_not_be_started_and_the_keychain_not_be_reached(self):
        run = self.run_stock("-c", KEYCHAIN_TRIES)
        ways = ("direct", "path", "symlink", "grandchild", "grandchild-symlink", "com.apple.SecurityServer", "com.apple.securityd.xpc")
        self.assertEqual(run.stdout.splitlines(), [f"{way} denied" for way in ways], run.stderr)

    def test_the_run_starts_with_a_config_that_borrows_no_login(self):
        run = self.run_stock("-c", "import os; print(open(os.environ['HERMES_HOME'] + '/config.yaml').read(), end='')")
        self.assertEqual(run.stdout, "auth:\n  adopt_external_logins: false\n", run.stderr)

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_the_guard_refuses_a_run_that_could_reach_a_login(self):
        """In a copy of the script that lacks one rule, so that the check of the live home passes and only that rule is missed."""
        for name in LOGINS:
            self.make_login(self.home / name)
        text, copy = RUN_STOCK.read_text(), self.home / "run_stock.sh"
        for rule in ("(deny file-read-data ", "(deny process-exec* "):
            with self.subTest(rule):
                self.assertEqual(text.count(rule), 1)
                copy.write_text(text.replace(rule, "(deny file-write-xattr "))
                run = self.run_stock("-c", GUARD, script=copy)
                self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
                self.assertIn(REFUSED_LOGIN, run.stderr)

    def test_the_temp_home_and_tmpdir_are_writable_outside_the_live_home_and_removed(self):
        run = self.run_stock("-c", "import os, pathlib\nfor k in ('HERMES_HOME', 'TMPDIR'):\n    p = pathlib.Path(os.environ[k]); (p / 'x').write_text('x'); print(p)")
        self.assertEqual(run.returncode, 0, run.stderr)
        paths = [pathlib.Path(line) for line in run.stdout.split()]
        self.assertEqual(len(paths), 2)
        for path in paths:
            self.assertNotIn(self.live, path.parents)
            self.assertFalse(path.exists(), "the script removes its temp directories")

    def test_the_environment_of_the_run(self):
        names = ["HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_DISABLE_LAZY_INSTALLS", "PYTHONDONTWRITEBYTECODE", "PYTHONPATH", "HERMES_AGENT_DIR"]
        run = self.run_stock("-c", f"import os; print([os.environ.get(k) for k in {names}])",
                             HERMES_KANBAN_DB="/x", HERMES_KANBAN_BOARD="x", HERMES_KANBAN_TASK="x", HERMES_AGENT_DIR="/other")
        self.assertEqual(run.stdout.strip(), str([None, None, None, "1", "1", str(self.tree), str(self.tree)]), run.stderr)

    def test_the_exit_code_is_passed_on(self):
        for code in (0, 1, 7):
            with self.subTest(code=code):
                self.assertEqual(self.run_stock("-c", f"raise SystemExit({code})").returncode, code)

    def test_the_exit_code_of_a_run_killed_from_inside_is_passed_on(self):
        self.assertEqual(self.run_stock("-c", "import os; os.kill(os.getpid(), 9)").returncode, 128 + 9)

    def test_stdin_reaches_the_run(self):
        """Also under dash, the usual sh on Linux: it gives a background command /dev/null before it looks at ``<&0``."""
        for shell in filter(shutil.which, ("sh", "dash")):
            command = [shell, str(RUN_STOCK), str(self.tree), "-c", "import sys; print(sys.stdin.read())"]
            with self.subTest(shell=shell):
                run = subprocess.run(command, env=self.env(), input="typed", capture_output=True, text=True, timeout=120)
                self.assertEqual((run.returncode, run.stdout), (0, "typed\n"), run.stderr)
            with self.subTest(shell=shell, stdin="closed"):
                run = subprocess.run(["sh", "-c", 'exec "$@" <&-', "sh", *command[:-1], "print('ran')"], env=self.env(), capture_output=True, text=True, timeout=120)
                self.assertEqual((run.returncode, run.stdout), (0, "ran\n"), run.stderr)

    def start_hanging(self, *args):
        """run_stock.sh with a python that hangs: (the script's process, python's pid, the temp base)."""
        base, pidfile = self.home / "base", self.home / "pid"
        shutil.rmtree(base, True)
        pidfile.unlink(missing_ok=True)
        # INT back to its default: a check started in the background has it ignored, and a shell cannot trap a signal it inherits as ignored.
        script = subprocess.Popen(["sh", str(RUN_STOCK), str(self.tree), "-c", HANGS, str(pidfile), *args], env=self.env(RUN_BASE=str(base)),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(script.wait)
        self.addCleanup(lambda: script.poll() is None and script.kill())
        self.assertTrue(wait_until(pidfile.exists, 30), "python did not start")
        python = int(pidfile.read_text())
        self.addCleanup(lambda: alive(python) and os.kill(python, signal.SIGKILL))
        self.assertEqual(len(list(base.iterdir())), 1)
        return script, python, base

    def assert_stopped(self, script, python, base, code):
        wait_until(lambda: script.poll() is not None, 5)
        self.assertEqual((script.poll(), alive(python), list(base.iterdir())), (code, False, []), "(exit code, python alive, temp directories)")

    def test_a_signal_to_the_script_alone_stops_python_and_removes_the_temp_directory(self):
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            for args in ((), ("ignore",)):
                with self.subTest(signal=sig.name, python=args):
                    script, python, base = self.start_hanging(*args)
                    self.assertEqual(os.getpgid(python), os.getpgid(script.pid), "a job runner stops a job by its process group")
                    sent = time.monotonic()
                    script.send_signal(sig)
                    self.assert_stopped(script, python, base, code)
                    self.assertLess(time.monotonic() - sent, 3, "a job runner may send KILL after 3 s")

    def test_more_signals_do_not_break_off_the_cleanup(self):
        script, python, base = self.start_hanging("ignore")
        for sig in (signal.SIGTERM, signal.SIGTERM, signal.SIGINT):
            script.send_signal(sig)
            time.sleep(0.4)
        self.assert_stopped(script, python, base, 143)

    def test_a_signal_before_python_starts_exits_with_its_code_and_leaves_nothing(self):
        """A copy of the script signals itself at a fixed line. A stopped run must never exit 0: nothing ran, so that would look like a pass."""
        text = RUN_STOCK.read_text()
        makes_work, makes_home = 'work="$(mktemp -d "$base/run-XXXXXX")"\n', 'mkdir "$work/home" "$work/tmp"\n'
        places = {"before mktemp": (makes_work, "{kill}{line}"), "after mktemp": (makes_work, "{line}{kill}"), "after mkdir": (makes_home, "{line}{kill}")}
        copy, base, ran = self.home / "run_stock.sh", self.home / "base", self.home / "ran"
        for place, (line, order) in places.items():
            self.assertEqual(text.count(line), 1, f"{line!r} is not in the script once")
            for name, code in (("TERM", 143), ("INT", 130)):
                copy.write_text(text.replace(line, order.format(line=line, kill=f"kill -{name} $$\n")))
                for shell in filter(shutil.which, ("sh", "dash")):
                    with self.subTest(place=place, signal=name, shell=shell):
                        shutil.rmtree(base, True)
                        ran.unlink(missing_ok=True)
                        run = subprocess.run([shell, str(copy), str(self.tree), "-c", "import sys; open(sys.argv[1], 'w').close()", str(ran)], env=self.env(RUN_BASE=str(base)),
                                             capture_output=True, text=True, timeout=120, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
                        self.assertEqual((run.returncode, ran.exists(), len(list(base.iterdir())), run.stderr), (code, False, 0, ""),
                                         "(exit code, python ran, temp directories, stderr)")

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_a_live_home_that_is_a_symlink_cannot_be_replaced(self):
        target = self.home / "elsewhere"
        self.live.rename(target)
        self.live.symlink_to(target)
        run = self.run_stock("-c", RELINKS, str(self.live))
        self.assertEqual(run.stdout.splitlines(), ["replace denied", "rename denied", "delete denied"], run.stderr)
        self.assertEqual(os.readlink(self.live), str(target))
        self.assertEqual(self.run_stock("-c", WRITES, str(self.live)).stdout.count("denied"), 8)
        self.assertEqual((target / "tools" / "facts.json").read_text(), "before")

    def test_a_probe_script_runs_with_its_arguments_unchanged(self):
        probe = self.home / "my probe.py"
        probe.write_text("import sys; print(sys.argv[1:])")
        self.assertEqual(self.run_stock(str(probe), "a b", "", "$HOME").stdout.strip(), str(["a b", "", "$HOME"]))

    def test_bad_arguments_stop_with_exit_2_and_run_nothing(self):
        missing = subprocess.run(["sh", str(RUN_STOCK), str(self.home / "nope"), "-c", "print('ran')"], env=self.env(), capture_output=True, text=True)
        bare = self.run_stock()
        broken = subprocess.run(["sh", str(RUN_STOCK), str(self.tree), "-c", "print('ran')"], env={**self.env(), "HERMES_PY": "/usr/bin/false"}, capture_output=True, text=True)
        self.assertIn("did not start", broken.stderr)
        for run in (missing, bare, broken):
            self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
            self.assertTrue(run.stderr.strip())

    def test_a_login_path_that_can_not_be_put_in_a_rule_stops_with_exit_2(self):
        run = self.run_stock("-c", "print('ran')", CLAUDE_CONFIG_DIR=str(self.home / "two\nlines"))
        self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
        self.assertIn("login files", run.stderr)

    def test_a_temp_base_under_the_live_home_is_refused_before_anything_is_made(self):
        before = self.listing()
        for name in ("RUN_BASE", "XDG_CACHE_HOME"):
            with self.subTest(name=name):
                run = self.run_stock("-c", "print('ran')", **{name: str(self.live / "cache")})
                self.assertEqual((run.returncode, run.stdout), (2, ""), run.stderr)
                self.assertIn("outside ~/.hermes", run.stderr)
                self.assertEqual(self.listing(), before)

    @unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
    def test_the_guard_lets_the_scripted_run_through_and_refuses_the_plain_one(self):
        """The guard asks about the fake live home ($HOME) and the account's real one; run_stock.sh must have covered both. The same for the logins."""
        for name in LOGINS:
            self.make_login(self.home / name)
        scripted = self.run_stock("-c", GUARD)
        self.assertEqual((scripted.returncode, scripted.stdout.strip()), (0, "went on"), scripted.stderr)
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        plain = subprocess.run([sys.executable, "-B", "-c", GUARD], env=self.env(HERMES_HOME=outside, TMPDIR=outside, PYTHONPATH=str(self.tree)), capture_output=True, text=True)
        self.assertEqual((plain.returncode, plain.stdout), (2, ""), plain.stderr)
        self.assertIn(REFUSED, plain.stderr)

    def test_without_sandbox_exec_it_says_so_in_one_line_and_runs(self):
        copy = self.home / "run_stock.sh"
        text = RUN_STOCK.read_text()
        self.assertIn(SANDBOX_EXEC, text)
        copy.write_text(text.replace(SANDBOX_EXEC, "/nonexistent/sandbox-exec"))
        run = self.run_stock("-c", "print('ran'); raise SystemExit(5)", script=copy)
        self.assertEqual((run.returncode, run.stdout), (5, "ran\n"), run.stderr)
        self.assertEqual(len(run.stderr.splitlines()), 1, run.stderr)
        self.assertIn("no sandbox-exec", run.stderr)
        for name in LOGINS:
            self.assertIn(f"~/{name}", run.stderr)


@unittest.skipUnless(HAS_SANDBOX, "no sandbox-exec here")
class StockLoginTest(FakeHomeTest):
    """Stock's own readers, with an expired invented Claude Code login and a valid invented Codex one."""
    TREES = [t for t in os.environ.get("STOCK_TREES", os.path.expanduser("~/.hermes/hermes-agent")).split(":") if os.path.isdir(os.path.join(t, "agent"))]
    PYTHON = os.environ.get("HERMES_PY") or os.path.expanduser("~/.hermes/hermes-agent/venv/bin/python")

    def reads(self, tree, *args):
        stand_in = self.make_login(self.home / "bin" / "security", "#!/bin/sh\nexit 44\n")  # "no such item"; stock finds ``security`` by PATH
        stand_in.chmod(0o755)
        env = {k: v for k, v in self.env().items() if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "OPENAI_"))}
        env.update(HERMES_PY=self.PYTHON, PATH=f"{stand_in.parent}:{os.environ['PATH']}")
        run = subprocess.run(["sh", str(RUN_STOCK), tree, "-c", STOCK_READS, *args], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout.splitlines()[-1])

    def make_logins(self, claude, codex):
        def part(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
        jwt = f"{part({'alg': 'none'})}.{part({'exp': int(time.time()) + 86400})}.x"
        self.make_login(claude / ".credentials.json", json.dumps({"claudeAiOauth": {"accessToken": "invented-a", "refreshToken": "invented-r", "expiresAt": 1000}}))
        self.make_login(codex / "auth.json", json.dumps({"tokens": {"access_token": jwt, "refresh_token": "invented-r"}}))

    def test_stock_finds_no_login_and_sends_nothing(self):
        if not self.TREES or not os.path.exists(self.PYTHON):
            self.skipTest("no stock Hermes; name one in STOCK_TREES")
        nothing = {"claude": False, "token": False, "codex": False, "asked": False}
        elsewhere = self.home / "named-later"
        self.make_logins(self.home / ".claude", self.home / ".codex")
        self.make_logins(elsewhere / "claude", elsewhere / "codex")
        named = (str(elsewhere / "claude"), str(elsewhere / "codex"))
        for number, tree in enumerate(self.TREES):
            own_home = str(self.home / f"own-home-{number}")  # one per tree: stock saves the Codex login it borrows there
            with self.subTest("the sandbox alone: a test's own home, without the setting", tree=tree):
                self.assertEqual(self.reads(tree, "", "", own_home), nothing)
            with self.subTest("the setting alone: directories the sandbox does not know", tree=tree):
                self.assertEqual(self.reads(tree, *named, ""), nothing)
            with self.subTest("neither: this check can fail", tree=tree):
                self.assertEqual(self.reads(tree, *named, own_home), {"claude": True, "token": False, "codex": True, "asked": True})


if __name__ == "__main__":
    unittest.main()
