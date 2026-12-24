"""Conduit CD0: the /steps-settings routes, same shape as the /proxy routes.

Run: HERMES_HOME=<temp> <hermes python> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class RoutesTest(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("HERMES_HOME")
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        self.meta = load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.steps = load_module("positronick_step_settings", ROOT / "step_settings.py")
        self.steps.reset_cache()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick/steps-settings"

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._saved
        shutil.rmtree(self.home, ignore_errors=True)

    def put_global(self, body):
        return self.http.put(f"{self.base}/global", json=body)

    def put_bot(self, name, body):
        return self.http.put(f"{self.base}/bot/{name}", json=body)

    def test_the_api_module_uses_the_one_step_settings_module(self):
        self.assertIs(self.api.step_settings, sys.modules["positronick_step_settings"])

    def test_get_is_empty_before_anything_is_set_and_lists_the_defaults(self):
        body = self.http.get(self.base).json()
        self.assertIsNone(body["global"])
        self.assertEqual(body["bots"], {})
        self.assertEqual(body["defaults"], {
            "digest": True, "journal": False, "cap": False, "cap_steps": 12,
            "board": None, "handoff_mode": "park", "handoff_assignee": None,
        })

    def test_put_get_effective_delete(self):
        response = self.put_global({"journal": True, "cap_steps": 20, "board": "team"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertIs(body["settings"]["journal"], True)
        self.assertEqual(body["settings"]["cap_steps"], 20)
        self.assertEqual(body["settings"]["board"], "team")
        self.assertEqual(body["settings"]["updated_by"], "app")
        bot = self.put_bot("scout", {"cap": True, "cap_steps": 5, "handoff_mode": "triage", "handoff_assignee": "lead"})
        self.assertEqual(bot.status_code, 200)
        self.assertEqual(bot.json()["settings"]["scope"], "bot:scout")
        listed = self.http.get(self.base).json()
        self.assertIs(listed["global"]["journal"], True)
        self.assertEqual(sorted(listed["bots"]), ["scout"])
        self.steps.reset_cache()
        effective = self.http.get(f"{self.base}/effective", params={"bot": "scout"}).json()["effective"]
        self.assertIs(effective["cap"], True)
        self.assertEqual(effective["cap_steps"], 5)
        self.assertEqual(effective["handoff_mode"], "triage")
        self.assertEqual(effective["handoff_assignee"], "lead")
        self.assertIs(effective["journal"], True)
        self.assertEqual(effective["source"]["journal"], "global")
        self.assertEqual(effective["source"]["cap"], "bot")
        first = self.http.delete(f"{self.base}/bot/scout")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"ok": True, "deleted": True})
        self.assertEqual(self.http.delete(f"{self.base}/bot/scout").json(), {"ok": True, "deleted": False})
        self.steps.reset_cache()
        after = self.http.get(f"{self.base}/effective", params={"bot": "scout"}).json()["effective"]
        self.assertIs(after["cap"], False)
        self.assertEqual(after["source"]["cap"], "default")

    def test_effective_settings_say_digest_active(self):
        """CD7: the effective payload carries the derived ``digest_active`` and the list/PUT payloads do not."""
        idle = self.http.get(f"{self.base}/effective").json()["effective"]
        self.assertIs(idle["digest"], True)
        self.assertIs(idle["digest_active"], False)
        response = self.put_global({"board": "team"})
        self.assertNotIn("digest_active", response.json()["settings"])
        self.steps.reset_cache()
        self.assertIs(self.http.get(f"{self.base}/effective").json()["effective"]["digest_active"], True)
        self.assertEqual(self.put_global({"digest_active": True}).status_code, 400, "read-only: it cannot be written")
        self.assertNotIn("digest_active", self.http.get(self.base).json()["global"])

    def test_effective_without_a_bot_is_global_and_defaults(self):
        self.put_global({"digest": False})
        self.steps.reset_cache()
        effective = self.http.get(f"{self.base}/effective").json()["effective"]
        self.assertIs(effective["digest"], False)
        self.assertEqual(effective["source"]["digest"], "global")

    def test_the_literal_routes_are_not_swallowed_by_the_bot_route(self):
        self.assertEqual(self.http.get(f"{self.base}/effective").status_code, 200)
        self.assertEqual(self.put_global({"cap": False}).status_code, 200)

    def test_bad_input_is_a_400_and_stores_nothing(self):
        for body in ({"cap_steps": 2}, {"cap_steps": 51}, {"cap_steps": True}, {"digest": "yes"}, {"cap": 1},
                     {"handoff_mode": "run"}, {"board": "Not A Slug"}, {"handoff_assignee": "a b"}, {"bogus": 1}):
            response = self.put_global(body)
            self.assertEqual(response.status_code, 400, body)
            self.assertFalse(response.json()["ok"], body)
            self.assertIn("detail", response.json())
        self.assertEqual(self.put_bot("bad name", {"cap": True}).status_code, 400)
        self.assertEqual(self.http.delete(f"{self.base}/bot/bad name").status_code, 400)
        self.assertEqual(self.http.put(f"{self.base}/global", json=[1]).status_code, 422)
        self.assertEqual(self.http.get(self.base).json()["bots"], {})
        self.assertIsNone(self.http.get(self.base).json()["global"])

    def test_a_stale_if_updated_at_is_a_409_with_the_current_row(self):
        first = self.put_global({"journal": True}).json()["settings"]
        response = self.put_global({"journal": False, "if_updated_at": first["updated_at"] - 1})
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertIn("error", body)
        self.assertIs(body["current"]["journal"], True)
        self.assertEqual(self.put_global({"journal": False, "if_updated_at": first["updated_at"]}).status_code, 200)
        self.assertEqual(self.put_global({"journal": True, "if_updated_at": -1}).status_code, 400)

    def test_a_store_that_cannot_be_read_is_a_503_on_the_list_route(self):
        original = self.steps.list_settings

        def broken():
            raise sqlite3.OperationalError("database is locked")

        self.steps.list_settings = broken
        try:
            response = self.http.get(self.base)
        finally:
            self.steps.list_settings = original
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        self.assertIn("locked", response.json()["error"])

    def test_effective_never_fails_when_the_store_is_unreadable(self):
        original = self.steps._read_rows

        def broken(scopes):
            raise sqlite3.OperationalError("database is locked")

        self.steps._read_rows = broken
        self.steps.reset_cache()
        try:
            response = self.http.get(f"{self.base}/effective", params={"bot": "scout"})
        finally:
            self.steps._read_rows = original
            self.steps.reset_cache()
        self.assertEqual(response.status_code, 200)
        effective = response.json()["effective"]
        self.assertIs(effective["digest"], False)
        self.assertIs(effective["journal"], False)
        self.assertIs(effective["cap"], False)
        self.assertIn("locked", effective["error"])

    def test_a_put_creates_the_v6_table_in_the_temp_db(self):
        self.put_global({"cap": False})
        path = self.meta.db_path()
        self.assertIn(pathlib.Path(self.home).resolve(), path.resolve().parents)
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM step_settings").fetchone()[0], 1)

    def test_health_is_the_v0_9_answer(self):
        body = self.http.get("/api/plugins/positronick/health").json()
        self.assertEqual(body["api"], 8)
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery",
                                            "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you"])


if __name__ == "__main__":
    unittest.main()
