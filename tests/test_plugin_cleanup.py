"""v0.11.0 cleanup: the step features are gone, the proxy wrappers stay off until a setting is stored, and plan_mode reads
sessions through the public persistence API.

Run: HERMES_HOME=<temp> <hermes python> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
REMOVED = ("step_cap.py", "step_journal.py", "step_settings.py", "board_digest.py")
REMOVED_TESTS = ("test_step_settings.py", "test_step_journal.py", "test_step_cap.py", "test_steps_api.py",
                 "test_step_settings_api.py", "test_board_digest.py", "test_run_kind.py")


def load_module(name, path, reuse=True):
    if reuse and name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TempHome(unittest.TestCase):
    ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD", "HERMES_PROFILE_NAME", "HERMES_PROFILE",
                "POSITRONICK_PROXY")

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in self.ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in self.ENV_KEYS[1:]:
            os.environ.pop(key, None)
        self.meta = load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.proxy = load_module("positronick_proxy_settings", ROOT / "proxy_settings.py")
        self.proxy.reset_cache()

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)


class RemovedFeaturesTest(unittest.TestCase):
    def test_the_four_step_modules_and_their_tests_are_gone(self):
        for name in REMOVED:
            self.assertFalse((ROOT / name).exists(), name)
        for name in REMOVED_TESTS:
            self.assertFalse((ROOT / "tests" / name).exists(), name)

    def test_no_python_file_outside_tests_imports_hermes_state(self):
        pattern = re.compile(r"^\s*(?:from|import)\s+hermes_state\b", re.M)
        offenders = []
        for path in ROOT.rglob("*.py"):
            rel = path.relative_to(ROOT)
            if rel.parts[0] in ("tests", ".git") or rel.parts[0] == "scripts":
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
                offenders.append(str(rel))
        self.assertEqual(offenders, [])

    def test_plan_mode_uses_the_public_persistence_reader(self):
        text = (ROOT / "plan_mode.py").read_text()
        self.assertNotIn("hermes_state", text)
        self.assertIn("open_persistence_reader", text)
        self.assertIn("persistence.gateway.routing", text)

    def test_plugin_metadata_is_0_11_0_and_lists_no_step_feature(self):
        yaml_text = (ROOT / "plugin.yaml").read_text()
        self.assertIn("version: 0.11.0", yaml_text)
        for word in ("board digest", "step journal", "step cap"):
            self.assertNotIn(word, yaml_text.lower())
        manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text())
        self.assertEqual(manifest["version"], "0.11.0")


class DataPreservationTest(TempHome):
    def test_existing_step_data_is_left_alone(self):
        data_dir = pathlib.Path(self.home) / "plugin-data" / "positronick"
        data_dir.mkdir(parents=True, exist_ok=True)
        steps_db = data_dir / "steps.db"
        steps_db.write_bytes(b"not-a-real-db-but-must-not-be-deleted")
        conn = sqlite3.connect(self.meta.db_path())
        try:
            conn.executescript(self.meta._SCHEMA)
            conn.execute("CREATE TABLE step_settings (scope TEXT PRIMARY KEY, digest INTEGER)")
            conn.execute("INSERT INTO step_settings (scope, digest) VALUES ('global', 1)")
            conn.commit()
        finally:
            conn.close()
        self.meta.init_db()
        conn = sqlite3.connect(self.meta.db_path())
        try:
            row = conn.execute("SELECT scope, digest FROM step_settings").fetchone()
            columns = {r[1] for r in conn.execute("PRAGMA table_info(step_settings)")}
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        self.assertEqual(row, ("global", 1))
        self.assertEqual(columns, {"scope", "digest"})
        self.assertNotIn("step_settings", self.meta._SCHEMA)
        self.assertIn("schema_version", tables)
        self.assertTrue(steps_db.exists())
        self.assertEqual(steps_db.read_bytes(), b"not-a-real-db-but-must-not-be-deleted")

    def test_profile_name_lives_in_ticket_meta(self):
        os.environ["HERMES_PROFILE_NAME"] = "scout"
        self.assertEqual(self.meta.profile_name(), "scout")
        os.environ.pop("HERMES_PROFILE_NAME")
        os.environ["HERMES_PROFILE"] = "worker"
        self.assertEqual(self.meta.profile_name(), "worker")
        os.environ.pop("HERMES_PROFILE")
        self.assertEqual(self.meta.profile_name(), "default")


class ProxyGatingTest(TempHome):
    def setUp(self):
        super().setUp()
        from test_proxy_runtime import LOOP, make_stock
        self.LOOP = LOOP
        self.proxy_runtime = load_module("positronick_proxy_runtime", ROOT / "proxy_runtime.py")
        self.proxy_runtime.revert()
        self.proxy_runtime.set_alive(None)
        self.proxy_runtime._warned.clear()
        self.mods, self.consumer = make_stock()
        sys.modules["fake_agent.run_agent"] = self.consumer
        self.rp = self.mods["hermes_cli.runtime_provider"]
        self.adapter = self.mods["agent.anthropic_adapter"]
        self.retry = self.mods["agent.retry_utils"]
        self.originals = {
            "override_ok": self.rp._anthropic_base_url_override_ok,
            "cfg_base_url": self.rp._anthropic_cfg_base_url,
            "build_client": self.adapter.build_anthropic_client,
            "backoff": self.retry.adaptive_rate_limit_backoff,
        }

    def tearDown(self):
        self.proxy_runtime.revert()
        self.proxy_runtime.set_alive(None)
        sys.modules.pop("fake_agent.run_agent", None)
        super().tearDown()

    def _current(self):
        return {
            "override_ok": self.rp._anthropic_base_url_override_ok,
            "cfg_base_url": self.rp._anthropic_cfg_base_url,
            "build_client": self.adapter.build_anthropic_client,
            "backoff": self.retry.adaptive_rate_limit_backoff,
        }

    def _kwargs(self):
        return dict(resolve=lambda name: self.mods[name], profile=lambda: "scout",
                    config=lambda: {"provider": "anthropic", "base_url": self.LOOP})

    def _assert_originals(self):
        self.assertEqual(self._current(), self.originals)
        for key, fn in self._current().items():
            self.assertIs(fn, self.originals[key], key)

    def test_no_stored_setting_leaves_the_four_core_functions_untouched(self):
        result = self.proxy_runtime.apply(**self._kwargs())
        self._assert_originals()
        self.assertEqual(result["applied"], [])
        self.assertIn("no proxy setting stored", [item.get("reason") for item in result["skipped"]])
        self.assertFalse(self.proxy_runtime._state.get("done"))
        self.assertFalse(self.proxy.db_path().exists())

    def test_saving_a_setting_wraps_the_four_functions_and_deleting_it_restores_them(self):
        self.proxy_runtime.sync_with_store(**self._kwargs())
        self._assert_originals()
        self.proxy.put_settings("global", {"enabled": True, "base_url": self.LOOP}, updated_by="app")
        self.proxy.reset_cache()
        result = self.proxy_runtime.sync_with_store(**self._kwargs())
        self.assertEqual(len(result["applied"]), 4)
        self.assertTrue(self.proxy_runtime._state.get("done"))
        current = self._current()
        for key in current:
            self.assertIsNot(current[key], self.originals[key], key)
        self.proxy.delete_settings("global")
        self.proxy.reset_cache()
        self.proxy_runtime.sync_with_store(**self._kwargs())
        self._assert_originals()

    def test_the_dashboard_proxy_write_and_delete_sync_the_runtime(self):
        api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(api.router, prefix="/api/plugins/positronick")
        http = TestClient(app)
        calls = []
        original = self.proxy_runtime.sync_with_store

        def record(*args, **kwargs):
            calls.append((args, kwargs))
            return {"applied": [], "skipped": [], "done": False}

        self.proxy_runtime.sync_with_store = record
        try:
            response = http.put("/api/plugins/positronick/proxy/global", json={"enabled": True})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(calls), 1)
            response = http.delete("/api/plugins/positronick/proxy/bot/scout")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(calls), 2)
        finally:
            self.proxy_runtime.sync_with_store = original


if __name__ == "__main__":
    unittest.main()
