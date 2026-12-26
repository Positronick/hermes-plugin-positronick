"""v0.3 "pins": plugin-owned chat pins (scope chat/saved) in the same sqlite file as ticket meta.

Everything here runs against a TEMP HERMES_HOME. ``pins.py`` is pure stdlib and delegates the
database location and schema to ``ticket_meta.py``, so both modules open the same
``<root home>/plugin-data/positronick/data.db``.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest

# register() applies the proxy runtime to the real Hermes modules of this process: these tests are about the plugin's own tools, so it stays off.
os.environ.setdefault("POSITRONICK_PROXY", "off")
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
PINS = ROOT / "pins.py"
TICKET_META = ROOT / "ticket_meta.py"


def load_module(name, path, reuse=True):
    if reuse and name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_pins():
    return load_module("positronick_pins", PINS)


def load_ticket_meta():
    return load_module("positronick_ticket_meta", TICKET_META)


def load_api():
    return load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")


def load_plugin():
    return load_module("positronick_plugin", ROOT / "__init__.py")


def pid(n):
    """A valid 26-character ULID-like id, unique per n."""
    return f"{n:026d}"


def pin_fields(**overrides):
    fields = {
        "scope": "chat",
        "bot": "scout",
        "chat": "sess-1",
        "message_uid": "m1",
        "role": "user",
        "snapshot": "hello",
        "snippet": "hello",
    }
    fields.update(overrides)
    return fields


class TempHome(unittest.TestCase):
    """A throwaway HERMES_HOME plus the env vars the tools read, restored afterwards."""

    ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD",
                "HERMES_PROFILE_NAME", "HERMES_PROFILE")

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in self.ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in self.ENV_KEYS[1:]:
            os.environ.pop(key, None)
        self.meta = load_ticket_meta()
        self.pins = load_pins()

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)


# ---------------------------------------------------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------------------------------------------------
class ValidationTest(TempHome):
    def test_pin_id_is_26_alphanumeric_characters(self):
        for good in (pid(1), "A" * 26, "0" * 26):
            self.assertEqual(self.pins.validate_pin_id(good), good)
        for bad in ("", "a" * 25, "a" * 27, "a" * 25 + "-", "a" * 25 + "_", None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_pin_id(bad)

    def test_scope_is_chat_or_saved(self):
        for good in ("chat", "saved"):
            self.assertEqual(self.pins.validate_scope(good), good)
        for bad in ("", "Chat", "pinned", None, 1):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_scope(bad)

    def test_bot_is_a_profile_name(self):
        for good in ("scout", "a", "a.b_c-1", "x" * 64):
            self.assertEqual(self.pins.validate_bot(good), good)
        for bad in ("", "a b", "a/b", "x" * 65, None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_bot(bad)

    def test_chat_is_a_session_id(self):
        for good in ("sess-1", "a", "a.b:c_d-1", "x" * 128):
            self.assertEqual(self.pins.validate_chat(good), good)
        for bad in ("", "a b", "a/b", "x" * 129, None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_chat(bad)

    def test_message_uid_is_1_to_128_characters(self):
        for good in ("m1", "x" * 128):
            self.assertEqual(self.pins.validate_message_uid(good), good)
        for bad in ("", "x" * 129, None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_message_uid(bad)

    def test_row_id_is_a_non_negative_integer_or_null(self):
        for good in (0, 1, 10 ** 9, None):
            self.assertEqual(self.pins.validate_row_id(good), good)
        for bad in (-1, 1.5, "3", True, False):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_row_id(bad)

    def test_role_is_user_or_assistant(self):
        for good in ("user", "assistant"):
            self.assertEqual(self.pins.validate_role(good), good)
        for bad in ("", "system", "User", None, 1):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_role(bad)

    def test_snapshot_over_4000_is_rejected_not_truncated(self):
        self.assertEqual(self.pins.validate_snapshot("x" * 4000), "x" * 4000)
        self.assertEqual(self.pins.validate_snapshot(""), "")
        with self.assertRaises(ValueError):
            self.pins.validate_snapshot("x" * 4001)
        with self.assertRaises(ValueError):
            self.pins.validate_snapshot(None)

    def test_snippet_is_at_most_300(self):
        self.assertEqual(self.pins.validate_snippet("x" * 300), "x" * 300)
        with self.assertRaises(ValueError):
            self.pins.validate_snippet("x" * 301)
        with self.assertRaises(ValueError):
            self.pins.validate_snippet(None)

    def test_msg_at_is_a_non_negative_integer_or_null(self):
        for good in (0, 1700000000000, None):
            self.assertEqual(self.pins.validate_msg_at(good), good)
        for bad in (-1, 1.5, "3", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.pins.validate_msg_at(bad)

    def test_note_is_at_most_1000_or_null(self):
        self.assertEqual(self.pins.validate_note("x" * 1000), "x" * 1000)
        self.assertIsNone(self.pins.validate_note(None))
        with self.assertRaises(ValueError):
            self.pins.validate_note("x" * 1001)
        with self.assertRaises(ValueError):
            self.pins.validate_note(3)

    def test_unknown_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            self.pins.put_pin(pid(1), {**pin_fields(), "bogus": 1})
        with self.assertRaises(ValueError):
            self.pins.put_pin(pid(1), {**pin_fields(), "Scope": "chat"})

    def test_a_create_needs_every_required_field(self):
        for key in ("scope", "bot", "chat", "message_uid", "role", "snapshot", "snippet"):
            fields = pin_fields()
            fields.pop(key)
            with self.assertRaises(ValueError, msg=key):
                self.pins.put_pin(pid(1), fields)


# ---------------------------------------------------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------------------------------------------------
class StorageTest(TempHome):
    def test_create_and_read_round_trip(self):
        pin = self.pins.put_pin(pid(1), pin_fields(row_id=3, msg_at=1700000000000, note="n"))
        self.assertEqual(pin["id"], pid(1))
        self.assertEqual(pin["scope"], "chat")
        self.assertEqual(pin["bot"], "scout")
        self.assertEqual(pin["chat"], "sess-1")
        self.assertEqual(pin["message_uid"], "m1")
        self.assertEqual(pin["row_id"], 3)
        self.assertEqual(pin["role"], "user")
        self.assertEqual(pin["snapshot"], "hello")
        self.assertEqual(pin["snippet"], "hello")
        self.assertEqual(pin["msg_at"], 1700000000000)
        self.assertEqual(pin["note"], "n")
        self.assertIsInstance(pin["created_at"], int)
        self.assertEqual(pin["created_at"], pin["updated_at"])
        self.assertIsNone(pin["deleted_at"])
        self.assertEqual(pin["seq"], 1)
        self.assertIsNone(pin["updated_by"])
        listed = self.pins.list_pins(chat="sess-1")
        self.assertEqual(listed["pins"], [pin])
        self.assertEqual(listed["seq"], 1)

    def test_immutable_fields_are_rejected_on_update(self):
        pin = self.pins.put_pin(pid(1), pin_fields())
        for key, value in (("scope", "saved"), ("bot", "other"), ("chat", "sess-2"),
                           ("message_uid", "m2"), ("role", "assistant")):
            with self.assertRaises(ValueError, msg=key):
                self.pins.put_pin(pid(1), {key: value}, if_updated_at=pin["updated_at"])
        # the failed attempts changed nothing
        self.assertEqual(self.pins.list_pins(chat="sess-1")["pins"][0], pin)

    # WHY: a client that edits a note naturally sends the whole pin back. Rejecting scope/chat/... that did not change would make
    # every full-object update a 400; only an actual change of an immutable field is refused.
    def test_an_update_may_repeat_the_immutable_fields_unchanged(self):
        pin = self.pins.put_pin(pid(1), pin_fields())
        again = self.pins.put_pin(pid(1), pin_fields(note="why it matters"), if_updated_at=pin["updated_at"])
        self.assertEqual(again["note"], "why it matters")
        self.assertEqual((again["scope"], again["chat"], again["message_uid"]), ("chat", "sess-1", "m1"))

    def test_a_stale_if_updated_at_is_a_conflict_with_the_current_row(self):
        pin = self.pins.put_pin(pid(1), pin_fields())
        with self.assertRaises(self.pins.ConflictError) as caught:
            self.pins.put_pin(pid(1), {"note": "x"}, if_updated_at=pin["updated_at"] - 1)
        self.assertEqual(caught.exception.current["id"], pid(1))
        self.assertIsNone(caught.exception.current["note"])
        # the matching value succeeds
        updated = self.pins.put_pin(pid(1), {"note": "x"}, if_updated_at=pin["updated_at"])
        self.assertEqual(updated["note"], "x")

    def test_a_blind_overwrite_of_an_existing_id_is_refused(self):
        self.pins.put_pin(pid(1), pin_fields())
        with self.assertRaises(self.pins.ConflictError) as caught:
            self.pins.put_pin(pid(1), {"note": "x"})
        self.assertIn("if_updated_at", str(caught.exception))

    def test_only_one_of_several_concurrent_writers_with_the_same_precondition_wins(self):
        for round_number in range(15):
            pin_id = pid(round_number + 1)
            first = self.pins.put_pin(pin_id, pin_fields(message_uid=f"m{round_number}"))
            writers = 8
            barrier = threading.Barrier(writers)
            outcomes = []

            def write(note):
                barrier.wait()
                try:
                    self.pins.put_pin(pin_id, {"note": note}, if_updated_at=first["updated_at"])
                    outcomes.append("won")
                except self.pins.ConflictError:
                    outcomes.append("conflict")

            threads = [threading.Thread(target=write, args=(f"n{i}",)) for i in range(writers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(outcomes.count("won"), 1, f"round {round_number}: {outcomes}")
            self.assertEqual(outcomes.count("conflict"), writers - 1)

    def test_seq_is_strictly_monotonic_and_never_reused_across_deletes(self):
        a = self.pins.put_pin(pid(1), pin_fields(message_uid="m1"))
        b = self.pins.put_pin(pid(2), pin_fields(message_uid="m2"))
        self.assertEqual(b["seq"], a["seq"] + 1)
        c = self.pins.put_pin(pid(1), {"note": "x"}, if_updated_at=a["updated_at"])
        self.assertEqual(c["seq"], b["seq"] + 1)
        d = self.pins.delete_pin(pid(2))
        self.assertEqual(d["seq"], c["seq"] + 1)
        e = self.pins.put_pin(pid(3), pin_fields(message_uid="m3"))
        self.assertEqual(e["seq"], d["seq"] + 1)
        seqs = [row["seq"] for row in self.pins.export_pins()["pins"]]
        self.assertEqual(seqs, sorted(set(seqs)))

    def test_since_returns_changes_and_tombstones_in_order(self):
        a = self.pins.put_pin(pid(1), pin_fields(message_uid="m1"))
        b = self.pins.put_pin(pid(2), pin_fields(message_uid="m2"))
        d = self.pins.delete_pin(pid(1))
        result = self.pins.list_pins(chat="sess-1", since=a["seq"])
        self.assertEqual([row["id"] for row in result["pins"]], [pid(2), pid(1)])
        self.assertIsNotNone(result["pins"][1]["deleted_at"])
        self.assertEqual(result["seq"], d["seq"])
        # without since, only live pins unless include_deleted is passed
        live = self.pins.list_pins(chat="sess-1", include_deleted=False)
        self.assertEqual([row["id"] for row in live["pins"]], [pid(2)])
        everything = self.pins.list_pins(chat="sess-1", include_deleted=True)
        self.assertEqual([row["id"] for row in everything["pins"]], [pid(2), pid(1)])

    def test_a_tombstone_cannot_be_revived_and_double_delete_is_idempotent(self):
        self.pins.put_pin(pid(1), pin_fields())
        first = self.pins.delete_pin(pid(1))
        second = self.pins.delete_pin(pid(1))
        self.assertEqual(second, first)  # no seq bump
        with self.assertRaises(self.pins.ConflictError):
            self.pins.put_pin(pid(1), {"note": "x"}, if_updated_at=first["updated_at"])

    def test_deleting_an_unknown_id_is_a_value_error(self):
        with self.assertRaises(ValueError) as caught:
            self.pins.delete_pin(pid(9))
        self.assertIn("not found", str(caught.exception))

    def test_a_duplicate_live_pin_of_the_same_message_is_a_conflict(self):
        existing = self.pins.put_pin(pid(1), pin_fields())
        with self.assertRaises(self.pins.ConflictError) as caught:
            self.pins.put_pin(pid(2), pin_fields())
        self.assertEqual(caught.exception.current["id"], existing["id"])

    def test_unpin_then_repin_the_same_message_with_a_new_id_works(self):
        self.pins.put_pin(pid(1), pin_fields())
        self.pins.delete_pin(pid(1))
        again = self.pins.put_pin(pid(2), pin_fields())
        self.assertEqual(again["id"], pid(2))
        self.assertIsNone(again["deleted_at"])

    def test_updated_at_strictly_increases_even_within_one_millisecond(self):
        original = self.pins._now_ms
        self.pins._now_ms = lambda: 1000
        try:
            a = self.pins.put_pin(pid(1), pin_fields())
            self.assertEqual(a["updated_at"], 1000)
            b = self.pins.put_pin(pid(1), {"note": "x"}, if_updated_at=a["updated_at"])
            self.assertEqual(b["updated_at"], 1001)
            c = self.pins.put_pin(pid(1), {"note": "y"}, if_updated_at=b["updated_at"])
            self.assertEqual(c["updated_at"], 1002)
            d = self.pins.delete_pin(pid(1))
            self.assertEqual(d["updated_at"], 1003)
        finally:
            self.pins._now_ms = original

    def test_keep_flag_round_trip(self):
        self.assertIsNone(self.pins.get_keep("sess-1"))
        self.pins.set_keep("sess-1", True)
        self.assertIs(self.pins.get_keep("sess-1"), True)
        self.pins.set_keep("sess-1", False)
        self.assertIs(self.pins.get_keep("sess-1"), False)
        self.assertEqual(self.pins.export_pins()["keep"][0]["chat"], "sess-1")

    # WHY: clients ask for "everything after seq N". If a purge removed the newest tombstone, the next change would reuse its number
    # and a client that had already seen it would never fetch the new pin.
    def test_purging_the_newest_tombstone_does_not_let_seq_go_backwards(self):
        self.pins.put_pin(pid(1), pin_fields(message_uid="m1"))
        gone = self.pins.delete_pin(pid(1))
        top = gone["seq"]
        self.assertEqual(self.pins.purge_tombstones(gone["deleted_at"] + 1), {"deleted": 1})
        self.assertEqual(self.pins.list_pins()["seq"], top)
        fresh = self.pins.put_pin(pid(2), pin_fields(message_uid="m2"))
        self.assertEqual(fresh["seq"], top + 1)
        self.assertEqual([p["id"] for p in self.pins.list_pins(since=top)["pins"]], [pid(2)])

    def test_purge_tombstones_never_touches_live_pins(self):
        self.pins.put_pin(pid(1), pin_fields(message_uid="m1"))
        self.pins.put_pin(pid(2), pin_fields(message_uid="m2"))
        deleted = self.pins.delete_pin(pid(1))
        self.assertEqual(self.pins.purge_tombstones(deleted["deleted_at"] + 1), {"deleted": 1})
        self.assertEqual([row["id"] for row in self.pins.list_pins(chat="sess-1")["pins"]], [pid(2)])


# ---------------------------------------------------------------------------------------------------------------------
# schema / migration
# ---------------------------------------------------------------------------------------------------------------------
class MigrationTest(TempHome):
    def test_a_v1_database_upgrades_in_place_and_keeps_ticket_meta_rows(self):
        # Build a v1 database by hand: ticket_meta only, schema_version = 1.
        path = self.meta.db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(
                """
                CREATE TABLE ticket_meta (
                    board      TEXT    NOT NULL,
                    task_id    TEXT    NOT NULL,
                    size       TEXT,
                    due        TEXT,
                    milestone  INTEGER,
                    updated_at INTEGER NOT NULL,
                    updated_by TEXT,
                    PRIMARY KEY (board, task_id)
                );
                CREATE TABLE schema_version (v INTEGER NOT NULL);
                INSERT INTO schema_version (v) VALUES (1);
                INSERT INTO ticket_meta (board, task_id, size, due, milestone, updated_at, updated_by)
                VALUES ('scout', 't1', 'M', '2026-05-01', 1, 123, 'bot');
                """
            )
            conn.commit()
        # Opening through either module upgrades to v2 and keeps the row.
        self.pins.init_db()
        with closing(sqlite3.connect(path)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("pins", tables)
            self.assertIn("pin_keep", tables)
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT size FROM ticket_meta WHERE task_id = 't1'").fetchone()[0], "M")
        self.assertEqual(self.meta.get_items("scout")["t1"]["size"], "M")
        self.pins.put_pin(pid(1), pin_fields())
        self.assertEqual(self.pins.list_pins(chat="sess-1")["pins"][0]["id"], pid(1))


# ---------------------------------------------------------------------------------------------------------------------
# REST routes
# ---------------------------------------------------------------------------------------------------------------------
class RoutesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.api = load_api()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick"

    def put(self, pin_id, body):
        return self.http.put(f"{self.base}/pins/{pin_id}", json=body)

    def test_health_reports_api_9_and_the_features(self):
        body = self.http.get(f"{self.base}/health").json()
        self.assertEqual(body["plugin"], "positronick")
        self.assertEqual(body["api"], 9)
        self.assertEqual(body["version"], "0.12.0")
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you", "cards", "account_switch"])

    def test_put_and_get_round_trip(self):
        response = self.put(pid(1), pin_fields(row_id=2, note="n"))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["pin"]["id"], pid(1))
        self.assertEqual(body["pin"]["updated_by"], "app")
        listed = self.http.get(f"{self.base}/pins", params={"chat": "sess-1"}).json()
        self.assertEqual([row["id"] for row in listed["pins"]], [pid(1)])
        self.assertEqual(listed["seq"], 1)

    def test_a_stale_if_updated_at_is_a_409_with_the_current_pin(self):
        first = self.put(pid(1), pin_fields()).json()["pin"]
        response = self.put(pid(1), {"note": "x", "if_updated_at": first["updated_at"] - 1})
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertIn("error", body)
        self.assertEqual(body["current"]["id"], pid(1))
        ok = self.put(pid(1), {"note": "x", "if_updated_at": first["updated_at"]})
        self.assertEqual(ok.status_code, 200)

    def test_bad_input_is_a_400(self):
        self.assertEqual(self.put("short", pin_fields()).status_code, 400)
        self.assertEqual(self.put(pid(1), {**pin_fields(), "scope": "other"}).status_code, 400)
        self.assertEqual(self.put(pid(1), {**pin_fields(), "snapshot": "x" * 4001}).status_code, 400)
        self.assertEqual(self.put(pid(1), {**pin_fields(), "bogus": 1}).status_code, 400)
        self.assertEqual(self.http.get(f"{self.base}/pins", params={"since": -1}).status_code, 400)

    def test_delete_unknown_is_404_and_stale_is_409(self):
        self.assertEqual(self.http.delete(f"{self.base}/pins/{pid(9)}").status_code, 404)
        first = self.put(pid(1), pin_fields()).json()["pin"]
        stale = self.http.delete(f"{self.base}/pins/{pid(1)}",
                                 params={"if_updated_at": first["updated_at"] - 1})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["current"]["id"], pid(1))
        ok = self.http.delete(f"{self.base}/pins/{pid(1)}",
                              params={"if_updated_at": first["updated_at"]})
        self.assertEqual(ok.status_code, 200)
        self.assertIsNotNone(ok.json()["pin"]["deleted_at"])

    def test_export_returns_every_row_and_is_not_swallowed_by_the_item_route(self):
        self.put(pid(1), pin_fields(message_uid="m1"))
        self.put(pid(2), pin_fields(message_uid="m2"))
        self.http.delete(f"{self.base}/pins/{pid(1)}")
        response = self.http.get(f"{self.base}/pins/export")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual({row["id"] for row in body["pins"]}, {pid(1), pid(2)})
        self.assertIn("keep", body)
        self.assertEqual(body["seq"], 3)

    def test_bot_filter(self):
        self.put(pid(1), pin_fields(message_uid="m1", bot="scout"))
        self.put(pid(2), pin_fields(message_uid="m2", bot="other"))
        rows = self.http.get(f"{self.base}/pins", params={"bot": "scout"}).json()["pins"]
        self.assertEqual([row["id"] for row in rows], [pid(1)])

    def test_pin_keep_round_trip(self):
        self.assertEqual(self.http.get(f"{self.base}/pin-keep/sess-1").json(), {"set_by_us": None})
        response = self.http.put(f"{self.base}/pin-keep/sess-1", json={"set_by_us": True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(self.http.get(f"{self.base}/pin-keep/sess-1").json(), {"set_by_us": True})
        self.assertEqual(self.http.put(f"{self.base}/pin-keep/sess-1", json={}).status_code, 400)


# ---------------------------------------------------------------------------------------------------------------------
# bot tool
# ---------------------------------------------------------------------------------------------------------------------
class FakeCtx:
    def __init__(self, dispatch=None):
        self.tools = {}
        self.sections = []
        self.dispatched = []
        self._dispatch = dispatch

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def register_system_prompt_section(self, id, content, **kwargs):
        self.sections.append({"id": id, "content": content, **kwargs})

    def dispatch_tool(self, name, args, **kwargs):
        self.dispatched.append((name, args))
        if self._dispatch is not None:
            return self._dispatch(name, args)
        return json.dumps({"task": {"id": args.get("task_id")}})


class ToolsTest(TempHome):
    def setUp(self):
        super().setUp()
        self.plugin = load_plugin()
        self.ctx = FakeCtx()
        self.plugin.register(self.ctx)

    def call(self, name, args):
        return json.loads(self.ctx.tools[name]["handler"](args))

    def test_pins_list_is_registered_in_the_positronick_toolset(self):
        self.assertIn("pins_list", self.ctx.tools)
        entry = self.ctx.tools["pins_list"]
        self.assertEqual(entry["toolset"], "positronick")
        self.assertEqual(entry["schema"]["parameters"]["type"], "object")

    def test_pins_list_hides_the_snapshot_and_respects_filters(self):
        self.pins.put_pin(pid(1), pin_fields(message_uid="m1", bot="scout", snapshot="secret body"))
        self.pins.put_pin(pid(2), pin_fields(message_uid="m2", bot="other", chat="sess-2"))
        self.pins.put_pin(pid(3), pin_fields(message_uid="m3", bot="scout", chat="sess-2"))
        self.pins.delete_pin(pid(3))
        body = self.call("pins_list", {})
        self.assertTrue(body["ok"])
        self.assertEqual([row["id"] for row in body["pins"]], [pid(2), pid(1)])
        for row in body["pins"]:
            self.assertNotIn("snapshot", row)
            self.assertEqual(set(row), {"id", "scope", "bot", "chat", "role", "snippet", "note", "msg_at"})
        only_scout = self.call("pins_list", {"bot": "scout"})
        self.assertEqual([row["id"] for row in only_scout["pins"]], [pid(1)])
        only_chat = self.call("pins_list", {"chat": "sess-2"})
        self.assertEqual([row["id"] for row in only_chat["pins"]], [pid(2)])

    def test_pins_list_caps_at_50_newest_first(self):
        for n in range(1, 56):
            self.pins.put_pin(pid(n), pin_fields(message_uid=f"m{n}"))
        body = self.call("pins_list", {})
        self.assertEqual(len(body["pins"]), 50)
        self.assertEqual(body["pins"][0]["id"], pid(55))
        self.assertEqual(body["pins"][-1]["id"], pid(6))


if __name__ == "__main__":
    unittest.main()
