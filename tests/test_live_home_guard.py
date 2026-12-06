"""The suite's live-home guard (t_35e72593): a run whose plugin database would be Nick's live ``~/.hermes/plugin-data/positronick/data.db`` ends
at once with a clear message. Each case runs in a child process with a FAKE home directory (``HOME=<temp>``), so nothing real is touched; the
fake ``<temp>/.hermes`` plays the live root. Stock maps a ``HERMES_HOME`` under it to that root (hermes_constants.py ``_hermes_root_of``).

Run: HERMES_HOME=<temp outside ~/.hermes> <hermes python> -m unittest tests.test_live_home_guard -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS = pathlib.Path(__file__).resolve().parent
MESSAGE = "refused: the plugin DB would be Nick's live one; set HERMES_HOME and TMPDIR outside ~/.hermes"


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
                child = self.run_child("import _live_home_guard; print('went on')", HERMES_HOME=str(home))
                self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
                self.assertIn(MESSAGE, child.stderr)
                self.assertNotIn("went on", child.stdout, "nothing runs after the refusal")

    def test_a_temp_home_made_later_under_the_live_root_aborts_too(self):
        """The suite's own homes come from ``tempfile.mkdtemp``: a TMPDIR under the live root is what caused the incident."""
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        scratch = self.live / "profiles" / "backend" / "cache" / "scratch"
        child = self.run_child("import _live_home_guard, tempfile; tempfile.mkdtemp(prefix='positronick-home-'); print('went on')",
                               HERMES_HOME=outside, TMPDIR=str(scratch))
        self.assertEqual(child.returncode, 2, child.stdout + child.stderr)
        self.assertIn(MESSAGE, child.stderr)
        self.assertNotIn("went on", child.stdout)
        for leftover in scratch.iterdir():
            self.assertEqual(list(leftover.iterdir()), [], "the refused directory was never written into")

    def test_a_home_outside_the_live_root_runs_on(self):
        outside = tempfile.mkdtemp(prefix="positronick-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        child = self.run_child("import _live_home_guard, tempfile; tempfile.mkdtemp(prefix='positronick-home-'); print('went on')",
                               HERMES_HOME=outside, TMPDIR=outside)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertIn("went on", child.stdout)

    def test_the_real_run_is_outside_the_live_root(self):
        """The check this very run passed: its plugin database path is not under the real ~/.hermes."""
        real = pathlib.Path(os.path.realpath(_live_home_guard._db_path(None)))
        for root in _live_home_guard.live_roots():
            self.assertNotIn(root, [real, *real.parents])


if __name__ == "__main__":
    unittest.main()
