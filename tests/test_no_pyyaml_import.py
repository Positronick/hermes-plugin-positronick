"""No file of the plugin or its suite imports PyYAML at module level (t_296989d9).

Stock Hermes 1.0 does not ship PyYAML: its venv reads YAML through ``ruamel.yaml`` behind ``hermes_yaml`` (hermes_cli/config.py:30,
``import hermes_yaml as yaml``). 0.23.6 only has PyYAML as somebody else's dependency. A module-level ``import yaml`` in a test file errors that file's
import on 1.0.x (the one error of t_4c604ac0); in a plugin module it would stop the plugin loading. Both are caught here, by name, on any Hermes.

What to use instead: a test reads YAML with ``tests/_yaml_read.py`` (``hermes_yaml.safe_load`` when a Hermes tree is on the path, else ruamel);
plugin code reads config through stock's own loaders (``hermes_cli.config``) and never parses YAML itself. A function-level import is not
flagged (it only breaks the code path that runs it); an import that runs when the module loads is, wherever it sits (top, ``try``, ``if``,
``match``/``case``, and a class body: a class body executes on import).

Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_no_pyyaml_import -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import ast
import os
import pathlib
import unittest

import _yaml_read

ROOT = pathlib.Path(__file__).resolve().parent.parent
HOW = ("PyYAML is not shipped by stock Hermes 1.0 (it reads YAML through ruamel.yaml behind hermes_yaml). In a test use "
       "`import _yaml_read` (tests/_yaml_read.py: hermes_yaml.safe_load, else ruamel.yaml); in plugin code read config through "
       "hermes_cli.config and never parse YAML yourself.")


def _module_level_statements(body):
    """Every statement that runs on import: the module body and the bodies of if/try/with/for/while in it, and class bodies (a class body runs on import), but not def bodies."""
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from _module_level_statements(getattr(node, field, None) or [])
        for handler in getattr(node, "handlers", None) or []:
            yield from _module_level_statements(handler.body)
        for case in getattr(node, "cases", None) or []:  # match/case: the bodies sit under .cases, not .body
            yield from _module_level_statements(case.body)


def pyyaml_imports(source):
    """Line numbers of the module-level PyYAML imports in ``source``: ``import yaml``, ``import yaml.x``, ``from yaml import x``."""
    lines = []
    for node in _module_level_statements(ast.parse(source).body):
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "yaml" for alias in node.names):
            lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "yaml":
            lines.append(node.lineno)
    return lines


def python_files():
    for directory, subdirs, names in os.walk(ROOT):
        subdirs[:] = sorted(d for d in subdirs if not d.startswith(".") and d != "__pycache__")  # .git, .worktrees
        for name in sorted(names):
            if name.endswith(".py"):
                yield pathlib.Path(directory) / name


class NoPyYamlImportTest(unittest.TestCase):
    def test_no_file_of_the_plugin_or_its_tests_imports_yaml_at_module_level(self):
        files = list(python_files())
        self.assertTrue(any(f.parent == ROOT / "tests" for f in files) and any(f.parent == ROOT for f in files), "the walk found no files")
        found = [f"{path.relative_to(ROOT)}:{line}" for path in files for line in pyyaml_imports(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], f"module-level PyYAML import in {', '.join(found)}. {HOW}")

    # -- the scanner itself: each shape it must flag, and each it must leave alone ---------------------------------------
    def test_the_scanner_flags_every_module_level_shape(self):
        for source in ("import yaml\n", "import os, yaml\n", "import yaml as y\n", "import yaml.constructor\n", "from yaml import safe_load\n",
                       "from yaml.constructor import X\n", "try:\n    import yaml\nexcept ImportError:\n    yaml = None\n",
                       "try:\n    pass\nexcept Exception:\n    import yaml\n", "if True:\n    import yaml\n", "with open(__file__):\n    import yaml\n",
                       "try:\n    pass\nfinally:\n    import yaml\n", "for _ in (1,):\n    import yaml\n", "while 0:\n    pass\nelse:\n    import yaml\n",
                       "class C:\n    import yaml\n", "class C:\n    class D:\n        import yaml\n", "class C:\n    if True:\n        import yaml\n",
                       "match 1:\n    case 1:\n        import yaml\n", "match 1:\n    case 2:\n        pass\n    case _:\n        try:\n            import yaml\n        except ImportError:\n            pass\n"):
            with self.subTest(source):
                self.assertEqual(len(pyyaml_imports(source)), 1)

    def test_the_scanner_leaves_alone_what_is_not_pyyaml_or_not_module_level(self):
        for source in ("", "import ruamel.yaml\n", "from ruamel.yaml import YAML\n", "import hermes_yaml\n", "import hermes_yaml as yaml\n",
                       "import _yaml_read\n", "from . import yaml\n", "import yamlish\n", "x = 'import yaml'\n# import yaml\n",
                       "def f():\n    import yaml\n", "class C:\n    def f(self):\n        import yaml\n", "class C:\n    class D:\n        def f(self):\n            import yaml\n",
                       "match 1:\n    case 1:\n        def f():\n            import yaml\n", "async def f():\n    import yaml\n"):
            with self.subTest(source):
                self.assertEqual(pyyaml_imports(source), [])

    def test_the_scanner_reports_the_line(self):
        self.assertEqual(pyyaml_imports("import os\n\nimport yaml\n"), [3])

    def test_the_test_helper_reads_yaml_and_fails_on_bad_yaml_without_pyyaml(self):
        self.assertEqual(_yaml_read.safe_load("a: {b: [1, 2]}\n"), {"a": {"b": [1, 2]}})
        self.assertIsNone(_yaml_read.safe_load(""))
        with self.assertRaises(_yaml_read.YAMLError):
            _yaml_read.safe_load("model: [unclosed\n  x: : :\n")


if __name__ == "__main__":
    unittest.main()
