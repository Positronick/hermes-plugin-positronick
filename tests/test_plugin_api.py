"""/health of the plugin API: the Hermes version it reports (0.9.0, R13) and the 0.9.0 constants.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_plugin_api.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import sys
import types
import unittest

from test_quota import load_api


class HealthHermesVersionTest(unittest.TestCase):
    def setUp(self):
        self.api = load_api()
        names = ("hermes_cli", "hermes_cli.version_info", "importlib.metadata")
        self.saved = {n: sys.modules.get(n) for n in names}
        self.addCleanup(self.restore)
        import importlib.metadata as metadata
        self.metadata, self.real_version = metadata, metadata.version

    def restore(self):
        for n, m in self.saved.items():
            if m is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = m
        self.metadata.version = self.real_version

    def stub(self, info=None, metadata=None, info_raises=False):
        if info is not None or info_raises:
            pkg, mod = types.ModuleType("hermes_cli"), types.ModuleType("hermes_cli.version_info")
            pkg.__path__ = []

            def get_version_info():
                if info_raises:
                    raise RuntimeError("no stamp")
                return types.SimpleNamespace(base_version=info)
            mod.get_version_info = get_version_info
            sys.modules["hermes_cli"], sys.modules["hermes_cli.version_info"] = pkg, mod
        else:  # an older Hermes: no version_info at all
            pkg = types.ModuleType("hermes_cli")
            pkg.__path__ = []
            sys.modules["hermes_cli"] = pkg
            sys.modules["hermes_cli.version_info"] = None  # None in sys.modules: the import raises ImportError, whatever PYTHONPATH holds

        def version(_name):
            if metadata is None:
                raise self.metadata.PackageNotFoundError("hermes-agent")
            return metadata
        self.metadata.version = version

    def test_health_hermes_version_from_version_info(self):  # metadata said 0.21.4 on Hermes 1.0.6
        self.stub(info="1.0.6", metadata="0.21.4")
        self.assertEqual(self.api._hermes_version(), "1.0.6")
        self.assertEqual(self.api.health()["hermes"], "1.0.6")

    def test_metadata_is_used_when_version_info_is_missing_or_raises(self):
        self.stub(info=None, metadata="0.23.6")
        self.assertEqual(self.api._hermes_version(), "0.23.6")
        self.stub(info_raises=True, metadata="0.23.6")
        self.assertEqual(self.api._hermes_version(), "0.23.6")

    def test_a_source_checkout_and_no_metadata_read_as_unknown(self):
        self.stub(info="0.0.0", metadata="0.0.0")
        self.assertEqual(self.api._hermes_version(), "unknown")
        self.stub(info="", metadata=None)
        self.assertEqual(self.api._hermes_version(), "unknown")

    def test_health_says_api_8_plugin_0_9_0_and_lists_quota_accounts_then_litellm(self):
        body = self.api.health()
        self.assertEqual((body["version"], body["api"]), ("0.10.0", 8))
        self.assertEqual(body["features"][-3:], ["quota_accounts", "litellm", "needs_you"])


if __name__ == "__main__":
    unittest.main()
