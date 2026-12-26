"""v0.4 "proxy": how a bot's Anthropic API calls are routed (a loopback proxy such as TeamClaude).

Everything here runs against a TEMP HERMES_HOME. ``proxy_settings.py`` is pure stdlib and delegates
the database location and schema to ``ticket_meta.py`` (v3 adds ``proxy_settings`` and
``proxy_runtime``), so it opens the same ``<root home>/plugin-data/positronick/data.db``.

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
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROXY = ROOT / "proxy_settings.py"
TICKET_META = ROOT / "ticket_meta.py"


def load_module(name, path, reuse=True):
    if reuse and name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_proxy():
    return load_module("positronick_proxy_settings", PROXY)


def load_ticket_meta():
    return load_module("positronick_ticket_meta", TICKET_META)


def load_api():
    return load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")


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
        self.proxy = load_proxy()
        self.proxy.reset_cache()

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
    def test_scope_is_global_or_bot_name(self):
        for good in ("global", "bot:scout", "bot:a", "bot:a.b_c-1", "bot:" + "x" * 64):
            self.assertEqual(self.proxy.validate_scope(good), good)
        for bad in ("", "Global", "bot:", "bot:a b", "bot:a/b", "bot:" + "x" * 65,
                    "scout", "bot:bot:scout", None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.proxy.validate_scope(bad)

    def test_base_url_accepts_only_loopback(self):
        for good, expected in (
            ("http://127.0.0.1:3456", "http://127.0.0.1:3456"),
            ("https://127.0.0.1", "https://127.0.0.1"),
            ("http://127.0.0.1:3456/", "http://127.0.0.1:3456"),
            ("http://127.0.0.1:3456/teamclaude", "http://127.0.0.1:3456/teamclaude"),
            ("http://127.0.0.1:3456/teamclaude/", "http://127.0.0.1:3456/teamclaude"),
        ):
            self.assertEqual(self.proxy.validate_base_url(good), expected, good)
        self.assertIsNone(self.proxy.validate_base_url(None))
        self.assertIsNone(self.proxy.validate_base_url(""))

    # F5: only the literal 127.0.0.1 is trusted (`localhost` can resolve to ::1, a different listener), so the
    # setting must not accept any other name for it.
    def test_only_the_literal_ipv4_loopback_is_accepted(self):
        for bad in ("http://localhost:3456", "https://localhost", "http://[::1]:3456", "http://LOCALHOST", "http://127.1:3456",
                    "http://2130706433:3456", "http://127.0.0.2:3456"):
            with self.assertRaises(ValueError, msg=bad):
                self.proxy.validate_base_url(bad)

    def test_base_url_rejects_anything_that_is_not_loopback(self):
        for bad in (
            "https://api.anthropic.com",
            "http://192.168.1.5:3456",
            "http://10.0.0.1:3456",
            "http://0.0.0.0:3456",
            "http://user:pass@127.0.0.1:3456",
            "http://user@127.0.0.1:3456",
            "http://127.0.0.1:3456?x=1",
            "http://127.0.0.1:3456#frag",
            "http://127.0.0.1:3456/path?",
            "ftp://127.0.0.1:3456",
            "http://",
            "http://:3456",
            "http://127.0.0.1:0",
            "http://127.0.0.1:70000",
            "127.0.0.1:3456",
            "http://127.0.0.1:3456/" + "x" * 200,
            3,
            True,
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.proxy.validate_base_url(bad)

    def test_backoff_seconds_is_an_int_0_to_300(self):
        for good in (0, 1, 30, 300, None):
            self.assertEqual(self.proxy.validate_backoff_seconds(good), good)
        for bad in (-1, 301, True, False, 1.5, "30", []):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.proxy.validate_backoff_seconds(bad)

    def test_normalize_updates_maps_the_public_names(self):
        self.assertEqual(self.proxy.normalize_updates({"enabled": False}),
                         {"enabled": 0})
        self.assertEqual(self.proxy.normalize_updates({"prefer_over_remembered": True}),
                         {"prefer_remembered": 1})
        self.assertEqual(self.proxy.normalize_updates({"base_url": "http://127.0.0.1:3456/"}),
                         {"base_url": "http://127.0.0.1:3456"})
        self.assertEqual(self.proxy.normalize_updates({"backoff_seconds": 0}),
                         {"backoff_seconds": 0})
        self.assertEqual(self.proxy.normalize_updates({"enabled": None, "base_url": None}),
                         {"enabled": None, "base_url": None})
        with self.assertRaises(ValueError):
            self.proxy.normalize_updates({"bogus": 1})
        with self.assertRaises(ValueError):
            self.proxy.normalize_updates({"Enabled": True})


# ---------------------------------------------------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------------------------------------------------
class StorageTest(TempHome):
    def test_put_and_get_round_trip(self):
        row = self.proxy.put_settings("global", {
            "enabled": True,
            "base_url": "http://127.0.0.1:3456",
            "backoff_seconds": 10,
            "prefer_over_remembered": False,
        }, updated_by="app")
        self.assertEqual(row["scope"], "global")
        self.assertIs(row["enabled"], True)
        self.assertEqual(row["base_url"], "http://127.0.0.1:3456")
        self.assertEqual(row["backoff_seconds"], 10)
        self.assertIs(row["prefer_over_remembered"], False)
        self.assertEqual(row["updated_by"], "app")
        self.assertIsInstance(row["updated_at"], int)
        self.assertEqual(self.proxy.get_settings("global"), row)

    def test_get_unknown_scope_is_none(self):
        self.assertIsNone(self.proxy.get_settings("global"))
        self.assertIsNone(self.proxy.get_settings("bot:scout"))

    def test_a_partial_update_keeps_the_other_fields(self):
        self.proxy.put_settings("global", {"enabled": False, "backoff_seconds": 5})
        row = self.proxy.put_settings("global", {"backoff_seconds": 60})
        self.assertIs(row["enabled"], False)
        self.assertEqual(row["backoff_seconds"], 60)

    def test_null_clears_a_field_back_to_inherit(self):
        self.proxy.put_settings("global", {"enabled": False, "base_url": "http://127.0.0.1:3456"})
        row = self.proxy.put_settings("global", {"enabled": None, "base_url": None})
        self.assertIsNone(row["enabled"])
        self.assertIsNone(row["base_url"])

    def test_delete_settings(self):
        self.proxy.put_settings("bot:scout", {"enabled": True})
        self.assertTrue(self.proxy.delete_settings("bot:scout"))
        self.assertFalse(self.proxy.delete_settings("bot:scout"))
        self.assertIsNone(self.proxy.get_settings("bot:scout"))

    def test_list_settings_splits_global_and_bots(self):
        self.assertEqual(self.proxy.list_settings(), {"global": None, "bots": {}})
        self.proxy.put_settings("global", {"enabled": True})
        self.proxy.put_settings("bot:scout", {"enabled": False})
        self.proxy.put_settings("bot:other", {"backoff_seconds": 1})
        listed = self.proxy.list_settings()
        self.assertEqual(listed["global"]["scope"], "global")
        self.assertEqual(sorted(listed["bots"]), ["other", "scout"])
        self.assertEqual(listed["bots"]["scout"]["scope"], "bot:scout")

    def test_a_stale_if_updated_at_is_a_conflict_with_the_current_row(self):
        first = self.proxy.put_settings("global", {"enabled": True})
        with self.assertRaises(self.proxy.ConflictError) as caught:
            self.proxy.put_settings("global", {"enabled": False},
                                    if_updated_at=first["updated_at"] - 1)
        self.assertEqual(caught.exception.current["scope"], "global")
        self.assertIs(caught.exception.current["enabled"], True)
        updated = self.proxy.put_settings("global", {"enabled": False},
                                          if_updated_at=first["updated_at"])
        self.assertIs(updated["enabled"], False)

    def test_if_updated_at_for_a_missing_row_is_a_conflict(self):
        with self.assertRaises(self.proxy.ConflictError) as caught:
            self.proxy.put_settings("global", {"enabled": True}, if_updated_at=123)
        self.assertIsNone(caught.exception.current)

    def test_only_one_of_several_concurrent_writers_with_the_same_precondition_wins(self):
        for round_number in range(15):
            first = self.proxy.put_settings("global", {"backoff_seconds": round_number})
            writers = 8
            barrier = threading.Barrier(writers)
            outcomes = []

            def write(value):
                barrier.wait()
                try:
                    self.proxy.put_settings("global", {"backoff_seconds": value},
                                            if_updated_at=first["updated_at"])
                    outcomes.append("won")
                except self.proxy.ConflictError:
                    outcomes.append("conflict")

            threads = [threading.Thread(target=write, args=(i,)) for i in range(writers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(outcomes.count("won"), 1, f"round {round_number}: {outcomes}")
            self.assertEqual(outcomes.count("conflict"), writers - 1)

    def test_updated_at_strictly_increases_even_within_one_millisecond(self):
        original = self.proxy._now_ms
        self.proxy._now_ms = lambda: 1000
        try:
            a = self.proxy.put_settings("global", {"enabled": True})
            self.assertEqual(a["updated_at"], 1000)
            b = self.proxy.put_settings("global", {"enabled": False},
                                        if_updated_at=a["updated_at"])
            self.assertEqual(b["updated_at"], 1001)
            c = self.proxy.put_settings("global", {"backoff_seconds": 1},
                                        if_updated_at=b["updated_at"])
            self.assertEqual(c["updated_at"], 1002)
        finally:
            self.proxy._now_ms = original


# ---------------------------------------------------------------------------------------------------------------------
# effective()
# ---------------------------------------------------------------------------------------------------------------------
class EffectiveTest(TempHome):
    def test_defaults_when_nothing_is_set(self):
        result = self.proxy.effective()
        self.assertIs(result["enabled"], True)
        self.assertIsNone(result["base_url"])
        self.assertEqual(result["backoff_seconds"], 30)
        self.assertIs(result["prefer_over_remembered"], True)
        self.assertEqual(result["source"], {
            "enabled": "default", "base_url": "default",
            "backoff_seconds": "default", "prefer_over_remembered": "default",
        })
        self.assertNotIn("error", result)

    def test_global_overrides_the_defaults(self):
        self.proxy.put_settings("global", {"enabled": False, "base_url": "http://127.0.0.1:3456"})
        result = self.proxy.effective()
        self.assertIs(result["enabled"], False)
        self.assertEqual(result["base_url"], "http://127.0.0.1:3456")
        self.assertEqual(result["backoff_seconds"], 30)
        self.assertEqual(result["source"]["enabled"], "global")
        self.assertEqual(result["source"]["base_url"], "global")
        self.assertEqual(result["source"]["backoff_seconds"], "default")

    def test_bot_overrides_global_and_profile_none_means_global_only(self):
        self.proxy.put_settings("global", {"enabled": True, "backoff_seconds": 5})
        self.proxy.put_settings("bot:scout", {"enabled": False, "backoff_seconds": 9})
        bot = self.proxy.effective("scout")
        self.assertIs(bot["enabled"], False)
        self.assertEqual(bot["backoff_seconds"], 9)
        self.assertEqual(bot["source"]["enabled"], "bot")
        self.assertEqual(bot["source"]["backoff_seconds"], "bot")
        self.assertEqual(bot["source"]["base_url"], "default")
        global_only = self.proxy.effective()
        self.assertIs(global_only["enabled"], True)
        self.assertEqual(global_only["backoff_seconds"], 5)
        self.assertEqual(global_only["source"]["enabled"], "global")

    # F6: global OFF is a kill switch: a bot row with enabled=true must not turn it back on.
    def test_a_bot_cannot_switch_on_what_global_switched_off(self):
        self.proxy.put_settings("global", {"enabled": False})
        self.proxy.put_settings("bot:scout", {"enabled": True})
        bot = self.proxy.effective("scout")
        self.assertIs(bot["enabled"], False)
        self.assertEqual(bot["source"]["enabled"], "global")

    def test_a_bot_can_still_opt_out_when_global_is_on(self):
        self.proxy.put_settings("global", {"enabled": True})
        self.proxy.put_settings("bot:scout", {"enabled": False})
        self.assertIs(self.proxy.effective("scout")["enabled"], False)
        self.assertIs(self.proxy.effective("other")["enabled"], True)

    def test_a_null_bot_field_inherits_global(self):
        self.proxy.put_settings("global", {"enabled": False})
        self.proxy.put_settings("bot:scout", {"enabled": None, "backoff_seconds": 1})
        result = self.proxy.effective("scout")
        self.assertIs(result["enabled"], False)
        self.assertEqual(result["source"]["enabled"], "global")
        self.assertEqual(result["backoff_seconds"], 1)
        self.assertEqual(result["source"]["backoff_seconds"], "bot")

    def test_the_cache_hides_a_change_for_two_seconds(self):
        self.proxy._clock = lambda: 1000.0
        try:
            first = self.proxy.effective()
            self.assertIs(first["enabled"], True)
            self.proxy.put_settings("global", {"enabled": False})
            cached = self.proxy.effective(now=1001.0)
            self.assertIs(cached["enabled"], True, "within 2 s the cached row is used")
            fresh = self.proxy.effective(now=1002.1)
            self.assertIs(fresh["enabled"], False, "after 2 s the row is read again")
        finally:
            self.proxy._clock = __import__("time").monotonic

    def test_effective_never_raises(self):
        original = self.proxy.ticket_meta.db_path
        self.proxy.ticket_meta.db_path = lambda: pathlib.Path(self.home)  # a directory, not a file
        try:
            self.proxy.reset_cache()
            result = self.proxy.effective("scout")
        finally:
            self.proxy.ticket_meta.db_path = original
        # F2: when the settings cannot be read, the proxy is OFF (stock Hermes behaviour), never silently on.
        self.assertIs(result["enabled"], False)
        self.assertIsNone(result["base_url"])
        self.assertEqual(set(result["source"].values()), {"default"})
        self.assertIn("error", result)


class FailClosedTest(TempHome):
    """F2/F8: every way of NOT being able to read the settings means OFF (stock Hermes), cheaply, and says why."""

    def make_v2_database(self):
        with closing(self.meta.connect()) as conn:
            conn.executescript("DROP TABLE proxy_settings; DROP TABLE proxy_runtime; DELETE FROM schema_version; INSERT INTO schema_version (v) VALUES (2);")
            conn.commit()

    def tables(self):
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_a_read_error_means_off_and_is_remembered_for_two_seconds(self):
        calls = []

        def broken(scopes):
            calls.append(list(scopes))
            raise sqlite3.OperationalError("database is locked")

        original = self.proxy._read_rows
        self.proxy._read_rows = broken
        try:
            first = self.proxy.effective("scout", now=1000.0)
            again = self.proxy.effective("scout", now=1001.0)
            later = self.proxy.effective("scout", now=1002.5)
        finally:
            self.proxy._read_rows = original
        self.assertIs(first["enabled"], False)
        self.assertIn("locked", first["error"])
        self.assertIs(again["enabled"], False)
        self.assertEqual(len(calls), 2, "the failure is cached for 2 s like a success (F8), then read again")
        self.assertIs(later["enabled"], False)

    def test_a_cold_read_uses_one_connection_for_global_and_bot(self):
        seen = []
        original = self.proxy._read_rows
        self.proxy._read_rows = lambda scopes: (seen.append(list(scopes)), original(scopes))[1]
        try:
            self.proxy.effective("scout", now=5000.0)
        finally:
            self.proxy._read_rows = original
        self.assertEqual(seen, [["global", "bot:scout"]])

    def test_a_profile_name_outside_the_pattern_still_sees_the_global_switch(self):
        self.proxy.put_settings("global", {"enabled": False})
        for name in ("my profile", "x" * 80, "a/b", "", "bot:scout"):
            self.proxy.reset_cache()
            result = self.proxy.effective(name)
            self.assertIs(result["enabled"], False, name)
            self.assertEqual(result["source"]["enabled"], "global", name)

    def test_a_bad_profile_name_with_global_on_is_just_global(self):
        self.proxy.put_settings("global", {"enabled": True, "backoff_seconds": 7})
        result = self.proxy.effective("my profile")
        self.assertIs(result["enabled"], True)
        self.assertEqual(result["backoff_seconds"], 7)

    def test_a_v03_database_without_the_proxy_tables_reads_as_off_and_a_read_does_not_migrate_it(self):
        self.make_v2_database()
        self.proxy.reset_cache()
        result = self.proxy.effective("scout")
        self.assertIs(result["enabled"], False)
        self.assertIn("proxy_settings", result["error"])
        self.assertNotIn("proxy_settings", self.tables(), "the hot path only reads; ensure_ready() is what migrates")

    def test_no_database_yet_means_nothing_is_set_and_a_read_creates_none(self):
        self.assertFalse(self.meta.db_path().exists())
        result = self.proxy.effective("scout")
        self.assertIs(result["enabled"], True)
        self.assertNotIn("error", result)
        self.assertFalse(self.meta.db_path().exists())

    def test_ensure_ready_migrates_a_v2_database_and_the_settings_then_work(self):
        self.make_v2_database()
        self.proxy.ensure_ready()
        self.assertIn("proxy_settings", self.tables())
        self.assertIn("proxy_runtime", self.tables())
        self.proxy.put_settings("global", {"enabled": False})
        self.proxy.reset_cache()
        self.assertIs(self.proxy.effective("scout")["enabled"], False)

    # F3: a gateway that still holds v0.3's ticket_meta (schema 2) must not be treated as ready.
    def test_ensure_ready_refuses_a_stale_schema_module(self):
        original = self.proxy.ticket_meta.SCHEMA_VERSION
        self.proxy.ticket_meta.SCHEMA_VERSION = 2
        try:
            with self.assertRaises(RuntimeError):
                self.proxy.ensure_ready()
        finally:
            self.proxy.ticket_meta.SCHEMA_VERSION = original

    def test_the_read_path_cannot_write(self):
        self.proxy.put_settings("global", {"enabled": True})
        before = self.meta.db_path().stat().st_mtime_ns
        self.proxy.reset_cache()
        self.proxy.effective("scout")
        rows = self.proxy._read_rows(["global"])
        self.assertIn("global", rows)
        with self.assertRaises(sqlite3.OperationalError):
            conn = sqlite3.connect(f"file:{self.meta.db_path()}?mode=ro", uri=True)
            try:
                conn.execute("INSERT INTO proxy_settings (scope, updated_at) VALUES ('x', 1)")
            finally:
                conn.close()
        self.assertEqual(before, self.meta.db_path().stat().st_mtime_ns)


# ---------------------------------------------------------------------------------------------------------------------
# schema / migration
# ---------------------------------------------------------------------------------------------------------------------
class MigrationTest(TempHome):
    def test_a_v2_database_upgrades_in_place_and_keeps_rows(self):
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
                CREATE TABLE pins (
                    id          TEXT PRIMARY KEY,
                    scope       TEXT    NOT NULL,
                    bot         TEXT    NOT NULL,
                    chat        TEXT    NOT NULL,
                    message_uid TEXT    NOT NULL,
                    row_id      INTEGER,
                    role        TEXT    NOT NULL,
                    snapshot    TEXT    NOT NULL,
                    snippet     TEXT    NOT NULL,
                    msg_at      INTEGER,
                    note        TEXT,
                    created_at  INTEGER NOT NULL,
                    updated_at  INTEGER NOT NULL,
                    deleted_at  INTEGER,
                    seq         INTEGER NOT NULL,
                    updated_by  TEXT
                );
                CREATE TABLE pin_keep (
                    chat        TEXT PRIMARY KEY,
                    set_by_us   INTEGER NOT NULL,
                    updated_at  INTEGER NOT NULL
                );
                CREATE TABLE pin_seq_floor (
                    id  INTEGER PRIMARY KEY CHECK (id = 1),
                    seq INTEGER NOT NULL
                );
                CREATE TABLE schema_version (v INTEGER NOT NULL);
                INSERT INTO schema_version (v) VALUES (1);
                INSERT INTO schema_version (v) VALUES (2);
                INSERT INTO ticket_meta (board, task_id, size, due, milestone, updated_at, updated_by)
                VALUES ('scout', 't1', 'M', '2026-05-01', 1, 123, 'bot');
                INSERT INTO pins (id, scope, bot, chat, message_uid, role, snapshot, snippet,
                                  created_at, updated_at, seq)
                VALUES ('00000000000000000000000001', 'chat', 'scout', 'sess-1', 'm1', 'user',
                        'hello', 'hello', 1, 1, 1);
                """
            )
            conn.commit()
        self.proxy.init_db()
        with closing(sqlite3.connect(path)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("proxy_settings", tables)
            self.assertIn("proxy_runtime", tables)
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT size FROM ticket_meta WHERE task_id = 't1'").fetchone()[0], "M")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0], 1)
        self.assertEqual(self.meta.get_items("scout")["t1"]["size"], "M")
        self.proxy.put_settings("global", {"enabled": True})
        self.assertIs(self.proxy.get_settings("global")["enabled"], True)


# ---------------------------------------------------------------------------------------------------------------------
# runtime status
# ---------------------------------------------------------------------------------------------------------------------
class StoreNoteTest(TempHome):
    """N3: no database file means defaults (the proxy is on); deleting data.db also deletes a stored "off". Kept on purpose, and said so."""

    def test_status_says_when_nothing_is_stored(self):
        status = self.proxy.runtime_status()
        self.assertEqual(status["processes"], [])
        self.assertIs(status["settings_store"]["database"], False)
        self.assertIn("defaults apply", status["settings_store"]["note"])
        self.assertFalse(self.meta.db_path().exists(), "reading the status must not create the database")

    def test_status_notes_an_empty_store_and_is_silent_about_a_stored_one(self):
        self.proxy.ensure_ready()
        empty = self.proxy.runtime_status()["settings_store"]
        self.assertIs(empty["database"], True)
        self.assertIs(empty["global_row"], False)
        self.assertIn("defaults apply", empty["note"])
        self.proxy.put_settings("global", {"enabled": False})
        self.proxy.put_settings("bot:scout", {"enabled": True})
        stored = self.proxy.runtime_status()["settings_store"]
        self.assertEqual((stored["database"], stored["global_row"], stored["bot_rows"]), (True, True, 1))
        self.assertIsNone(stored["note"])


class RuntimeTest(TempHome):
    def test_record_runtime_replaces_the_row_of_a_pid(self):
        self.proxy.record_runtime(os.getpid(), "bot", "0.23.0", ["a"], ["b"])
        self.proxy.record_runtime(os.getpid(), "bot", "0.24.0", ["c"], [])
        processes = self.proxy.runtime_status()["processes"]
        self.assertEqual(len(processes), 1)
        self.assertEqual(processes[0]["pid"], os.getpid())
        self.assertEqual(processes[0]["hermes"], "0.24.0")
        self.assertEqual(processes[0]["applied"], ["c"])
        self.assertEqual(processes[0]["skipped"], [])
        self.assertIs(processes[0]["alive"], True)

    def test_dead_pids_are_pruned_on_write(self):
        original = self.proxy._pid_alive
        self.proxy._pid_alive = lambda pid: pid == os.getpid()
        try:
            self.proxy.record_runtime(999999, "bot", None, [], [])
            self.proxy.record_runtime(os.getpid(), "bot", None, [], [])
        finally:
            self.proxy._pid_alive = original
        pids = [row["pid"] for row in self.proxy.runtime_status()["processes"]]
        self.assertEqual(pids, [os.getpid()])

    def test_at_most_twenty_rows_are_kept(self):
        original = self.proxy._pid_alive
        self.proxy._pid_alive = lambda pid: True
        try:
            for pid in range(1, 26):
                self.proxy.record_runtime(pid, "bot", None, [], [])
        finally:
            self.proxy._pid_alive = original
        processes = self.proxy.runtime_status()["processes"]
        self.assertEqual(len(processes), 20)
        self.assertEqual(sorted(row["pid"] for row in processes), list(range(6, 26)))

    def test_alive_is_computed_on_read(self):
        original = self.proxy._pid_alive
        self.proxy._pid_alive = lambda pid: True
        try:
            self.proxy.record_runtime(999999, "bot", None, [], [])
        finally:
            self.proxy._pid_alive = original
        processes = self.proxy.runtime_status()["processes"]
        self.assertEqual(len(processes), 1)
        self.assertIs(processes[0]["alive"], False)

    def test_runtime_helpers_never_raise(self):
        original = self.proxy.ticket_meta.db_path
        self.proxy.ticket_meta.db_path = lambda: pathlib.Path(self.home)
        try:
            self.assertIsNone(self.proxy.record_runtime(os.getpid(), "bot", None, [], []))
            self.assertEqual(self.proxy.runtime_status()["processes"], [])
        finally:
            self.proxy.ticket_meta.db_path = original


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

    def put_global(self, body):
        return self.http.put(f"{self.base}/proxy/global", json=body)

    def put_bot(self, name, body):
        return self.http.put(f"{self.base}/proxy/bot/{name}", json=body)

    def test_health_reports_api_9_and_the_features(self):
        body = self.http.get(f"{self.base}/health").json()
        self.assertEqual(body["plugin"], "positronick")
        self.assertEqual(body["api"], 9)
        self.assertEqual(body["version"], "0.12.0")
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you", "cards", "account_switch"])

    def test_get_proxy_is_empty_before_anything_is_set(self):
        body = self.http.get(f"{self.base}/proxy").json()
        self.assertIsNone(body["global"])
        self.assertEqual(body["bots"], {})
        self.assertEqual(body["defaults"], {
            "enabled": True, "base_url": None, "backoff_seconds": 30,
            "prefer_over_remembered": True,
        })

    def test_put_global_and_bot_round_trip(self):
        response = self.put_global({"enabled": False, "base_url": "http://127.0.0.1:3456/"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["settings"]["base_url"], "http://127.0.0.1:3456")
        self.assertEqual(body["settings"]["updated_by"], "app")
        bot = self.put_bot("scout", {"enabled": True})
        self.assertEqual(bot.status_code, 200)
        self.assertEqual(bot.json()["settings"]["scope"], "bot:scout")
        listed = self.http.get(f"{self.base}/proxy").json()
        self.assertIs(listed["global"]["enabled"], False)
        self.assertEqual(sorted(listed["bots"]), ["scout"])

    def test_bad_input_is_a_400(self):
        self.assertEqual(self.put_global({"base_url": "https://api.anthropic.com"}).status_code, 400)
        self.assertEqual(self.put_global({"base_url": "http://192.168.1.5:3456"}).status_code, 400)
        self.assertEqual(self.put_global({"backoff_seconds": 301}).status_code, 400)
        self.assertEqual(self.put_global({"enabled": "yes"}).status_code, 400)
        self.assertEqual(self.put_global({"bogus": 1}).status_code, 400)
        self.assertEqual(self.put_bot("bad name", {"enabled": True}).status_code, 400)

    def test_a_stale_if_updated_at_is_a_409_with_the_current_row(self):
        first = self.put_global({"enabled": True}).json()["settings"]
        response = self.put_global({"enabled": False, "if_updated_at": first["updated_at"] - 1})
        self.assertEqual(response.status_code, 409)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertIn("error", body)
        self.assertIs(body["current"]["enabled"], True)
        ok = self.put_global({"enabled": False, "if_updated_at": first["updated_at"]})
        self.assertEqual(ok.status_code, 200)

    def test_delete_bot(self):
        self.put_bot("scout", {"enabled": True})
        first = self.http.delete(f"{self.base}/proxy/bot/scout")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), {"ok": True, "deleted": True})
        second = self.http.delete(f"{self.base}/proxy/bot/scout")
        self.assertEqual(second.json(), {"ok": True, "deleted": False})
        self.assertEqual(self.http.delete(f"{self.base}/proxy/bot/bad name").status_code, 400)

    def test_effective_route(self):
        self.put_global({"enabled": True, "backoff_seconds": 5})
        self.put_bot("scout", {"enabled": False})
        body = self.http.get(f"{self.base}/proxy/effective", params={"bot": "scout"}).json()
        self.assertIs(body["effective"]["enabled"], False)
        self.assertEqual(body["effective"]["backoff_seconds"], 5)
        self.assertEqual(body["effective"]["source"]["enabled"], "bot")
        global_only = self.http.get(f"{self.base}/proxy/effective").json()
        self.assertIs(global_only["effective"]["enabled"], True)

    def test_effective_route_global_off_wins_over_a_bot_on(self):
        self.put_global({"enabled": False})
        self.put_bot("scout", {"enabled": True})
        body = self.http.get(f"{self.base}/proxy/effective", params={"bot": "scout"}).json()
        self.assertIs(body["effective"]["enabled"], False)
        self.assertEqual(body["effective"]["source"]["enabled"], "global")

    # The app's transport only surfaces a `detail` string, so a refused value must carry the plugin's sentence under that key too.
    def test_refusals_carry_the_sentence_as_detail(self):
        bad = self.put_global({"base_url": "http://localhost:3456"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["detail"], bad.json()["error"])
        self.assertIn("127.0.0.1", bad.json()["detail"])
        self.put_global({"enabled": True})
        stale = self.put_global({"enabled": False, "if_updated_at": 1})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["detail"], stale.json()["error"])
        self.assertIn("current", stale.json())

    # N6: runtime_status() promises never to raise; an unreadable settings folder made the existence check raise and the route answer 500.
    def test_an_unreadable_settings_folder_does_not_break_the_status(self):
        class Unreadable:
            def exists(self):
                raise PermissionError("[Errno 13] Permission denied")

            def resolve(self):
                raise PermissionError("[Errno 13] Permission denied")

        original = self.proxy.ticket_meta.db_path
        self.proxy.ticket_meta.db_path = lambda: Unreadable()
        try:
            status = self.proxy.runtime_status()
        finally:
            self.proxy.ticket_meta.db_path = original
        self.assertEqual(status["processes"], [])
        store = status["settings_store"]
        self.assertIn("Permission denied", store["error"])
        self.assertIn("cannot be read", store["note"])

    def test_the_status_route_answers_200_with_the_reason_when_the_folder_is_unreadable(self):
        class Unreadable:
            def exists(self):
                raise PermissionError("[Errno 13] Permission denied")

        original = self.proxy.ticket_meta.db_path
        self.proxy.ticket_meta.db_path = lambda: Unreadable()
        try:
            response = self.http.get(f"{self.base}/proxy/status")
        finally:
            self.proxy.ticket_meta.db_path = original
        self.assertEqual(response.status_code, 200)
        self.assertIn("Permission denied", response.json()["settings_store"]["error"])

    def test_status_route(self):
        self.proxy.record_runtime(os.getpid(), "bot", "0.23.0", ["a"], [])
        body = self.http.get(f"{self.base}/proxy/status").json()
        self.assertEqual(len(body["processes"]), 1)
        self.assertEqual(body["processes"][0]["pid"], os.getpid())
        self.assertIs(body["processes"][0]["alive"], True)


if __name__ == "__main__":
    unittest.main()
