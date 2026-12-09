"""Conduit CD0: the step settings (digest, journal, cap), their storage, validation and read path, and the v5 -> v6 schema step.

Everything runs against a TEMP HERMES_HOME. ``step_settings.py`` is pure stdlib and delegates the database location and schema to
``ticket_meta.py`` (v6 adds ``step_settings``), so it opens the same ``<root home>/plugin-data/positronick/data.db``.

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
import threading
import time
import unittest
from contextlib import closing

ROOT = pathlib.Path(__file__).resolve().parent.parent
STEPS = ROOT / "step_settings.py"
TICKET_META = ROOT / "ticket_meta.py"


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TempHome(unittest.TestCase):
    """A throwaway HERMES_HOME plus the env vars the helpers read, restored afterwards."""

    ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_TASK", "HERMES_PROFILE_NAME", "HERMES_PROFILE")

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in self.ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in self.ENV_KEYS[1:]:
            os.environ.pop(key, None)
        self.meta = load_module("positronick_ticket_meta", TICKET_META)
        self.steps = load_module("positronick_step_settings", STEPS)
        self.steps.reset_cache()

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)


class DefaultsTest(TempHome):
    def test_defaults_digest_on_journal_cap_off(self):
        self.assertEqual(self.steps.DEFAULTS, {
            "digest": True, "journal": False, "cap": False, "cap_steps": 12,
            "board": None, "handoff_mode": "park", "handoff_assignee": None,
        })
        result = self.steps.effective("scout")  # nothing stored, and no database file at all
        self.assertIs(result["digest"], True)
        self.assertIs(result["journal"], False)
        self.assertIs(result["cap"], False)
        self.assertEqual(result["cap_steps"], 12)
        self.assertIsNone(result["board"])
        self.assertEqual(result["handoff_mode"], "park")
        self.assertIsNone(result["handoff_assignee"])
        self.assertNotIn("error", result)
        self.assertEqual(set(result["source"].values()), {"default"})
        self.assertFalse(self.meta.db_path().exists(), "a read creates nothing")

    def test_the_plugin_db_is_under_the_temp_home_not_a_live_one(self):
        path = self.steps.db_path().resolve()
        self.assertIn(pathlib.Path(self.home).resolve(), path.parents)
        for root in _live_home_guard.live_roots():
            self.assertNotIn(root, path.parents)


class ValidationTest(TempHome):
    def test_scope_is_global_or_bot_name(self):
        for good in ("global", "bot:scout", "bot:a.b_c-1", "bot:" + "x" * 64):
            self.assertEqual(self.steps.validate_scope(good), good)
        for bad in ("", "Global", "bot:", "bot:a b", "bot:a/b", "bot:" + "x" * 65, "scout", None, 3):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.validate_scope(bad)

    def test_booleans_accept_only_true_false_null(self):
        for field in ("digest", "journal", "cap"):
            self.assertEqual(self.steps.normalize_updates({field: True}), {field: 1})
            self.assertEqual(self.steps.normalize_updates({field: False}), {field: 0})
            self.assertEqual(self.steps.normalize_updates({field: None}), {field: None})
            for bad in (1, 0, "true", "yes", [], {}):
                with self.assertRaises(ValueError, msg=f"{field}={bad!r}"):
                    self.steps.normalize_updates({field: bad})

    def test_cap_steps_is_an_int_from_3_to_50(self):
        for good in (3, 12, 50):
            self.assertEqual(self.steps.normalize_updates({"cap_steps": good}), {"cap_steps": good})
        self.assertEqual(self.steps.normalize_updates({"cap_steps": None}), {"cap_steps": None})
        for bad in (2, 0, -1, 51, 1000, True, False, 12.0, "12", ""):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.normalize_updates({"cap_steps": bad})

    def test_handoff_mode_is_park_triage_or_start(self):
        for good in ("park", "triage", "start"):
            self.assertEqual(self.steps.normalize_updates({"handoff_mode": good}), {"handoff_mode": good})
        self.assertEqual(self.steps.normalize_updates({"handoff_mode": None}), {"handoff_mode": None})
        for bad in ("", "Park", "run", "blocked", 1, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.normalize_updates({"handoff_mode": bad})

    def test_board_is_a_slug_or_empty(self):
        self.assertEqual(self.steps.normalize_updates({"board": "team-1"}), {"board": "team-1"})
        self.assertEqual(self.steps.normalize_updates({"board": ""}), {"board": None})
        self.assertEqual(self.steps.normalize_updates({"board": None}), {"board": None})
        for bad in ("Team", "a b", "../x", "x" * 65, 3, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.normalize_updates({"board": bad})

    def test_handoff_assignee_is_a_profile_name_or_empty(self):
        self.assertEqual(self.steps.normalize_updates({"handoff_assignee": "a.b_c-1"}), {"handoff_assignee": "a.b_c-1"})
        self.assertEqual(self.steps.normalize_updates({"handoff_assignee": ""}), {"handoff_assignee": None})
        for bad in ("a b", "a/b", "x" * 65, 3, True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.normalize_updates({"handoff_assignee": bad})

    def test_unknown_fields_and_a_non_object_are_refused(self):
        for bad in ({"bogus": 1}, {"digest": True, "enabled": True}):
            with self.assertRaises(ValueError):
                self.steps.normalize_updates(bad)
        for bad in (None, [], "digest", 3):
            with self.assertRaises(ValueError):
                self.steps.normalize_updates(bad)

    def test_a_refused_update_stores_nothing(self):
        with self.assertRaises(ValueError):
            self.steps.put_settings("global", {"digest": False, "cap_steps": 2})
        self.assertIsNone(self.steps.get_settings("global"))


class StorageTest(TempHome):
    def test_put_get_round_trip_and_merge(self):
        first = self.steps.put_settings("global", {"journal": True, "cap_steps": 20}, updated_by="app")
        self.assertEqual(first["scope"], "global")
        self.assertIs(first["journal"], True)
        self.assertEqual(first["cap_steps"], 20)
        self.assertIsNone(first["digest"], "a field not given stays 'inherit'")
        self.assertEqual(first["updated_by"], "app")
        second = self.steps.put_settings("global", {"cap": True})
        self.assertIs(second["journal"], True, "a partial update keeps the other columns")
        self.assertIs(second["cap"], True)
        self.assertEqual(second["updated_by"], "app", "updated_by is kept when the writer gives none")
        self.assertGreater(second["updated_at"], first["updated_at"])
        self.assertEqual(self.steps.get_settings("global"), second)

    def test_none_clears_a_field_back_to_inherit(self):
        self.steps.put_settings("global", {"journal": True, "board": "team"})
        cleared = self.steps.put_settings("global", {"journal": None, "board": ""})
        self.assertIsNone(cleared["journal"])
        self.assertIsNone(cleared["board"])

    def test_get_of_a_scope_never_set_is_none(self):
        self.assertIsNone(self.steps.get_settings("global"))
        self.assertIsNone(self.steps.get_settings("bot:scout"))
        with self.assertRaises(ValueError):
            self.steps.get_settings("bot:")

    def test_delete_removes_one_scope_and_is_false_the_second_time(self):
        self.steps.put_settings("bot:scout", {"cap": True})
        self.steps.put_settings("global", {"cap": False})
        self.assertTrue(self.steps.delete_settings("bot:scout"))
        self.assertFalse(self.steps.delete_settings("bot:scout"))
        self.assertIsNone(self.steps.get_settings("bot:scout"))
        self.assertIsNotNone(self.steps.get_settings("global"))
        with self.assertRaises(ValueError):
            self.steps.delete_settings("bot: x")

    def test_stale_if_updated_at_conflicts_and_a_matching_one_passes(self):
        first = self.steps.put_settings("global", {"digest": True})
        with self.assertRaises(self.steps.ConflictError) as raised:
            self.steps.put_settings("global", {"digest": False}, if_updated_at=first["updated_at"] - 1)
        self.assertIs(raised.exception.current["digest"], True)
        with self.assertRaises(self.steps.ConflictError) as missing:
            self.steps.put_settings("bot:scout", {"digest": False}, if_updated_at=5)
        self.assertIsNone(missing.exception.current)
        for bad in (-1, True, "3", 1.5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.steps.put_settings("global", {"digest": False}, if_updated_at=bad)
        self.assertIs(self.steps.put_settings("global", {"digest": False}, if_updated_at=first["updated_at"])["digest"], False)

    def test_the_conflict_error_is_the_one_class_ticket_meta_raises(self):
        self.assertIs(self.steps.ConflictError, self.meta.ConflictError)

    def test_list_settings_has_global_and_bots(self):
        self.steps.put_settings("global", {"journal": True})
        self.steps.put_settings("bot:b", {"cap": True})
        self.steps.put_settings("bot:a", {"cap": False})
        listed = self.steps.list_settings()
        self.assertIs(listed["global"]["journal"], True)
        self.assertEqual(sorted(listed["bots"]), ["a", "b"])
        self.assertIs(listed["bots"]["b"]["cap"], True)


class EffectiveTest(TempHome):
    def test_bot_overrides_global_overrides_default(self):
        self.steps.put_settings("global", {"journal": True, "cap_steps": 20, "handoff_mode": "triage"})
        self.steps.put_settings("bot:scout", {"cap_steps": 5, "cap": True, "handoff_assignee": "lead"})
        result = self.steps.effective("scout")
        self.assertIs(result["journal"], True)
        self.assertEqual(result["source"]["journal"], "global")
        self.assertEqual(result["cap_steps"], 5)
        self.assertEqual(result["source"]["cap_steps"], "bot")
        self.assertIs(result["cap"], True, "a bot may switch on what is only off by default")
        self.assertEqual(result["handoff_mode"], "triage")
        self.assertEqual(result["handoff_assignee"], "lead")
        self.assertEqual(result["source"]["digest"], "default")
        other = self.steps.effective("other")
        self.assertIs(other["cap"], False)
        self.assertEqual(other["cap_steps"], 20)

    def test_effective_settings_say_digest_active(self):
        """CD7: ``digest_active`` is ``digest`` and a chosen ``board``: derived, read-only, never stored."""
        self.assertIs(self.steps.effective("scout")["digest_active"], False, "the default digest is on but no board is chosen")
        self.steps.put_settings("global", {"board": "team"})
        self.steps.reset_cache()
        self.assertIs(self.steps.effective("scout")["digest_active"], True)
        self.steps.put_settings("bot:scout", {"digest": False})
        self.steps.reset_cache()
        self.assertIs(self.steps.effective("scout")["digest_active"], False, "a board and the switch off")
        self.assertIs(self.steps.effective("other")["digest_active"], True)
        self.steps.put_settings("bot:scout", {"digest": True, "board": None})
        self.steps.reset_cache()
        self.assertIs(self.steps.effective("scout")["digest_active"], True, "a null bot board inherits global")
        self.assertNotIn("digest_active", self.steps.get_settings("global"), "the schema is unchanged: nothing is stored")
        self.assertNotIn("digest_active", self.steps.DEFAULTS)
        with self.assertRaises(ValueError):
            self.steps.put_settings("global", {"digest_active": True})
        self.steps.reset_cache()

    def test_global_false_beats_bot_true(self):
        for field in ("digest", "journal", "cap"):
            self.steps.reset_cache()
            self.steps.put_settings("global", {field: False})
            self.steps.put_settings("bot:scout", {field: True})
            result = self.steps.effective("scout")
            self.assertIs(result[field], False, field)
            self.assertEqual(result["source"][field], "global", field)

    def test_a_bot_can_switch_off_what_global_switched_on(self):
        self.steps.put_settings("global", {"journal": True})
        self.steps.put_settings("bot:scout", {"journal": False})
        result = self.steps.effective("scout")
        self.assertIs(result["journal"], False)
        self.assertEqual(result["source"]["journal"], "bot")

    def test_the_kill_switch_covers_the_booleans_only(self):
        self.steps.put_settings("global", {"cap_steps": 20, "handoff_mode": "park"})
        self.steps.put_settings("bot:scout", {"cap_steps": 4, "handoff_mode": "start"})
        result = self.steps.effective("scout")
        self.assertEqual(result["cap_steps"], 4)
        self.assertEqual(result["handoff_mode"], "start")

    def test_a_profile_name_outside_the_pattern_still_sees_the_global_switch(self):
        self.steps.put_settings("global", {"digest": False})
        for name in ("my profile", "x" * 80, "a/b", "", "bot:scout", None):
            self.steps.reset_cache()
            result = self.steps.effective(name)
            self.assertIs(result["digest"], False, repr(name))
            self.assertEqual(result["source"]["digest"], "global", repr(name))
            self.assertNotIn("error", result)

    def test_the_answer_is_cached_for_two_seconds_and_a_cold_read_uses_one_connection(self):
        self.steps.put_settings("global", {"journal": True})
        seen = []
        original = self.steps._read_rows
        self.steps._read_rows = lambda scopes: (seen.append(list(scopes)), original(scopes))[1]
        try:
            self.assertIs(self.steps.effective("scout", now=1000.0)["journal"], True)
            self.steps.put_settings("global", {"journal": False})
            self.assertIs(self.steps.effective("scout", now=1001.0)["journal"], True, "still the cached answer")
            self.assertIs(self.steps.effective("scout", now=1002.5)["journal"], False, "read again after 2 s")
        finally:
            self.steps._read_rows = original
        self.assertEqual(seen, [["global", "bot:scout"], ["global", "bot:scout"]])
        self.assertEqual(self.steps.CACHE_TTL_SECONDS, 2.0)

    def test_the_read_timeout_is_zero_so_a_locked_store_fails_at_once(self):
        self.assertEqual(self.steps._READ_TIMEOUT_SECONDS, 0)
        self.steps.put_settings("global", {"journal": True})
        calls = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            calls.append(dict(kwargs, _target=str(args[0]) if args else ""))
            return real_connect(*args, **kwargs)

        sqlite3.connect = spy
        try:
            self.steps._read_rows(["global"])
        finally:
            sqlite3.connect = real_connect
        self.assertEqual(calls[0]["timeout"], 0)
        self.assertTrue(calls[0]["uri"])
        self.assertTrue(calls[0]["_target"].endswith("?mode=ro"), calls[0]["_target"])

    def test_the_read_path_cannot_write_and_creates_nothing(self):
        self.steps.put_settings("global", {"journal": True})
        before = self.meta.db_path().stat().st_mtime_ns
        self.steps.reset_cache()
        self.steps.effective("scout")
        self.assertEqual(before, self.meta.db_path().stat().st_mtime_ns)
        with self.assertRaises(sqlite3.OperationalError):
            conn = sqlite3.connect(f"file:{self.meta.db_path()}?mode=ro", uri=True)
            try:
                conn.execute("INSERT INTO step_settings (scope, updated_at) VALUES ('x', 1)")
            finally:
                conn.close()


class FailSafeTest(TempHome):
    """Every way of NOT being able to read the settings means all three features OFF, and says why. It never raises."""

    def assert_all_off(self, result, *, error_contains=None):
        self.assertIs(result["digest"], False)
        self.assertIs(result["journal"], False)
        self.assertIs(result["cap"], False)
        self.assertIn("error", result)
        self.assertIs(result["digest_active"], False)
        if error_contains:
            self.assertIn(error_contains, result["error"])
        self.assertEqual(result["cap_steps"], 12)
        self.assertEqual(result["handoff_mode"], "park")

    def test_locked_store_reads_all_off(self):
        self.steps.put_settings("global", {"digest": True, "journal": True, "cap": True})
        calls = []

        def locked(scopes):
            calls.append(list(scopes))
            raise sqlite3.OperationalError("database is locked")

        original = self.steps._read_rows
        self.steps._read_rows = locked
        try:
            first = self.steps.effective("scout", now=1000.0)
            again = self.steps.effective("scout", now=1001.0)
            later = self.steps.effective("scout", now=1002.5)
        finally:
            self.steps._read_rows = original
        for result in (first, again, later):
            self.assert_all_off(result, error_contains="locked")
        self.assertEqual(len(calls), 2, "the failure is cached for 2 s like a success, then read again")

    def test_a_read_under_an_exclusive_lock_returns_off_within_50ms(self):
        """CD0b: the hot path does not wait on a store another process holds exclusively (QA on CD2: 542 ms median, 647 ms worst)."""
        self.steps.put_settings("global", {"digest": True, "journal": True, "cap": True})
        holder = sqlite3.connect(self.meta.db_path(), timeout=5.0)
        try:
            holder.execute("PRAGMA locking_mode = EXCLUSIVE")
            holder.execute("UPDATE step_settings SET updated_at = updated_at + 1 WHERE scope = 'global'")
            holder.commit()
            self.steps.reset_cache()
            started = time.monotonic()
            result = self.steps.effective("x")
            elapsed = time.monotonic() - started
        finally:
            holder.close()
        self.assert_all_off(result)
        self.assertLess(elapsed, 0.05, f"held the hot path {elapsed * 1000:.0f} ms on a locked store")

    def test_a_waiting_caller_under_an_exclusive_lock_returns_off_within_50ms(self):
        """CD0c: a caller waiting behind another's refill does not read again, and returns promptly too."""
        self.steps.put_settings("global", {"digest": True, "journal": True, "cap": True})
        holder = sqlite3.connect(self.meta.db_path(), timeout=5.0)
        original = self.steps._read_rows_once
        calls = []
        calls_lock = threading.Lock()

        def counting(scopes):
            with calls_lock:
                calls.append(list(scopes))
            return original(scopes)

        threads = []
        try:
            holder.execute("PRAGMA locking_mode = EXCLUSIVE")
            holder.execute("UPDATE step_settings SET updated_at = updated_at + 1 WHERE scope = 'global'")
            holder.commit()
            self.steps.reset_cache()
            self.steps._read_rows_once = counting
            results = [None, None]
            elapsed = [0.0, 0.0]
            barrier = threading.Barrier(2)

            def call(index):
                barrier.wait()
                started = time.monotonic()
                results[index] = self.steps.effective("x")
                elapsed[index] = time.monotonic() - started

            threads = [threading.Thread(target=call, args=(index,), daemon=True) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            self.steps._read_rows_once = original
            holder.close()
        for result in results:
            self.assert_all_off(result)
        self.assertEqual(len(calls), 2, f"{len(calls)} read attempts by two callers; a locked store wants exactly 2 "
                                        "(one read plus its one retry, no second read by the waiter)")
        self.assertLess(max(elapsed), 0.05, f"a caller waited {max(elapsed) * 1000:.0f} ms on a locked store")

    def test_a_v5_database_without_the_table_reads_all_off_and_a_read_does_not_migrate_it(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            conn.executescript("DROP TABLE step_settings; DELETE FROM schema_version WHERE v = 6;")
            conn.commit()
        self.steps.reset_cache()
        self.assert_all_off(self.steps.effective("scout"), error_contains="step_settings")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("step_settings", tables, "the hot path only reads")

    def test_a_corrupt_database_file_reads_all_off(self):
        self.meta.db_path().parent.mkdir(parents=True)
        self.meta.db_path().write_bytes(b"this is not a sqlite database" * 50)
        self.assert_all_off(self.steps.effective("scout"))

    def test_an_unreadable_path_reads_all_off(self):
        original = self.steps.db_path

        def broken():
            raise OSError("no such home")

        self.steps.db_path = broken
        try:
            self.assert_all_off(self.steps.effective("scout"), error_contains="no such home")
        finally:
            self.steps.db_path = original

    def test_a_broken_clock_or_argument_still_does_not_raise(self):
        self.assert_all_off(self.steps.effective("scout", now="not a number"))

    def test_an_error_with_no_text_still_names_its_class(self):
        original = self.steps._read_rows

        def silent(scopes):
            raise RuntimeError()

        self.steps._read_rows = silent
        try:
            self.assert_all_off(self.steps.effective("scout"), error_contains="RuntimeError")
        finally:
            self.steps._read_rows = original


class ParallelColdReadTest(TempHome):
    """CD0c: parallel tool calls on a cold cache must all see the stored setting, and must read it once."""

    THREADS = 12
    ROUNDS = 60

    def burst(self):
        """One round: reset the cache, then THREADS threads call effective() at the same instant."""
        self.steps.reset_cache()
        barrier = threading.Barrier(self.THREADS)
        results = [None] * self.THREADS

        def call(index):
            barrier.wait()
            results[index] = self.steps.effective("scout")

        threads = [threading.Thread(target=call, args=(index,), daemon=True) for index in range(self.THREADS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return results

    def test_twelve_parallel_cold_reads_all_see_the_stored_setting(self):
        """A burst of tool calls on a cold cache used to hit \"database is locked\" and answer journal off."""
        self.steps.put_settings("bot:scout", {"journal": True})
        results = []
        for _ in range(self.ROUNDS):
            results.extend(self.burst())
        self.assertEqual(len(results), self.ROUNDS * self.THREADS)
        missed = [result for result in results if result is None or result.get("journal") is not True]
        self.assertFalse(
            missed,
            f"{len(missed)} of {len(results)} parallel cold reads answered journal off; first: {missed[0] if missed else None}",
        )

    def test_a_cold_cache_is_read_once_by_parallel_callers(self):
        """Single flight: the first caller refills the cache, the others wait for that read and use its result."""
        self.steps.put_settings("global", {"journal": True})
        original = self.steps._read_rows
        calls = []
        calls_lock = threading.Lock()

        def counting(scopes):
            with calls_lock:
                calls.append(list(scopes))
            time.sleep(0.01)  # widen the window: without single flight every caller gets inside a read
            return original(scopes)

        self.steps._read_rows = counting
        try:
            results = self.burst()
        finally:
            self.steps._read_rows = original
        self.assertEqual(len(calls), 1, f"the cold cache was read {len(calls)} times by {self.THREADS} callers")
        self.assertTrue(all(result is not None and result["journal"] is True for result in results))


class ReadRetryTest(TempHome):
    """CD0c: one transient lock is retried once and reads the setting; any other read error is not retried."""

    def test_a_transient_lock_is_retried_once_and_reads_the_setting(self):
        """A burst of cold readers in another process can trip "database is locked" once; that read must not answer off."""
        self.steps.put_settings("bot:scout", {"journal": True})
        self.steps.reset_cache()
        original = self.steps._read_rows_once
        calls = []

        def locked_once(scopes):
            calls.append(list(scopes))
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return original(scopes)

        self.steps._read_rows_once = locked_once
        try:
            result = self.steps.effective("scout")
        finally:
            self.steps._read_rows_once = original
        self.assertIs(result["journal"], True, f"a transient lock answered off instead of retrying: {result}")
        self.assertNotIn("error", result)
        self.assertEqual(len(calls), 2, f"_read_rows_once ran {len(calls)} times; one transient lock wants exactly 2 (one retry)")

    def test_an_error_that_is_not_a_lock_is_not_retried(self):
        """Only "locked"/"busy" is transient: a missing table is a real failure, so read once and answer all off."""
        self.steps.put_settings("global", {"digest": True, "journal": True, "cap": True})
        self.steps.reset_cache()
        original = self.steps._read_rows_once
        calls = []

        def no_table(scopes):
            calls.append(list(scopes))
            raise sqlite3.OperationalError("no such table: step_settings")

        self.steps._read_rows_once = no_table
        try:
            result = self.steps.effective("scout")
        finally:
            self.steps._read_rows_once = original
        self.assertIs(result["digest"], False)
        self.assertIs(result["journal"], False)
        self.assertIs(result["cap"], False)
        self.assertIn("no such table", result.get("error") or "")
        self.assertEqual(len(calls), 1, f"_read_rows_once ran {len(calls)} times; a non-lock error must not be retried")


class MigrationTest(TempHome):
    def make_v5_database(self):
        """A v5 database: every table the base schema had, rows in them, schema_version 1..5, and no step_settings."""
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            conn.executescript("""
                DROP TABLE step_settings;
                DELETE FROM schema_version WHERE v = 6;
                INSERT INTO ticket_meta (board, task_id, size, updated_at) VALUES ('b', 't1', 'M', 1);
                INSERT INTO proxy_settings (scope, enabled, base_url, updated_at) VALUES ('global', 0, 'http://127.0.0.1:3456', 2);
                INSERT INTO pins (id, scope, bot, chat, message_uid, row_id, role, snippet, snapshot, msg_at, created_at, updated_at, seq)
                VALUES ('p1', 'chat', 'scout', 'c', 'm1', 1, 'user', 'hello', 'hello', 1, 1, 1, 1);
                INSERT INTO memory_review_log (decision_id, profile, pending_id, target, decided_at, verdict, payload_json)
                VALUES ('d1', 'scout', 'p', 'memory', 3.0, 'applied', '{}');
                INSERT INTO app_chats (session_id, marked_at) VALUES ('s1', 4.0);
            """)
            conn.commit()
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 5)

    def test_v5_db_upgrades_keeps_rows(self):
        self.make_v5_database()
        self.steps.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("step_settings", tables)
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT size FROM ticket_meta WHERE task_id = 't1'").fetchone()[0], "M")
            self.assertEqual(conn.execute("SELECT base_url FROM proxy_settings WHERE scope = 'global'").fetchone()[0],
                             "http://127.0.0.1:3456")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_review_log").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM app_chats").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM step_settings").fetchone()[0], 0)
        self.steps.init_db()  # idempotent
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0], 6)
        self.steps.put_settings("global", {"journal": True})
        self.assertIs(self.steps.effective("scout")["journal"], True)

    def test_the_schema_is_version_6_and_the_table_has_the_d3_columns(self):
        self.assertEqual(self.meta.SCHEMA_VERSION, 6)
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(step_settings)")]
        self.assertEqual(columns, ["scope", "digest", "journal", "cap", "cap_steps", "board", "handoff_mode",
                                   "handoff_assignee", "updated_at", "updated_by"])

    def test_a_fresh_database_gets_version_6(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 6)


class GenericTest(unittest.TestCase):
    """The settings are generic: nothing of any one person's setup is in the code."""

    def test_no_private_names_in_the_new_code(self):
        text = STEPS.read_text().lower()
        for name in ("nick", "positronick-agent", "daneel", "muso"):
            self.assertNotIn(name, text.replace("positronick", ""), name)


if __name__ == "__main__":
    unittest.main()
