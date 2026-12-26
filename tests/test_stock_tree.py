"""A run on one Hermes version tests only that version: no Python file in ``tests/`` names the live checkout in a string, and ``_stock_tree`` has no fallback.

The checkout's directory name is written in two parts below, so that this file does not fail on itself.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_stock_tree.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import ast
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

from _stock_tree import use_stock_tree  # noqa: E402

TESTS = pathlib.Path(__file__).resolve().parent
CHECKOUT = "hermes" + "-agent"
NAMED = re.compile(rf"(?<![\w.-]){CHECKOUT}(?![\w.-])")
# Calls whose argument is the name of the Python package, which is spelled like the checkout's directory.
PACKAGE_CALLS = {"PackageNotFoundError", "version", "distribution"}
INSTEAD = "names the live checkout; read stock from HERMES_AGENT_DIR, with use_stock_tree() of tests/_stock_tree.py"


def live_checkout_lines(source):
    """The lines of Python ``source`` with a string that names the checkout's directory, whole or as one part of a path. Comments, docstrings and the package's name do not count."""
    tree = ast.parse(source)
    allowed = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):  # a docstring
            allowed.add(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in PACKAGE_CALLS:
            allowed.update(arg for arg in node.args if isinstance(arg, ast.Constant) and arg.value == CHECKOUT)
    return sorted({node.lineno for node in ast.walk(tree)
                   if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in allowed and NAMED.search(node.value)})


class NoLiveCheckoutTest(unittest.TestCase):
    def test_no_python_test_file_names_the_live_checkout(self):
        files = sorted(TESTS.rglob("*.py"))
        self.assertIn(TESTS / "test_plan_mode_followups.py", files)
        hits = [f"{path.relative_to(TESTS.parent)}:{line}: {INSTEAD}" for path in files for line in live_checkout_lines(path.read_text(encoding="utf-8"))]
        self.assertEqual(hits, [], "\n" + "\n".join(hits))

    def test_it_finds_the_checkout_however_the_path_is_built(self):
        for text in (f'os.path.expanduser("~/.hermes/{CHECKOUT}")', f'os.environ.get("HERMES_AGENT_DIR", "~/.hermes/{CHECKOUT}")',
                     f'pathlib.Path.home() / ".hermes" / "{CHECKOUT}"', f'os.path.join(home, "{CHECKOUT}", "agent")', f'f"{{home}}/{CHECKOUT}/agent"',
                     f"CHILD = '''open(\"/x/.hermes/{CHECKOUT}/cli.py\")'''", f'version("~/.hermes/{CHECKOUT}")'):
            with self.subTest(text):
                self.assertEqual(live_checkout_lines("x = 1\n" + text), [2])

    def test_it_leaves_comments_docstrings_and_the_package_name_alone(self):
        for text in (f"# ~/.hermes/{CHECKOUT}", f'def f():\n    """Not ~/.hermes/{CHECKOUT}."""', f'metadata.version("{CHECKOUT}")',
                     f'raise PackageNotFoundError("{CHECKOUT}")', f'"/x/{CHECKOUT}-1.0.8" + ""', 'os.environ["HERMES_AGENT_DIR"]'):
            with self.subTest(text):
                self.assertEqual(live_checkout_lines(text), [])


class UseStockTreeTest(unittest.TestCase):
    def use(self, value, needs="hermes_state.py"):
        """``(the skip reason or None, the first sys.path entry during the test)``, with ``HERMES_AGENT_DIR`` set to ``value`` (None: not set)."""
        first = []

        class Probe(unittest.TestCase):
            def runTest(self):
                use_stock_tree(self, needs)
                first.append(sys.path[0])

        result, before = unittest.TestResult(), list(sys.path)
        with mock.patch.dict(os.environ, {} if value is None else {"HERMES_AGENT_DIR": value}):
            if value is None:
                os.environ.pop("HERMES_AGENT_DIR", None)
            Probe().run(result)
        self.assertEqual((result.errors, result.failures, sys.path), ([], [], before))
        return (result.skipped[0][1] if result.skipped else None), (first or [None])[0]

    def test_without_a_named_tree_the_test_is_skipped_with_the_reason(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                reason, first = self.use(value)
                self.assertIn("HERMES_AGENT_DIR is not set", reason or "")
                self.assertIsNone(first)

    def test_a_tree_without_the_file_is_skipped_and_named_and_one_with_it_is_used(self):
        with tempfile.TemporaryDirectory() as tree:
            reason, first = self.use(tree)
            self.assertIn(f"has no hermes_state.py: {tree}", reason or "")
            self.assertIsNone(first)
            (pathlib.Path(tree) / "hermes_state.py").touch()
            self.assertEqual(self.use(tree), (None, tree))


if __name__ == "__main__":
    unittest.main()
