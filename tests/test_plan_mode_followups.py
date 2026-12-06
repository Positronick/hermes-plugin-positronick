"""Plan mode, the re-review's follow-ups (t_37bcae5d, card t_35e72593): its probes R7, R4 and R6 as tests.

- R7 / 🟢2: the turn veto resolves the chat's compression lineage with stock's own walk, so a chat compacted two or more times is vetoed when the
  ``on`` came through any id of the lineage (the tool hook already blocked it through the conversation id stock gives it).
- R4 / 🟢4: an ``off`` that lands between ``on``'s marker write and its row commit must not leave a row without a marker.
- R6 / 🔵6: the 503 detail names no local path; the path goes to the log.

Everything runs against a TEMP HERMES_HOME. Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_plan_mode_followups -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import os
import pathlib
import sqlite3
import random
import sys
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_plan_mode_safety import SafetyTest  # noqa: E402  (the shared fixture: temp home, route, hooks)


class StockSessions(SafetyTest):
    """A real stock ``state.db`` in the temp home, so the lineage walk is stock's own."""

    def build_chain(self, *chain, forks=()):
        stock = pathlib.Path(os.environ.get("HERMES_AGENT_DIR", os.path.expanduser("~/.hermes/hermes-agent")))
        if not (stock / "hermes_state.py").exists():
            self.skipTest("stock Hermes is not on this machine")
        sys.path.insert(0, str(stock))
        self.addCleanup(sys.path.remove, str(stock))
        self.assertTrue(os.path.realpath(os.environ["HERMES_HOME"]).startswith(os.path.realpath(self.home)))
        from hermes_state import SessionDB  # noqa: PLC0415 - stock's own writer, used to build a fixture in the TEMP home only

        db = SessionDB(db_path=pathlib.Path(self.home) / "state.db")
        parent = None
        for sid in chain:
            if parent is None:
                db.create_session(sid, "cli", model="m")
            else:
                db.end_session(parent, "compression")
                db.create_session(sid, "cli", model="m", parent_session_id=parent)
            parent = sid
        db.close()


class TurnVetoLineageTest(StockSessions):
    """🟢2 / R7."""

    def test_r7_a_chat_two_compactions_behind_the_on_id_is_vetoed_like_the_tool_hook_blocks_it(self):
        self.build_chain("hq-R", "hq-S", "hq-T")  # compacted R -> S -> T while plan mode was off: no plan_mode_links row exists
        self.plan.set_mode("hq-R", True)  # the app held the root id
        self.set_runtime("codex_app_server")  # a Codex selector appeared (another profile's config: the 409 never saw it)
        self.assertIsNotNone(self.pre_tool("terminal", session_id="hq-T", conversation_id="hq-R"), "the tool hook blocks (stock's conversation id is the root)")
        answer = self.llm(session_id="hq-T", parent_session_id="hq-S")  # stock's pre_llm_call kwargs: no conversation id, the direct parent only
        self.assertEqual(answer["action"], "block")
        self.assertIn("Codex", answer["message"])

    def test_the_lineage_is_walked_from_either_end(self):
        self.build_chain("a", "b", "c", "d")
        self.plan.set_mode("c", True)  # a middle id of the chain
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="d", parent_session_id="c")["action"], "block")
        self.assertEqual(self.llm(session_id="a")["action"], "block", "the walk also finds the later tips of a compacted session")

    def test_a_tool_sourced_chat_is_vetoed_through_its_rotation_root(self):
        """Stock's conversation id for a ``--source tool`` run is its rotation root (agent/prompt_cache_scope.py:62-70), which ``lineage()`` does not climb to."""
        stock = pathlib.Path(os.path.expanduser("~/.hermes/hermes-agent"))
        if not (stock / "hermes_state.py").exists():
            self.skipTest("stock Hermes is not on this machine")
        sys.path.insert(0, str(stock))
        self.addCleanup(sys.path.remove, str(stock))
        from hermes_state import SessionDB  # noqa: PLC0415 - fixture in the TEMP home only

        db = SessionDB(db_path=pathlib.Path(self.home) / "state.db")
        db.create_session("tool-A", "tool", model="m")
        db.end_session("tool-A", "compression")
        db.create_session("tool-B", "tool", model="m", parent_session_id="tool-A")
        db.end_session("tool-B", "compression")
        db.create_session("tool-C", "tool", model="m", parent_session_id="tool-B")
        db.close()
        self.assertIn("tool-A", self.plan.lineage_ids("tool-C"))
        self.plan.set_mode("tool-A", True)
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="tool-C", parent_session_id="tool-B")["action"], "block")

    def test_a_chat_of_another_lineage_is_not_vetoed(self):
        self.build_chain("a", "b", "c")
        self.plan.set_mode("elsewhere", True)
        self.set_runtime("codex_app_server")
        self.assertIsNone(self.llm(session_id="c", parent_session_id="b"))

    def test_without_a_codex_selector_the_lineage_chat_is_not_vetoed(self):
        self.build_chain("hq-R", "hq-S", "hq-T")
        self.plan.set_mode("hq-R", True)
        self.set_runtime("auto")
        self.assertIsNone(self.llm(session_id="hq-T", parent_session_id="hq-S"), "no veto, and no planning line either: that line is for the exact id")

    def test_an_unreadable_lineage_fails_closed_on_codex_and_never_raises(self):
        """M1 (t_22e12a97) reversed the old rule (judge by the given ids): with the lineage unreadable, any chat is possibly in plan mode, so on a
        Codex selector every turn is vetoed while plan mode is on anywhere; without one nothing is (third test below)."""
        self.plan.set_mode("old", True)
        self.set_runtime("codex_app_server")
        with mock.patch.object(self.plan, "lineage_ids", side_effect=RuntimeError("state.db is gone")):
            self.assertEqual(self.llm(session_id="new", parent_session_id="old")["action"], "block", "the parent id still counts")
            self.assertEqual(self.llm(session_id="never-on")["action"], "block", "the root is unknown: not provably outside plan mode")
        self.set_runtime("auto")
        with mock.patch.object(self.plan, "lineage_ids", side_effect=RuntimeError("state.db is gone")):
            self.assertIsNone(self.llm(session_id="never-on"), "no Codex selector: the tool hook covers the rest")

    def stock_errors(self):
        stock = pathlib.Path(os.environ.get("HERMES_AGENT_DIR", os.path.expanduser("~/.hermes/hermes-agent")))
        if not (stock / "persistence" / "core" / "errors.py").exists():
            self.skipTest("stock Hermes is not on this machine")
        sys.path.insert(0, str(stock))
        self.addCleanup(sys.path.remove, str(stock))
        from persistence.core import errors  # noqa: PLC0415 - stock's own exception classes
        return errors

    def test_a_lineage_read_failure_vetoes_a_codex_turn_even_when_plan_mode_is_on_only_via_the_root(self):
        """M1 (t_22e12a97): R -> S -> T, on via R only. Stock's real reader fails on an unreadable state.db (``chmod 000``) with StoreUnavailable; the
        root is then unknown, so the plugin cannot prove T is not in plan mode, and with a Codex selector in the config the turn must be vetoed."""
        self.stock_errors()
        self.build_chain("hq-R", "hq-S", "hq-T")
        self.plan.set_mode("hq-R", True)
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="hq-T", parent_session_id="hq-S")["action"], "block", "sanity: the lineage read works, the root's marker is found")
        state_db = pathlib.Path(self.home) / "state.db"
        state_db.chmod(0o000)
        self.addCleanup(self.restore_mode, state_db)
        try:
            with self.assertRaises(Exception) as raised:
                self.plan.lineage_ids("hq-T")  # stock's real reader, not a stub
            self.assertEqual(type(raised.exception).__name__, "StoreUnavailable")
            answer = self.llm(session_id="hq-T", parent_session_id="hq-S")
            message = self.plan.turn_block_message("hq-T", "", "hq-S")
        finally:
            state_db.chmod(0o600)
        self.assertEqual(answer and answer["action"], "block", "unknown lineage: not provably outside plan mode, so no Codex turn")
        self.assertIn("Codex", message)

    def test_a_lineage_store_contention_vetoes_a_codex_turn_even_when_plan_mode_is_on_only_via_the_root(self):
        errors = self.stock_errors()
        self.build_chain("hq-R", "hq-S", "hq-T")
        self.plan.set_mode("hq-R", True)
        self.set_runtime("codex_app_server")
        with mock.patch.object(self.plan, "lineage_ids", side_effect=errors.StoreContention("state.db is busy")):
            answer = self.llm(session_id="hq-T", parent_session_id="hq-S")
            self.assertEqual(answer and answer["action"], "block")
            self.assertIn("Codex", answer["message"])
            self.assertIn("Codex", self.plan.turn_block_message("hq-T", "", "hq-S"))

    def test_without_a_codex_selector_a_lineage_read_failure_vetoes_nothing(self):
        """No Codex selector: the tool hook covers every other runtime (plan_mode.py, turn_block_message), so a lineage error stays as it was: no veto."""
        errors = self.stock_errors()
        self.build_chain("hq-R", "hq-S", "hq-T")
        self.plan.set_mode("hq-R", True)
        self.set_runtime("auto")
        for error in (errors.StoreUnavailable("no state.db"), errors.StoreContention("state.db is busy")):
            with mock.patch.object(self.plan, "lineage_ids", side_effect=error):
                self.assertIsNone(self.llm(session_id="hq-T", parent_session_id="hq-S"), type(error).__name__)

    def test_with_a_broken_database_and_an_unlistable_marker_directory_the_turn_veto_still_vetoes(self):
        """QA's probe-dir: ``Path.glob`` swallowed the PermissionError and listed nothing, so the veto returned None (base vetoed)."""
        self.plan.set_mode("hq-R", True)
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        directory = self.plan.marker_dir()
        for mode in (0o300, 0o000):
            directory.chmod(mode)
            self.addCleanup(self.restore_mode, directory)
            try:
                answer = self.llm(session_id="hq-R")
            finally:
                directory.chmod(0o700)
            self.assertEqual((mode, answer and answer["action"]), (mode, "block"), "unknown is on: the veto runs")

    def test_with_a_broken_database_and_no_marker_directory_at_all_nothing_is_vetoed(self):
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        self.assertFalse(self.plan.marker_dir().exists())
        self.assertIsNone(self.llm(session_id="hq-R"))

    def test_a_hermes_with_no_plan_mode_chat_reads_no_lineage_and_no_config_for_any_turn(self):
        self.set_runtime(error=AssertionError("config read"))
        self.set_stored(error=AssertionError("stored route read"))
        with mock.patch.object(self.plan, "lineage_ids", side_effect=AssertionError("lineage read")):
            self.assertIsNone(self.llm(session_id="anything", parent_session_id="p"))

    def test_with_a_broken_database_a_marked_lineage_chat_is_still_vetoed_and_an_unmarked_one_is_not(self):
        self.build_chain("hq-R", "hq-S", "hq-T")
        self.plan.set_mode("hq-R", True)
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="hq-T", parent_session_id="hq-S")["action"], "block", "the root's marker is found through the lineage")
        self.assertIsNone(self.llm(session_id="bot-x"), "a chat with no marker is not stopped by a broken database")

    def test_lineage_ids_reads_stock_read_only_and_names_every_id(self):
        self.build_chain("R", "S", "T")
        before = (pathlib.Path(self.home) / "state.db").read_bytes()
        self.assertEqual(self.plan.lineage_ids("T"), ("R", "S", "T"))
        self.assertEqual(self.plan.lineage_ids("R"), ("R", "S", "T"))
        self.assertEqual(self.plan.lineage_ids("no-such-row"), ())
        self.assertEqual(self.plan.lineage_ids(""), ())
        self.assertEqual(self.plan.lineage_ids(None), ())
        self.assertEqual((pathlib.Path(self.home) / "state.db").read_bytes(), before, "reading the lineage writes nothing")

    def test_lineage_ids_raises_when_there_is_no_state_db_and_creates_none(self):
        self.build_chain("R")
        (pathlib.Path(self.home) / "state.db").unlink()
        with self.assertRaises(Exception):
            self.plan.lineage_ids("R")
        self.assertFalse((pathlib.Path(self.home) / "state.db").exists())


class MarkerRecheckTest(SafetyTest):
    """🟢4 / R4, round 2: the marker and the row change are ONE serialised step (BEGIN IMMEDIATE ... COMMIT), for ``on`` and for ``off``."""

    def row_and_marker(self, session_id):
        return self.plan.is_on(session_id), self.plan.marker_exists(session_id)

    def run_pair(self, on_pause=None, off_pause=None, session_id="race"):
        """One ``on`` thread and one ``off`` thread for the same chat. Pauses are injected INSIDE the marker write / removal (that is inside the
        transaction), and nothing else is patched."""
        started = threading.Barrier(2)
        real_write, real_remove = self.plan._write_marker, self.plan._remove_marker
        result = {}

        def write(sid):
            real_write(sid)
            if on_pause:
                on_pause()

        def remove(sid):
            if off_pause:
                off_pause()
            real_remove(sid)

        def do_on():
            started.wait()
            try:
                self.plan.set_mode(session_id, True)
            except Exception as exc:  # noqa: BLE001
                result["on"] = repr(exc)

        def do_off():
            started.wait()
            try:
                self.plan.turn_off(session_id)
            except Exception as exc:  # noqa: BLE001
                result["off"] = repr(exc)

        with mock.patch.object(self.plan, "_write_marker", write), mock.patch.object(self.plan, "_remove_marker", remove):
            threads = [threading.Thread(target=do_on), threading.Thread(target=do_off)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads), "a thread hung")
        return result

    def test_r4_an_off_that_lands_during_an_on_leaves_no_row_without_its_marker(self):
        """QA's probe: ``off`` commits right after ``on`` wrote its marker. The off now waits for ``on``'s write lock, so it runs after the whole ``on``."""
        released = threading.Event()
        pause = lambda: released.wait(0.3)  # noqa: E731 - the off thread is blocked on BEGIN IMMEDIATE meanwhile; the pause must not end it early
        result = self.run_pair(on_pause=pause)
        self.assertEqual(result, {}, "neither call fails")
        row, marker = self.row_and_marker("race")
        self.assertEqual(row, marker, "row on => marker present; row off => marker gone")

    def test_r4_an_on_that_waits_for_an_off_runs_wholly_after_it(self):
        """The other order: ``off`` holds the lock while it removes the markers; ``on`` starts meanwhile and waits for it."""
        self.plan.set_mode("race", True)
        released = threading.Event()
        result = self.run_pair(off_pause=lambda: released.wait(0.3))
        self.assertEqual(result, {})
        row, marker = self.row_and_marker("race")
        self.assertEqual(row, marker)

    def test_r4_one_thousand_random_interleavings_never_leave_a_row_without_its_marker(self):
        rng = random.Random(4)
        counts = {"row_on": 0, "row_off": 0}
        for round_number in range(1000):
            if round_number % 2:
                self.plan.set_mode("race", True)
            sleeps = [rng.random() * 0.002 for _ in range(2)]
            result = self.run_pair(on_pause=lambda: time.sleep(sleeps[0]), off_pause=lambda: time.sleep(sleeps[1]))
            self.assertEqual(result, {}, f"round {round_number}")
            row, marker = self.row_and_marker("race")
            self.assertEqual(row, marker, f"round {round_number}: row {row}, marker {marker}")
            counts["row_on" if row else "row_off"] += 1
            self.plan.turn_off("race")
        self.assertEqual(sum(counts.values()), 1000)
        self.assertGreater(counts["row_on"], 0)
        self.assertGreater(counts["row_off"], 0, f"both orders happened: {counts}")

    def test_the_marker_is_what_blocks_when_the_database_fails_after_the_race(self):
        self.run_pair(on_pause=lambda: time.sleep(0.2))
        if not self.plan.is_on("race"):
            self.plan.set_mode("race", True)
        self.assertTrue(self.plan.marker_exists("race"))
        self.corrupt_database()
        self.assertIn("Plan mode could not be checked", self.pre_tool("terminal", session_id="race", conversation_id="race"))

    def test_the_race_that_ends_with_the_row_on_blocks_terminal_after_the_database_breaks(self):
        """The order of QA's probe, made certain: ``on`` is the last to commit, then the database breaks."""
        released = threading.Event()
        started = threading.Event()
        real_write = self.plan._write_marker

        def write(sid):
            real_write(sid)
            started.set()
            released.wait(5)

        with mock.patch.object(self.plan, "_write_marker", write):
            on_thread = threading.Thread(target=lambda: self.plan.set_mode("race", True))
            on_thread.start()
            self.assertTrue(started.wait(5))
            off_thread = threading.Thread(target=lambda: self.plan.turn_off("race"))
            off_thread.start()
            time.sleep(0.2)  # the off is waiting for the write lock that the on holds
            released.set()
            on_thread.join(10)
            off_thread.join(10)
        self.assertFalse(on_thread.is_alive() or off_thread.is_alive())
        row, marker = self.row_and_marker("race")
        self.assertEqual(row, marker)
        self.plan.set_mode("race", True)  # whatever order it took, the end state we check is: on
        self.corrupt_database()
        self.assertIsNotNone(self.pre_tool("terminal", session_id="race", conversation_id="race"))

    def test_when_the_marker_cannot_be_written_the_put_is_503_with_no_row_and_no_marker(self):
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError(28, "No space left on device")):
            response = self.http.put(f"{self.base}/race", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "store_unavailable")
        self.assertFalse(self.plan.is_on("race"), "no row without a marker")
        self.assertEqual(self.http.get(f"{self.base}/race").json(), {"on": False, "since": None})
        self.assertEqual(self.marker_files(), [])

    def test_a_row_that_was_already_on_stays_on_with_its_since_when_a_second_on_cannot_write_its_marker(self):
        self.plan.set_mode("sess-1", True)
        first = self.plan.get_mode("sess-1")
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError(28, "No space left on device")):
            response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.plan.get_mode("sess-1"), first, "a chat that was on stays on (it keeps blocking), with its first since")
        self.assertTrue(self.plan.marker_exists("sess-1"))

    def test_a_failed_re_on_keeps_the_marker_of_a_chat_that_was_already_on(self):
        """Mutant G7 (``if wrote and not existed`` -> ``if wrote``): a re-on whose UPSERT fails must not strip the marker of a chat that was on."""
        self.plan.set_mode("g7", True)
        with closing(sqlite3.connect(self.plan.ticket_meta.db_path())) as conn:
            conn.execute("CREATE TRIGGER no_update BEFORE UPDATE ON plan_mode BEGIN SELECT RAISE(ABORT, 'test'); END")
            conn.commit()
        with self.assertRaises(sqlite3.Error):
            self.plan.set_mode("g7", True)
        self.assertTrue(self.plan.is_on("g7"))
        self.assertTrue(self.plan.marker_exists("g7"), "the chat was on, so its marker stays")
        self.corrupt_database()
        self.assertIsNotNone(self.pre_tool("terminal", session_id="g7", conversation_id="g7"), "after a DB break the marker still blocks terminal")

    def test_an_off_whose_marker_removal_fails_rolls_back_the_rows_and_restores_the_markers_it_removed(self):
        self.plan.set_mode("A", True)
        self.plan.copy_state("A", "B")
        self.assertTrue(self.plan.marker_exists("B"))
        real_remove = self.plan._remove_marker

        def failing_on_the_second(sid):
            if sid not in self.removed_first:
                self.removed_first.append(sid)
                if len(self.removed_first) == 1:
                    return real_remove(sid)
            raise OSError(5, "Input/output error")

        self.removed_first = []
        with mock.patch.object(self.plan, "_remove_marker", failing_on_the_second):
            response = self.http.put(f"{self.base}/A", json={"on": False})
        self.assertEqual(response.status_code, 503)
        self.assertTrue(self.plan.is_on("A") and self.plan.is_on("B"), "the rows are back: the chat stays on")
        self.assertTrue(self.plan.marker_exists("A") and self.plan.marker_exists("B"), "the marker removed before the failure is written again")
        again = self.http.put(f"{self.base}/B", json={"on": False})
        self.assertEqual(again.status_code, 200, "the retry clears it")
        self.assertEqual(self.marker_files(), [])

    def test_a_marker_that_cannot_be_restored_after_a_failed_off_is_logged(self):
        self.plan.set_mode("A", True)
        self.plan.copy_state("A", "B")
        order = []
        real_remove = self.plan._remove_marker

        def remove(sid):
            order.append(sid)
            if len(order) == 1:
                return real_remove(sid)
            raise OSError(5, "Input/output error")

        with mock.patch.object(self.plan, "_remove_marker", remove), mock.patch.object(self.plan, "_write_marker", side_effect=OSError(28, "No space")):
            with self.assertLogs("positronick.plan_mode", level="ERROR") as logs:
                with self.assertRaises(OSError):
                    self.plan.turn_off("A")
        self.assertIn("no marker", "\n".join(logs.output))
        self.assertTrue(self.plan.is_on("A"), "the rows are back")

    def test_off_removes_its_markers_before_the_commit_never_after(self):
        """The root of the race: no marker may be removed once the transaction has committed."""
        self.plan.set_mode("sess-1", True)
        events = []
        real_connect = self.plan.ticket_meta.connect
        real_remove = self.plan._remove_marker

        class Spy:
            def __init__(self, conn):
                self._conn = conn

            def __enter__(self):
                self._conn.__enter__()
                return self

            def __exit__(self, *exc):
                result = self._conn.__exit__(*exc)
                events.append("commit")
                return result

            def __getattr__(self, name):
                return getattr(self._conn, name)

        with mock.patch.object(self.plan.ticket_meta, "connect", lambda *a, **k: Spy(real_connect(*a, **k))), \
                mock.patch.object(self.plan, "_remove_marker", lambda sid: (events.append("remove"), real_remove(sid))[1]):
            self.plan.turn_off("sess-1")
        self.assertEqual(events, ["remove", "commit"])

    def test_on_looks_at_the_row_inside_the_write_lock(self):
        """The marker write and the row are inside the write lock, so the first statement on the connection takes it."""
        statements = []
        real_connect = self.plan.ticket_meta.connect

        class Spy:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                statements.append(" ".join(sql.split())[:40])
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def __enter__(self):
                self._conn.__enter__()
                return self

            def __exit__(self, *exc):
                return self._conn.__exit__(*exc)

        with mock.patch.object(self.plan.ticket_meta, "connect", lambda *a, **k: Spy(real_connect(*a, **k))):
            self.plan.set_mode("sess-1", True)
        first_write = next(i for i, sql in enumerate(statements) if sql.startswith("INSERT INTO plan_mode"))
        self.assertIn("BEGIN IMMEDIATE", statements)
        self.assertLess(statements.index("BEGIN IMMEDIATE"), first_write)
        self.assertEqual(statements[0], "BEGIN IMMEDIATE", "nothing is read before the write lock is held")

    def test_an_on_without_a_race_still_writes_the_marker_once(self):
        calls = []
        real = self.plan._write_marker
        with mock.patch.object(self.plan, "_write_marker", lambda sid: (calls.append(sid), real(sid))[1]):
            self.plan.set_mode("sess-1", True)
        self.assertEqual(calls, ["sess-1"])
        self.assertTrue(self.plan.marker_exists("sess-1"))


class NoPathIn503Test(SafetyTest):
    """🔵6 / R6."""

    def test_the_marker_503_names_no_local_path_and_the_log_does(self):
        directory = self.plan.marker_dir()
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o500)
        self.addCleanup(self.restore_mode, directory)
        with self.assertLogs("positronick.plugin_api", level="WARNING") as logs:
            response = self.http.put(f"{self.base}/nodisk", json={"on": True})
        directory.chmod(0o700)
        self.assertEqual(response.status_code, 503)
        body = response.text
        self.assertEqual(response.json()["error"], "store_unavailable")
        for leak in (self.home, "plan-on", "Errno", "Permission denied", "/"):
            self.assertNotIn(leak, response.json()["detail"], leak)
        self.assertIn("plan-on", "\n".join(logs.output), "the path goes to the server log")
        self.assertNotIn(self.home, body)

    def test_the_database_503_on_put_and_get_names_no_path_and_the_log_does(self):
        error = sqlite3.OperationalError(f"unable to open database file: {self.home}/plugin-data/positronick/data.db")
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=error):
            with self.assertLogs("positronick.plugin_api", level="WARNING") as logs:
                put = self.http.put(f"{self.base}/sess-1", json={"on": True})
                got = self.http.get(f"{self.base}/sess-1")
        for response in (put, got):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["error"], "store_unavailable")
            self.assertNotIn(self.home, response.text)
            self.assertNotIn("data.db", response.text)
        self.assertIn(f"{self.home}/plugin-data", "\n".join(logs.output))
        for wording in ("could not be written", "could not be read"):
            self.assertIn(wording, "\n".join(logs.output), f"both routes log: {wording}")


if __name__ == "__main__":
    unittest.main()
