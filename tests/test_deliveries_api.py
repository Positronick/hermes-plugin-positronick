"""v0.5 "bot delivery" read endpoint: ``GET /api/plugins/positronick/deliveries/{id}?bot=``.

Receipts are real JSON files under temp homes (``<home>/runtime/bot_live_delivery/<id>.json``); only the two seams of
``delivery_watch`` that reach Hermes (the home list and the receipt reader) are replaced, and put back afterwards. Nothing
reads a real Hermes home.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run that could write into the live ~/.hermes)
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

os.environ.setdefault("POSITRONICK_PROXY", "off")  # importing the plugin must not patch the real Hermes

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "/api/plugins/positronick"
D1 = "a" * 32
D2 = "b" * 40
KEYS = {"delivery_id", "status", "from", "to", "updated_at"}
SECRET_KEYS = ("message", "reply", "principal_id", "profile_home", "session_id", "admission_id", "operator", "author")
MTIME = 1700000123


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_api():
    return load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")


def full_record(delivery_id=D1, status="settled", author="bot:alice", **extra):
    """A record shaped like the dev one (keys: admission_id, delivery_id, message, operator, principal_id, profile_home, reply,
    session_id, status) plus the author."""
    return {"admission_id": "adm-1", "delivery_id": delivery_id, "message": "SECRET TEXT", "operator": {"id": "op-1"},
            "principal_id": "p-1", "profile_home": "/secret/home", "reply": "SECRET REPLY", "session_id": "target-session",
            "status": status, "author": {"id": author}, **extra}


class DeliveriesApiTest(unittest.TestCase):
    def setUp(self):
        self.api = load_api()
        self.watch = self.api.delivery_watch
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="positronick-deliveries-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        self.scout = self.root / "profiles" / "scout"
        self.homes = [self.root, self.scout]
        for name in ("_homes", "_read_delivery"):
            self.addCleanup(setattr, self.watch, name, getattr(self.watch, name))
        self.watch._homes = lambda: list(self.homes)
        self.watch._read_delivery = self.read
        app = FastAPI()
        app.include_router(self.api.router, prefix=BASE)
        self.http = TestClient(app)

    def path(self, home, delivery_id):
        return home / "runtime" / "bot_live_delivery" / f"{delivery_id}.json"

    def read(self, home, delivery_id):
        path = self.path(home, delivery_id)
        return json.loads(path.read_text()) if path.is_file() else None

    def put(self, home, record, mtime=MTIME):
        path = self.path(home, record["delivery_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
        os.utime(path, (mtime, mtime))

    def get(self, delivery_id=D1, bot="alice", **params):
        if bot is not None:
            params["bot"] = bot
        return self.http.get(f"{BASE}/deliveries/{delivery_id}", params=params)

    def assertUnknown(self, response, delivery_id):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"delivery_id": delivery_id, "status": None})

    # ---- health ---------------------------------------------------------------------------------------------------
    def test_health_lists_bot_delivery_and_reports_0_12_0_api_9(self):
        body = self.http.get(f"{BASE}/health").json()
        self.assertEqual(body["version"], "0.12.0")
        self.assertEqual(body["api"], 9)
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you", "cards", "account_switch"])

    def test_the_manifest_and_plugin_yaml_say_0_12_0(self):
        self.assertEqual(json.loads((ROOT / "dashboard" / "manifest.json").read_text())["version"], "0.12.0")
        self.assertRegex((ROOT / "plugin.yaml").read_text(), r"(?m)^version: 0\.12\.0$")

    # ---- the owner ------------------------------------------------------------------------------------------------
    def test_the_owner_gets_the_status_from_to_and_the_record_files_mtime(self):
        self.put(self.scout, full_record(status="claimed"))
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"delivery_id": D1, "status": "claimed", "from": "alice", "to": "scout", "updated_at": MTIME})

    def test_a_receipt_in_the_root_home_says_to_default(self):
        self.put(self.root, full_record(delivery_id=D2, status="queued"))
        self.assertEqual(self.get(D2).json(), {"delivery_id": D2, "status": "queued", "from": "alice", "to": "default", "updated_at": MTIME})

    def test_every_status_is_passed_through_and_the_status_follows_the_file(self):
        for status in ("queued", "claimed", "settled", "failed", "cancelled", "ambiguous"):
            self.put(self.scout, full_record(status=status))
            self.assertEqual(self.get().json()["status"], status)

    # ---- who cannot tell what -------------------------------------------------------------------------------------
    def test_a_non_owner_and_an_unknown_id_get_the_same_body_shape_with_no_status(self):
        self.put(self.scout, full_record())
        stranger = self.get(bot="scout")
        self.assertUnknown(stranger, D1)
        unknown = self.get(D2)
        self.assertUnknown(unknown, D2)
        self.assertEqual(set(stranger.json()), set(unknown.json()))
        self.assertEqual(set(self.get().json()), KEYS, "only the owner's body carries from, to and updated_at")

    def test_a_prefix_of_the_owner_is_not_the_owner(self):
        self.put(self.scout, full_record(author="bot:alice2"))
        self.assertUnknown(self.get(bot="alice"), D1)
        self.put(self.scout, full_record(author="bot:ali"))
        self.assertUnknown(self.get(bot="alice"), D1)

    def test_a_record_without_an_owner_belongs_to_nobody(self):
        for author in (None, "", {"id": None}, {"id": "alice"}, {"id": "user:alice"}, [], "bot:alice"):
            record = full_record()
            record["author"] = author
            self.put(self.scout, record)
            self.assertUnknown(self.get(), D1)
        record = full_record()
        del record["author"]
        self.put(self.scout, record)
        self.assertUnknown(self.get(), D1)

    def test_a_status_we_do_not_know_is_answered_as_unknown(self):
        self.put(self.scout, full_record(status="canonical-ish"))
        self.assertUnknown(self.get(), D1)
        self.put(self.scout, full_record(status=None))
        self.assertUnknown(self.get(), D1)

    def test_a_bad_id_gets_no_status_and_never_reaches_the_reader(self):
        reads = []
        self.watch._read_delivery = lambda home, delivery_id: reads.append(delivery_id)
        for bad in ("short", "A" * 32, "g" * 32, "a" * 65, "a" * 31, "a" * 32 + "x", "a" * 32 + ".", "a" * 32 + "-0"):
            self.assertUnknown(self.get(bad), bad)
        self.assertEqual(reads, [], "a bad id is refused before any file is read")

    def test_a_bad_bot_gets_no_status_even_for_an_id_that_exists(self):
        self.put(self.scout, full_record(author="bot:Alice"))
        for bad in ("Alice", "ali ce", "a" * 65, "", "al/ice", "ali.ce"):
            self.assertUnknown(self.get(bot=bad), D1)

    def test_the_bot_query_is_required(self):
        self.put(self.scout, full_record())
        self.assertEqual(self.get(bot=None).status_code, 422)

    def test_a_second_call_and_a_removed_receipt_answer_the_same_way(self):
        self.put(self.scout, full_record())
        self.assertEqual(self.get().json(), self.get().json())
        self.path(self.scout, D1).unlink()
        self.assertUnknown(self.get(), D1)

    def test_a_reader_that_raises_or_an_unreadable_receipt_is_no_status_not_a_500(self):
        self.put(self.scout, full_record())

        def boom(home, delivery_id):
            raise OSError("mailbox unusable")

        self.watch._read_delivery = boom
        self.assertUnknown(self.get(), D1)
        self.watch._read_delivery = lambda home, delivery_id: None
        self.assertUnknown(self.get(), D1)
        self.watch._read_delivery = lambda home, delivery_id: ["not", "a", "dict"]
        self.assertUnknown(self.get(), D1)

    def test_a_receipt_whose_file_cannot_be_stat_ed_still_answers_with_a_null_updated_at(self):
        self.put(self.scout, full_record())
        self.watch._read_delivery = lambda home, delivery_id: full_record() if home == self.scout else None  # the file is not where the stat looks
        self.path(self.scout, D1).unlink()
        body = self.get().json()
        self.assertEqual((body["status"], body["from"], body["to"], body["updated_at"]), ("settled", "alice", "scout", None))

    # ---- what never leaves ----------------------------------------------------------------------------------------
    def test_the_response_never_holds_the_message_the_reply_a_principal_or_a_home_even_when_the_record_has_them(self):
        self.put(self.scout, full_record(extra_secret="X-LEAK"))
        for bot in ("alice", "scout"):  # the owner, and a stranger
            response = self.get(bot=bot)
            body = response.json()
            self.assertTrue(set(body) <= KEYS, body)
            for secret in SECRET_KEYS:
                self.assertNotIn(secret, body)
            for needle in ("SECRET TEXT", "SECRET REPLY", "p-1", "/secret/home", "target-session", "adm-1", "op-1", "X-LEAK", str(self.tmp)):
                self.assertNotIn(needle, response.text, needle)

    def test_a_record_with_an_author_that_is_not_a_plain_name_leaks_nothing(self):
        self.put(self.scout, full_record(author="bot:" + "x" * 80))
        self.assertUnknown(self.get(bot="x" * 64), D1)

    # ---- the route ------------------------------------------------------------------------------------------------
    def test_it_is_get_only_and_has_no_listing(self):
        self.put(self.scout, full_record())
        for method in ("post", "put", "delete", "patch"):
            self.assertEqual(getattr(self.http, method)(f"{BASE}/deliveries/{D1}", params={"bot": "alice"}).status_code, 405, method)
        self.assertIn(self.http.get(f"{BASE}/deliveries", params={"bot": "alice"}).status_code, (404, 405))
        self.assertEqual(self.http.get(f"{BASE}/deliveries/", params={"bot": "alice"}).status_code, 404)

    def test_it_does_not_change_the_receipt(self):
        self.put(self.scout, full_record())
        path = self.path(self.scout, D1)
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        self.get()
        self.get(bot="scout")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)


if __name__ == "__main__":
    unittest.main()
