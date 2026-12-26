"""The suite's live-home guard: a run whose plugin database would be your live ``~/.hermes/plugin-data/positronick/data.db`` ends
at once with a clear message. Each case runs in a child process with a FAKE home directory (``HOME=<temp>``), so nothing real is touched; the
fake ``<temp>/.hermes`` plays the live root. Stock maps a ``HERMES_HOME`` under it to that root (hermes_constants.py ``_hermes_root_of``).

On macOS the guard also ends a run that no sandbox keeps from writing into the live home. The end-to-end check of that, with
the script that makes the sandbox, is ``scripts/check_run_stock.py``.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_live_home_guard.py' -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import ast
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS = pathlib.Path(__file__).resolve().parent
MESSAGE = "refused: the plugin DB would be your live one; set HERMES_HOME and TMPDIR outside ~/.hermes"
SANDBOX_MESSAGE = "refused: this run could write into the live ~/.hermes; use scripts/run_stock.sh <tree> ..."
# Put before the guard's import in a child: the machine looks like one without sandbox-exec (Linux), where only the database check applies.
NO_SANDBOX_EXEC = "import os; _e = os.path.exists; os.path.exists = lambda p: p != '/usr/bin/sandbox-exec' and _e(p); "


class LiveHomeGuardTest(unittest.TestCase):
    def setUp(self):
        self.fake_home = tempfile.mkdtemp(prefix="positronick-guard-")
        self.addCleanup(shutil.rmtree, self.fake_home, True)
        self.live = pathlib.Path(self.fake_home) / ".hermes"
        (self.live / "profiles" / "backend" / "cache" / "scratch").mkdir(parents=True)

    def run_child(self, code, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "TMPDIR")}
        base.update(HOME=self.fake_home, **env)
        return subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(TESTS)!r}); {code}"],
                              env=base, capture_output=True, text=True, timeout=60)

    def test_a_home_under_the_live_root_aborts_the_run_with_the_message(self):
        for home in (self.live, self.live / "profiles" / "backend" / "cache" / "scratch"):
            with self.subTest(home=str(home)):
                child = self.run_child(NO_SANDBOX_EXEC + "import _live_home_guard; print('went on')", HERMES_HOME=str(home))
                self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
                self.assertIn(MESSAGE, child.stderr)
                self.assertNotIn("went on", child.stdout, "nothing runs after the refusal")

    def test_a_temp_home_made_later_under_the_live_root_aborts_too(self):
        """The suite's own homes come from ``tempfile.mkdtemp``: a TMPDIR under the live root is what caused the incident."""
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        scratch = self.live / "profiles" / "backend" / "cache" / "scratch"
        child = self.run_child(NO_SANDBOX_EXEC + "import _live_home_guard, tempfile; tempfile.mkdtemp(prefix='positronick-home-'); print('went on')",
                               HERMES_HOME=outside, TMPDIR=str(scratch))
        self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
        self.assertIn(MESSAGE, child.stderr)
        self.assertNotIn("went on", child.stdout)
        for leftover in scratch.iterdir():
            self.assertEqual(list(leftover.iterdir()), [], "the refused directory was never written into")

    def test_a_home_outside_the_live_root_runs_on(self):
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        child = self.run_child(NO_SANDBOX_EXEC + "import _live_home_guard, tempfile; tempfile.mkdtemp(prefix='positronick-home-'); print('went on')",
                               HERMES_HOME=outside, TMPDIR=outside)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertIn("went on", child.stdout)

    @unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "no sandbox-exec here")
    def test_a_run_that_could_write_into_the_live_home_is_refused(self):
        """The fake live home is writable for the child (this suite's sandbox covers only the real one), so its run must not start."""
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        before = sorted(self.live.rglob("*"))
        child = self.run_child("import _live_home_guard; print('went on')", HERMES_HOME=outside, TMPDIR=outside)
        self.assertEqual((child.returncode, child.stdout), (2, ""), child.stderr)
        self.assertIn(SANDBOX_MESSAGE, child.stderr)
        self.assertEqual(sorted(self.live.rglob("*")), before, "the check itself writes nothing")

    @unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "no sandbox-exec here")
    def test_a_check_that_cannot_answer_refuses(self):
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        for name, broken in (("no such function", "ctypes.CDLL = lambda *a, **k: object()"),
                             ("an error answer", "ctypes.CDLL = lambda *a, **k: types.SimpleNamespace(sandbox_check=lambda *a: -1)")):
            with self.subTest(name):
                child = self.run_child(f"import ctypes, types; {broken}; import _live_home_guard; print('went on')", HERMES_HOME=outside, TMPDIR=outside)
                self.assertEqual((child.returncode, child.stdout), (2, ""), child.stderr)
                self.assertIn(SANDBOX_MESSAGE, child.stderr)

    @unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "no sandbox-exec here")
    def test_the_real_run_cannot_write_into_the_live_root(self):
        """Asked, not tried. The same for the login files of other tools, which it cannot read either, and for ``security``."""
        for root in _live_home_guard.live_roots():
            if root.exists():
                self.assertTrue(_live_home_guard.write_denied(root), root)
        for file in _live_home_guard.login_files():
            if file.exists():
                self.assertTrue(_live_home_guard.write_denied(file) and _live_home_guard.denied(b"file-read-data", file), file)
        self.assertTrue(_live_home_guard.denied(b"process-exec*", "/usr/bin/security"))
        self.assertFalse(_live_home_guard.denied(b"process-exec*", "/bin/ls"), "the check tells a program that may start apart")
        self.assertFalse(_live_home_guard.write_denied(pathlib.Path(self.fake_home)), "the check tells a writable directory apart")

    def test_every_test_file_imports_the_guard_before_anything_else(self):
        """Seven files once did not, and a run of one of them alone was not checked at all."""
        for path in sorted(TESTS.glob("test_*.py")):
            with self.subTest(path.name):
                imports = [node for node in ast.parse(path.read_text()).body if isinstance(node, (ast.Import, ast.ImportFrom))]
                names = [alias.name for node in imports for alias in node.names]
                self.assertEqual(names[:3], ["os", "sys", "_live_home_guard"])

    def test_the_real_run_is_outside_the_live_root(self):
        """The check this very run passed: its plugin database path is not under the real ~/.hermes."""
        real = pathlib.Path(os.path.realpath(_live_home_guard._db_path(None)))
        for root in _live_home_guard.live_roots():
            self.assertNotIn(root, [real, *real.parents])


if __name__ == "__main__":
    unittest.main()
