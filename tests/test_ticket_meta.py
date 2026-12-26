"""v0.2 "ticket meta": plugin-owned size / due / milestone per kanban ticket.

Everything here runs against a TEMP HERMES_HOME. The storage module is pure stdlib sqlite3 and
resolves the Hermes ROOT home (not the active profile's home) on every call, so a tool running in
profile `scout` writes the same file the dashboard reads.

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
import subprocess
import sys
import tempfile
import unittest

# register() applies the proxy runtime to the real Hermes modules of this process: these tests are about the plugin's own tools, so it stays off.
os.environ.setdefault("POSITRONICK_PROXY", "off")
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
TICKET_META = ROOT / "ticket_meta.py"


def load_module(name, path, reuse=True):
    if reuse and name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_ticket_meta():
    return load_module("positronick_ticket_meta", TICKET_META)


def load_api():
    return load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")


def load_plugin():
    return load_module("positronick_plugin", ROOT / "__init__.py")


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
    def test_size_is_case_insensitive_and_stored_upper(self):
        for raw, stored in (("s", "S"), ("M", "M"), ("l", "L"), ("xl", "XL"), ("XL", "XL")):
            self.assertEqual(self.meta.validate_size(raw), stored)
        self.assertEqual(self.meta.validate_size(""), "")
        self.assertIsNone(self.meta.validate_size(None))
        for bad in ("XXL", "small", "1", " S", "S "):
            with self.assertRaises(ValueError, msg=bad):
                self.meta.validate_size(bad)

    def test_due_is_a_real_calendar_date_in_range(self):
        for good in ("2000-01-01", "2026-02-28", "2100-12-31", "2024-02-29"):
            self.assertEqual(self.meta.validate_due(good), good)
        self.assertEqual(self.meta.validate_due(""), "")
        self.assertIsNone(self.meta.validate_due(None))
        for bad in ("1999-12-31", "2101-01-01", "2026-02-30", "2026-2-3", "2026-13-01",
                    "2026-00-10", "26-01-01", "2026/01/01", "tomorrow"):
            with self.assertRaises(ValueError, msg=bad):
                self.meta.validate_due(bad)

    def test_milestone_is_boolean_or_zero_one(self):
        for raw, stored in ((True, True), (False, False), (1, True), (0, False)):
            self.assertEqual(self.meta.validate_milestone(raw), stored)
        self.assertIsNone(self.meta.validate_milestone(None))
        for bad in (2, -1, "true", "1", 1.0, []):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.meta.validate_milestone(bad)

    def test_board_is_a_lowercase_slug(self):
        for good in ("scout", "a", "a-b_c", "0", "x" * 64):
            self.assertEqual(self.meta.validate_board(good), good)
        for bad in ("Scout", "-a", "_a", "a b", "", "a" * 65, "a/b", None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.meta.validate_board(bad)

    def test_task_id_shape(self):
        for good in ("abc", "A.b_c-1", "0", "x" * 64):
            self.assertEqual(self.meta.validate_task_id(good), good)
        for bad in ("", "a b", "a/b", "a" * 65, None, 7):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.meta.validate_task_id(bad)

    def test_unknown_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            self.meta.normalize_updates({"size": "S", "bogus": 1})
        with self.assertRaises(ValueError):
            self.meta.normalize_updates({"Size": "S"})

    def test_tri_state_normalization(self):
        self.assertEqual(self.meta.normalize_updates({"size": None}), {"size": None})
        self.assertEqual(self.meta.normalize_updates({"size": ""}), {"size": ""})
        self.assertEqual(self.meta.normalize_updates({"size": "m"}), {"size": "M"})
        self.assertEqual(self.meta.normalize_updates({"milestone": False}), {"milestone": 0})
        self.assertEqual(self.meta.normalize_updates({"milestone": True}), {"milestone": 1})
        self.assertEqual(self.meta.normalize_updates({"milestone": None}), {"milestone": None})
        self.assertEqual(self.meta.normalize_updates({"due": "2026-05-01"}), {"due": "2026-05-01"})


# ---------------------------------------------------------------------------------------------------------------------
# storage location: the ROOT home, never the active profile's home
# ---------------------------------------------------------------------------------------------------------------------
class RootHomeTest(TempHome):
    def test_a_plain_home_is_the_root(self):
        self.assertEqual(self.meta.db_path(), pathlib.Path(self.home) / "plugin-data" / "positronick" / "data.db")

    def test_a_profile_home_resolves_to_its_root(self):
        profile = pathlib.Path(self.home) / "profiles" / "scout"
        profile.mkdir(parents=True)
        os.environ["HERMES_HOME"] = str(profile)
        self.assertEqual(self.meta.db_path(), pathlib.Path(self.home) / "plugin-data" / "positronick" / "data.db")

    def test_a_write_from_a_profile_lands_in_the_root_file(self):
        profile = pathlib.Path(self.home) / "profiles" / "scout"
        profile.mkdir(parents=True)
        os.environ["HERMES_HOME"] = str(profile)
        self.meta.put_item("scout", "t1", {"size": "S"}, updated_by="bot")
        self.assertTrue((pathlib.Path(self.home) / "plugin-data" / "positronick" / "data.db").exists())
        self.assertFalse((profile / "plugin-data").exists())


# ---------------------------------------------------------------------------------------------------------------------
# two processes, one WAL file
# ---------------------------------------------------------------------------------------------------------------------
class MultiProcessTest(TempHome):
    def _writer(self, task_id):
        code = (
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('positronick_ticket_meta', {str(TICKET_META)!r})\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(m)\n"
            f"m.put_item('shared', {task_id!r}, {{'size': 'M'}}, updated_by='proc')\n"
        )
        env = os.environ.copy()
        env["HERMES_HOME"] = self.home
        return subprocess.Popen([sys.executable, "-c", code], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_two_processes_write_different_rows_of_one_wal_file(self):
        procs = [self._writer("t1"), self._writer("t2")]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err.decode())
        items = self.meta.get_items("shared")
        self.assertEqual(sorted(items), ["t1", "t2"])
        self.assertEqual(items["t1"]["size"], "M")
        self.assertEqual(items["t2"]["size"], "M")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")


# ---------------------------------------------------------------------------------------------------------------------
# REST routes
# ---------------------------------------------------------------------------------------------------------------------
class CompareAndSetTest(TempHome):
    """if_updated_at is a compare-and-set: of several writers holding the same stale value, exactly one wins."""

    def test_only_one_of_several_concurrent_writers_with_the_same_precondition_wins(self):
        import threading

        for round_number in range(15):
            task = f"t{round_number}"
            first = self.meta.put_item("demo", task, {"size": "S"})
            writers = 8
            barrier = threading.Barrier(writers)
            outcomes = []

            def write(size):
                barrier.wait()
                try:
                    self.meta.put_item("demo", task, {"size": size}, if_updated_at=first["updated_at"])
                    outcomes.append("won")
                except self.meta.ConflictError:
                    outcomes.append("conflict")

            threads = [threading.Thread(target=write, args=("ML"[i % 2],)) for i in range(writers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(outcomes.count("won"), 1, f"round {round_number}: {outcomes}")
            self.assertEqual(outcomes.count("conflict"), writers - 1)


class RoutesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.api = load_api()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick"

    def put(self, board, task_id, body):
        return self.http.put(f"{self.base}/ticket-meta/{board}/{task_id}", json=body)

    def test_health_reports_api_9_and_the_features(self):
        body = self.http.get(f"{self.base}/health").json()
        self.assertEqual(body["plugin"], "positronick")
        self.assertEqual(body["api"], 9)
        self.assertEqual(body["version"], "0.12.0")
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you", "cards", "account_switch"])

    def test_get_is_empty_before_anything_is_set(self):
        response = self.http.get(f"{self.base}/ticket-meta", params={"board": "scout"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"items": {}})

    def test_put_sets_and_get_returns_the_item(self):
        response = self.put("scout", "t1", {"size": "m", "due": "2026-05-01", "milestone": True})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["item"]["size"], "M")
        self.assertEqual(body["item"]["due"], "2026-05-01")
        self.assertIs(body["item"]["milestone"], True)
        self.assertEqual(body["item"]["updated_by"], "app")
        self.assertIsInstance(body["item"]["updated_at"], int)
        items = self.http.get(f"{self.base}/ticket-meta", params={"board": "scout"}).json()["items"]
        self.assertEqual(items["t1"]["size"], "M")

    def test_null_clears_to_no_plugin_value_and_empty_string_is_explicit_none(self):
        self.put("scout", "t1", {"size": "S", "due": "2026-05-01", "milestone": True})
        body = self.put("scout", "t1", {"size": None, "due": None, "milestone": None}).json()
        self.assertIsNone(body["item"]["size"])
        self.assertIsNone(body["item"]["due"])
        self.assertIsNone(body["item"]["milestone"])
        body = self.put("scout", "t1", {"size": "", "due": "", "milestone": False}).json()
        self.assertEqual(body["item"]["size"], "")
        self.assertEqual(body["item"]["due"], "")
        self.assertIs(body["item"]["milestone"], False)

    def test_a_partial_update_keeps_the_other_fields(self):
        self.put("scout", "t1", {"size": "L", "due": "2026-05-01", "milestone": True})
        body = self.put("scout", "t1", {"size": "XL"}).json()
        self.assertEqual(body["item"]["size"], "XL")
        self.assertEqual(body["item"]["due"], "2026-05-01")
        self.assertIs(body["item"]["milestone"], True)

    def test_a_stale_if_updated_at_is_a_409_with_the_current_item(self):
        first = self.put("scout", "t1", {"size": "S"}).json()["item"]
        response = self.put("scout", "t1", {"size": "M", "if_updated_at": first["updated_at"] - 1})
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertIn("error", body)
        self.assertEqual(body["current"]["size"], "S")
        # the matching value succeeds
        ok = self.put("scout", "t1", {"size": "M", "if_updated_at": first["updated_at"]})
        self.assertEqual(ok.status_code, 200)

    def test_if_updated_at_for_a_missing_row_is_a_409(self):
        response = self.put("scout", "nope", {"size": "S", "if_updated_at": 123})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.json()["ok"])
        # null means "no precondition"
        self.assertEqual(self.put("scout", "nope", {"size": "S", "if_updated_at": None}).status_code, 200)

    def test_export_returns_every_row_and_is_not_swallowed_by_the_item_route(self):
        self.put("scout", "t1", {"size": "S"})
        self.put("other", "t2", {"due": "2026-06-01"})
        response = self.http.get(f"{self.base}/ticket-meta/export")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsInstance(body["items"], list)
        self.assertEqual({(i["board"], i["task_id"]) for i in body["items"]}, {("scout", "t1"), ("other", "t2")})
        only = self.http.get(f"{self.base}/ticket-meta/export", params={"board": "scout"}).json()["items"]
        self.assertEqual([i["task_id"] for i in only], ["t1"])

    def test_ids_filter_and_the_500_cap(self):
        self.put("scout", "t1", {"size": "S"})
        self.put("scout", "t2", {"size": "M"})
        items = self.http.get(f"{self.base}/ticket-meta", params={"board": "scout", "ids": "t2"}).json()["items"]
        self.assertEqual(list(items), ["t2"])
        too_many = ",".join(f"t{i}" for i in range(501))
        self.assertEqual(self.http.get(f"{self.base}/ticket-meta",
                                       params={"board": "scout", "ids": too_many}).status_code, 400)

    def test_prune_dry_run_is_the_default_and_deletes_only_when_asked(self):
        for tid in ("t1", "t2", "t3"):
            self.put("scout", tid, {"size": "S"})
        dry = self.http.post(f"{self.base}/ticket-meta/prune",
                             json={"board": "scout", "live_ids": ["t1"]}).json()
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["would_delete"], ["t2", "t3"])
        self.assertEqual(len(self.meta.get_items("scout")), 3)
        real = self.http.post(f"{self.base}/ticket-meta/prune",
                              json={"board": "scout", "live_ids": ["t1"], "dry_run": False}).json()
        self.assertFalse(real["dry_run"])
        self.assertEqual(real["deleted"], ["t2", "t3"])
        self.assertEqual(list(self.meta.get_items("scout")), ["t1"])

    def test_prune_refuses_an_empty_live_list_unless_allowed(self):
        self.put("scout", "t1", {"size": "S"})
        response = self.http.post(f"{self.base}/ticket-meta/prune", json={"board": "scout", "live_ids": []})
        self.assertEqual(response.status_code, 400)
        self.assertIn("allow_empty", response.json()["error"])
        allowed = self.http.post(f"{self.base}/ticket-meta/prune",
                                 json={"board": "scout", "live_ids": [], "allow_empty": True}).json()
        self.assertEqual(allowed["would_delete"], ["t1"])

    def test_invalid_input_is_a_plain_400(self):
        self.assertEqual(self.http.get(f"{self.base}/ticket-meta").status_code, 400)
        self.assertEqual(self.http.get(f"{self.base}/ticket-meta", params={"board": "Scout"}).status_code, 400)
        self.assertEqual(self.put("scout", "t1", {"size": "XXL"}).status_code, 400)
        self.assertEqual(self.put("scout", "t1", {"due": "2026-02-30"}).status_code, 400)
        self.assertEqual(self.put("scout", "t1", {"milestone": 2}).status_code, 400)
        self.assertEqual(self.put("scout", "t1", {"bogus": 1}).status_code, 400)
        self.assertEqual(self.put("Scout", "t1", {"size": "S"}).status_code, 400)
        self.assertEqual(self.put("scout", "bad id", {"size": "S"}).status_code, 400)
        self.assertEqual(self.http.post(f"{self.base}/ticket-meta/prune",
                                        json={"board": "scout", "live_ids": ["bad id"]}).status_code, 400)
        self.assertEqual(self.http.post(f"{self.base}/ticket-meta/prune",
                                        json={"live_ids": ["t1"]}).status_code, 400)


# ---------------------------------------------------------------------------------------------------------------------
# bot tools + register()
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

    def test_register_registers_the_seven_tools_and_the_prompt_sections(self):
        self.assertEqual(sorted(self.ctx.tools), ["pins_list", "positronick_card", "positronick_card_close", "positronick_cards", "propose_plan",
                                                  "ticket_meta_get", "ticket_meta_set"])
        for entry in self.ctx.tools.values():
            self.assertEqual(entry["toolset"], "positronick")
            self.assertEqual(entry["schema"]["parameters"]["type"], "object")
        self.assertEqual([entry["id"] for entry in self.ctx.sections], ["positronick-ticket-meta", "positronick-render", "positronick-cards"])
        section = self.ctx.sections[0]
        self.assertEqual(section["id"], "positronick-ticket-meta")
        self.assertEqual(section["max_chars"], 1200)
        self.assertLess(len(section["content"]), 700)
        for word in ("S", "M", "L", "XL", "ticket_meta_set", "due"):
            self.assertIn(word, section["content"])

    def test_get_uses_the_kanban_env_defaults(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        self.meta.put_item("scout", "t1", {"size": "S"}, updated_by="bot")
        body = self.call("ticket_meta_get", {})
        self.assertTrue(body["ok"])
        self.assertEqual(body["item"]["size"], "S")

    def test_get_without_a_task_id_is_a_json_error(self):
        body = self.call("ticket_meta_get", {})
        self.assertFalse(body["ok"])
        self.assertIn("task", body["error"].lower())

    def test_set_records_the_profile_name_as_updated_by(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        os.environ["HERMES_PROFILE_NAME"] = "scout"
        body = self.call("ticket_meta_set", {"size": "L"})
        self.assertTrue(body["ok"])
        self.assertEqual(body["item"]["updated_by"], "scout")
        self.assertEqual(self.ctx.dispatched, [], "the env task needs no kanban_show check")

    def test_set_falls_back_to_hermes_profile_then_bot(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        os.environ["HERMES_PROFILE"] = "other"
        self.assertEqual(self.call("ticket_meta_set", {"size": "S"})["item"]["updated_by"], "other")
        os.environ.pop("HERMES_PROFILE")
        # No env at all: the plain home is the default profile.
        self.assertEqual(self.call("ticket_meta_set", {"size": "M"})["item"]["updated_by"], "default")

    # Found in the dev rehearsal: a chat session on the attached gateway has no HERMES_PROFILE* env, so every value read "bot".
    # The session's own Hermes home names its profile (<root>/profiles/<name>).
    def test_set_names_the_profile_from_its_home_when_the_env_does_not(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        root = self.home
        os.environ["HERMES_HOME"] = os.path.join(root, "profiles", "scout")
        os.makedirs(os.environ["HERMES_HOME"], exist_ok=True)
        body = self.call("ticket_meta_set", {"size": "XL"})
        self.assertEqual(body["item"]["updated_by"], "scout")
        # ... and it is still the ROOT file (the same row the dashboard reads).
        self.assertTrue(os.path.exists(os.path.join(root, "plugin-data", "positronick", "data.db")))

    def test_set_for_another_ticket_checks_kanban_first(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        body = self.call("ticket_meta_set", {"task_id": "t2", "size": "S"})
        self.assertTrue(body["ok"])
        self.assertEqual(self.ctx.dispatched, [("kanban_show", {"task_id": "t2", "board": "scout"})])

    def test_set_for_another_ticket_refuses_when_kanban_errors(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        self.ctx._dispatch = lambda name, args: json.dumps({"error": "kanban_show: task t2 not found"})
        body = self.call("ticket_meta_set", {"task_id": "t2", "size": "S"})
        self.assertFalse(body["ok"])
        self.assertIn("not found", body["error"])
        self.assertEqual(self.meta.get_items("scout"), {})

    def test_set_only_changes_what_is_passed_and_can_clear(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        self.call("ticket_meta_set", {"size": "S", "due": "2026-05-01", "milestone": True})
        body = self.call("ticket_meta_set", {"size": ""})
        self.assertEqual(body["item"]["size"], "")
        self.assertEqual(body["item"]["due"], "2026-05-01")
        self.assertIs(body["item"]["milestone"], True)
        body = self.call("ticket_meta_set", {"milestone": False})
        self.assertIs(body["item"]["milestone"], False)

    def test_set_rejects_invalid_values_as_a_json_error(self):
        os.environ["HERMES_KANBAN_TASK"] = "t1"
        os.environ["HERMES_KANBAN_BOARD"] = "scout"
        body = self.call("ticket_meta_set", {"size": "XXL"})
        self.assertFalse(body["ok"])
        self.assertIn("size", body["error"].lower())


# ---------------------------------------------------------------------------------------------------------------------
# schema / migration
# ---------------------------------------------------------------------------------------------------------------------
class MigrationTest(TempHome):
    def test_an_empty_dir_gets_the_schema_and_a_version(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("ticket_meta", tables)
            self.assertIn("pins", tables)
            self.assertIn("pin_keep", tables)
            self.assertIn("proxy_settings", tables)
            self.assertIn("proxy_runtime", tables)
            self.assertIn("schema_version", tables)
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 7)
        self.meta.init_db()  # idempotent
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0], 7)


if __name__ == "__main__":
    unittest.main()
