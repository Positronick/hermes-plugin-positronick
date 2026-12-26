"""The person's rules for switching accounts (``account_rules.py``), their routes, and that the hooks obey them.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_account_rules.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import os
import pathlib
import sys
from contextlib import closing
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_account_switch as base

BASE = "/api/plugins/positronick/accounts"
# The root home never borrows a login of another tool.
CONFIG = {**base.CONFIG, "auth": {"adopt_external_logins": False}}


def load_api():
    name = "positronick_plugin_api"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, base.ROOT / "dashboard" / "plugin_api.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


class ApiCase(base.Case):
    """A temporary Hermes root with this plugin's routes. ``self.rules``, ``self.state`` and ``self.switch`` are the modules the routes use."""

    def setUp(self):
        super().setUp()
        self.api = load_api()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.rules, self.state = (sys.modules.get(f"positronick_account_{name}") for name in ("rules", "state"))  # None on a version without them

    def home(self, path, config=CONFIG):
        return super().home(path, config)

    def bot(self, name="bot"):
        return self.home(os.path.join(self.root, "profiles", name))

    def call(self, method, path, status=200, **kwargs):
        answer = self.http.request(method, BASE + path, **kwargs)
        self.assertEqual(answer.status_code, status, answer.text)
        return answer.json()

    def break_the_database(self):
        for suffix in ("", "-wal", "-shm"):
            pathlib.Path(str(self.meta.db_path()) + suffix).unlink(missing_ok=True)
        self.meta.db_path().parent.mkdir(parents=True, exist_ok=True)
        self.meta.db_path().write_text("this is no database, and it is long enough to be read as one" * 40)


class InheritTest(ApiCase):
    def test_the_defaults(self):
        self.assertEqual(self.rules.effective("bot"), {"tickets": True, "early_percent": None, "notify": False, "source": dict.fromkeys(self.rules.DEFAULTS, "default")})
        self.assertFalse(self.meta.db_path().exists(), "a read creates nothing")

    def test_a_bot_inherits_and_overrides(self):
        self.rules.put_rules("global", {"early_percent": 90, "notify": True})
        self.rules.put_rules("bot:bot", {"early_percent": 60, "tickets": False})
        found = self.rules.effective("bot")
        self.assertEqual((found["tickets"], found["early_percent"], found["notify"]), (False, 60, True))
        self.assertEqual(found["source"], {"tickets": "bot", "early_percent": "bot", "notify": "global"})
        other = self.rules.effective("other")
        self.assertEqual((other["tickets"], other["early_percent"], other["notify"]), (True, 90, True))
        self.rules.put_rules("bot:bot", {"early_percent": None})
        self.assertEqual(self.rules.effective("bot")["early_percent"], 90)

    def test_tickets_off_for_all_bots_wins_over_a_bot(self):
        self.rules.put_rules("bot:bot", {"tickets": True})
        self.rules.put_rules("global", {"tickets": False})
        self.assertEqual((self.rules.effective("bot")["tickets"], self.rules.effective("bot")["source"]["tickets"]), (False, "global"))
        self.rules.put_rules("global", {"notify": False})
        self.rules.put_rules("bot:bot", {"notify": True})
        self.assertIs(self.rules.effective("bot")["notify"], True, "only tickets is a kill switch")

    def test_rules_that_cannot_be_read_are_off(self):
        self.break_the_database()
        found = self.rules.effective("bot")
        self.assertEqual((found["tickets"], found["error"]), (False, "DatabaseError"))

    def test_bad_values_are_refused(self):
        for updates in ({"tickets": 1}, {"tickets": "no"}, {"notify": 0}, {"early_percent": 49}, {"early_percent": 96}, {"early_percent": True}, {"early_percent": 60.0},
                        {"early_percent": "60"}, {"other": 1}, [], None):
            with self.subTest(updates), self.assertRaises(ValueError):
                self.rules.put_rules("global", updates)
        for scope in ("", "bot:", "bot:a b", "team", None, "bot:../x"):
            with self.subTest(scope), self.assertRaises(ValueError):
                self.rules.put_rules(scope, {})
        self.assertEqual(self.table("account_rules"), [])
        for percent in (50, 95):
            self.assertEqual(self.rules.put_rules("global", {"early_percent": percent})["early_percent"], percent)


class RoutesTest(ApiCase):
    def test_the_routes_are_there(self):  # 404 on a version without them
        self.assertEqual(self.call("GET", "/rules"), {"global": None, "bots": {}, "defaults": {"tickets": True, "early_percent": None, "notify": False}})
        self.assertIn("account_switch", self.http.get("/api/plugins/positronick/health").json()["features"])

    def test_write_read_delete(self):
        stored = self.call("PUT", "/rules/global", json={"tickets": False})["rules"]
        self.assertEqual((stored["scope"], stored["tickets"], stored["early_percent"], stored["updated_by"]), ("global", False, None, "app"))
        self.call("PUT", "/rules/bot/default", json={"early_percent": 80})
        listed = self.call("GET", "/rules")
        self.assertEqual((listed["global"]["tickets"], listed["bots"]["default"]["early_percent"]), (False, 80))
        self.assertEqual(self.call("DELETE", "/rules/bot/default"), {"ok": True, "deleted": True})
        self.assertEqual(self.call("DELETE", "/rules/bot/default"), {"ok": True, "deleted": False})
        self.assertEqual(self.call("PUT", "/rules/global", 400, json={"early_percent": 10})["ok"], False)

    def test_a_stale_write_answers_409_and_changes_nothing(self):
        for path in ("/rules/global", "/rules/bot/default"):
            with self.subTest(path):
                first = self.call("PUT", path, json={"early_percent": 80})["rules"]
                second = self.call("PUT", path, json={"early_percent": 70, "if_updated_at": first["updated_at"]})["rules"]
                self.assertGreater(second["updated_at"], first["updated_at"])
                refused = self.call("PUT", path, 409, json={"early_percent": 60, "if_updated_at": first["updated_at"]})
                self.assertEqual((refused["error"], refused["current"]), ("conflict", second))
        self.call("DELETE", "/rules/bot/default", 409, params={"if_updated_at": first["updated_at"]})
        self.assertEqual(self.call("GET", "/rules")["bots"]["default"], second)
        self.call("DELETE", "/rules/bot/default", params={"if_updated_at": second["updated_at"]})
        self.call("PUT", "/rules/bot/default", 409, json={"tickets": True, "if_updated_at": second["updated_at"]})
        self.assertEqual(self.call("GET", "/rules")["bots"], {}, "a deleted row does not come back")

    def test_a_route_serves_only_its_own_bot(self):
        self.bot()
        for method, path, more in (("PUT", "/rules/bot/other", {"json": {}}), ("DELETE", "/rules/bot/default", {}), ("GET", "/state?profile=other", {}),
                                   ("POST", "/undo?profile=default", {"json": {"provider": "x", "account": "y"}})):
            with self.subTest(path):
                self.assertEqual(self.call(method, path, 400, **more)["error"], "wrong_profile")
        for name in ("%20", "a%20b"):
            self.call("PUT", f"/rules/bot/{name}", 400, json={"notify": True})
            self.call("DELETE", f"/rules/bot/{name}", 400)
        self.call("PUT", "/rules/bot/bot", json={"notify": True})
        self.assertEqual([r["scope"] for r in self.table("account_rules")], ["bot:bot"])

    def test_a_store_that_cannot_be_used_answers_503_without_its_path(self):
        self.break_the_database()
        for method, path, more in (("GET", "/rules", {}), ("PUT", "/rules/global", {"json": {"tickets": False}}), ("DELETE", "/rules/bot/default", {})):
            with self.subTest(method):
                self.assertNotIn(self.root, str(self.call(method, path, 503, **more)))


@base.needs_new_hermes
class HooksObeyTest(ApiCase):
    def assertOff(self):
        before = pathlib.Path(self.root, "auth.json").read_bytes()
        self.run_ticket(base.used_up())
        self.assertEqual(pathlib.Path(self.root, "auth.json").read_bytes(), before)

    def test_off_for_all_bots(self):
        self.rules.put_rules("global", {"tickets": False})
        self.rules.put_rules("bot:default", {"tickets": True})
        self.assertOff()
        self.assertNothingDone()
        self.rules.put_rules("global", {"tickets": True})
        self.run_ticket(base.used_up())
        self.assertEqual(self.marked(), ["acc-a"], "and on again")

    def test_off_for_this_bot_and_not_even_the_last_account_is_noted(self):
        self.rules.put_rules("bot:default", {"tickets": False})
        self.write([base.row("acc-a", base.KEY_A, 0)])
        self.assertOff()
        self.assertNothingDone()

    def test_off_for_another_bot_changes_nothing_here(self):
        self.rules.put_rules("bot:other", {"tickets": False})
        self.run_ticket(base.used_up())
        self.assertEqual(self.marked(), ["acc-a"])

    def test_rules_that_cannot_be_read_write_nothing(self):
        real = self.meta.read_rows

        def broken(table, *args):
            if table == "account_rules":
                raise OSError(f"{self.root}/data.db")
            return real(table, *args)
        with mock.patch.object(self.meta, "read_rows", broken), self.assertLogs("positronick.account_switch", "WARNING") as logs:
            self.assertOff()
        self.assertEqual(logs.output, ["WARNING:positronick.account_switch:account switch: nothing was done: the rules could not be read (OSError)"])
        self.assertNothingDone()


class SchemaTest(ApiCase):
    def test_an_older_database_gains_the_table_without_a_version_step(self):
        self.meta.init_db()
        with closing(self.meta.connect()) as conn, conn:
            conn.execute("DROP TABLE account_rules")
        self.assertIs(self.rules.effective("bot")["tickets"], True, "a database that never had a rule")
        self.assertEqual(self.table("account_rules"), [])
        self.assertEqual(max(r["v"] for r in self.table("schema_version")), 7)


if __name__ == "__main__":
    base.unittest.main()
