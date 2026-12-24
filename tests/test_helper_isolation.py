"""Regression (0.11.1): the dashboard API must use helper files from its own plugin folder, whatever is already in sys.modules.

The gateway loads the plugin once per profile; bot profiles may run another version, and their copies register the same shared
helper module names (``positronick_ticket_meta`` ...).  A copy from an older version (here ticket_meta without ``profile_name``)
loaded first must not be used by this checkout's API: /quota and /usage must not answer 500 and every helper the API uses,
including the ones helpers load each other by shared name, must come from the API's own folder.  The old module objects in
sys.modules must stay untouched.

Run: HERMES_HOME=<temp outside ~/.hermes> <hermes python> -m unittest discover -s tests -p 'test_helper_isolation.py' -v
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
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
HELPERS = (
    ("positronick_ticket_meta", "ticket_meta.py"),
    ("positronick_pins", "pins.py"),
    ("positronick_proxy_settings", "proxy_settings.py"),
    ("positronick_proxy_runtime", "proxy_runtime.py"),
    ("positronick_memory_review", "memory_review.py"),
    ("positronick_delivery_watch", "delivery_watch.py"),
    ("positronick_app_chats", "app_chats.py"),
    ("positronick_plan_mode", "plan_mode.py"),
    ("positronick_quota", "quota.py"),
    ("positronick_litellm", "litellm.py"),
    ("positronick_usage", "usage.py"),
    ("positronick_needs_you", "needs_you.py"),
)


class HelperIsolationTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="positronick-isolation-home-")
        self.old = tempfile.mkdtemp(prefix="positronick-isolation-old-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(shutil.rmtree, self.old, True)
        for _, filename in HELPERS:
            shutil.copy2(ROOT / filename, pathlib.Path(self.old) / filename)
        # an older ticket_meta: 0.11.0 moved profile_name() here from step_settings.py, 0.8.2 does not have it
        meta = pathlib.Path(self.old) / "ticket_meta.py"
        text = meta.read_text(encoding="utf-8")
        self.assertIn("def profile_name(", text)
        meta.write_text(text.replace("def profile_name(", "def _legacy_profile_name(", 1), encoding="utf-8")

    def test_the_api_uses_only_its_own_helpers_and_quota_and_usage_do_not_500(self):
        helper_pairs = repr(HELPERS)
        root = repr(str(ROOT))
        old = repr(str(self.old))
        code = textwrap.dedent(f"""
            import importlib.util, pathlib, sys

            OLD = pathlib.Path({old})
            ROOT = pathlib.Path({root})
            HELPERS = {helper_pairs}

            def load(name, path):
                spec = importlib.util.spec_from_file_location(name, path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[name] = module
                spec.loader.exec_module(module)
                return module

            old_modules = {{}}
            for name, filename in HELPERS:
                old_modules[name] = load(name, OLD / filename)
            old_meta = old_modules["positronick_ticket_meta"]
            assert not hasattr(old_meta, "profile_name"), "fixture must be an older ticket_meta"

            api_spec = importlib.util.spec_from_file_location("positronick_plugin_api_isolation", ROOT / "dashboard" / "plugin_api.py")
            api = importlib.util.module_from_spec(api_spec)
            sys.modules["positronick_plugin_api_isolation"] = api
            api_spec.loader.exec_module(api)

            attrs = ("ticket_meta", "pins", "app_chats", "plan_mode", "proxy_settings", "proxy_runtime",
                     "quota", "litellm", "usage", "needs_you", "memory_review", "delivery_watch")
            wrong = []
            for attr in attrs:
                module = getattr(api, attr)
                path = pathlib.Path(module.__file__).resolve()
                if ROOT.resolve() not in path.parents:
                    wrong.append((attr, str(path)))
            assert not wrong, "API helpers outside its own plugin folder: " + repr(wrong)

            linked = [
                ("usage.quota", api.usage.quota),
                ("usage.litellm", api.usage.litellm),
                ("litellm.quota", api.litellm.quota),
                ("plan_mode.ticket_meta", api.plan_mode.ticket_meta),
                ("plan_mode.app_chats", api.plan_mode.app_chats),
                ("pins.ticket_meta", api.pins.ticket_meta),
                ("app_chats.ticket_meta", api.app_chats.ticket_meta),
                ("proxy_settings.ticket_meta", api.proxy_settings.ticket_meta),
                ("memory_review.ticket_meta", api.memory_review.ticket_meta),
                ("proxy_runtime._load_settings_module()", api.proxy_runtime._load_settings_module()),
                ("quota._litellm_module()", api.quota._litellm_module()),
            ]
            wrong_links = []
            for label, module in linked:
                path = pathlib.Path(module.__file__).resolve()
                if ROOT.resolve() not in path.parents:
                    wrong_links.append((label, str(path)))
            assert not wrong_links, "helpers loaded from another folder: " + repr(wrong_links)

            # the old sys.modules copies are untouched, and resetting the API quota does not reset an old litellm object
            for name, _ in HELPERS:
                assert sys.modules[name] is old_modules[name], "sys.modules entry replaced: " + name
            assert not hasattr(old_meta, "profile_name"), "the old ticket_meta module was mutated"
            old_litellm_reset = []
            old_modules["positronick_litellm"].reset = lambda: old_litellm_reset.append(True)
            api.quota.reset()
            assert old_litellm_reset == [], "api.quota.reset() reached the old litellm module"

            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            app = FastAPI()
            app.include_router(api.router)
            client = TestClient(app, raise_server_exceptions=False)
            for path in ("/quota", "/usage"):
                response = client.get(path)
                assert response.status_code != 500, (path, response.status_code, response.text[:200])

            print("ISOLATION OK")
        """)
        base = {k: v for k, v in os.environ.items()
                if k not in ("HERMES_HOME", "TMPDIR", "HERMES_PROFILE_NAME", "HERMES_PROFILE", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD")}
        base.update(HERMES_HOME=self.home, TMPDIR=self.home, POSITRONICK_PROXY="off")
        child = subprocess.run([sys.executable, "-c", code], env=base, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertIn("ISOLATION OK", child.stdout)


if __name__ == "__main__":
    unittest.main()
