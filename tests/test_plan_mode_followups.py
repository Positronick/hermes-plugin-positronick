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
import sys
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

    def test_an_unreadable_lineage_falls_back_to_the_given_ids_and_never_raises(self):
        self.plan.set_mode("old", True)
        self.set_runtime("codex_app_server")
        with mock.patch.object(self.plan, "lineage_ids", side_effect=RuntimeError("state.db is gone")):
            self.assertEqual(self.llm(session_id="new", parent_session_id="old")["action"], "block", "the parent id still counts")
            self.assertIsNone(self.llm(session_id="never-on"))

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
    """🟢4 / R4."""

    def racing_write_marker(self, session_id, then_fail=False):
        """A ``_write_marker`` that lets an ``off`` for the same chat land right after the marker was written (the probe's R4).
        With ``then_fail`` the second write (``on``'s recheck after the commit) raises before it writes anything."""
        real = self.plan._write_marker
        calls = []

        def racing(sid):
            calls.append(sid)
            if sid == session_id and len(calls) == 1:
                real(sid)
                self.assertTrue(self.plan.turn_off(session_id), "the off lands inside the on")
            elif then_fail:
                raise OSError(28, "No space left on device")
            else:
                real(sid)

        return racing, calls

    def test_r4_an_off_that_lands_during_an_on_leaves_no_row_without_its_marker(self):
        racing, calls = self.racing_write_marker("race")
        with mock.patch.object(self.plan, "_write_marker", racing):
            answer = self.plan.set_mode("race", True)
        self.assertEqual(answer["on"], True)
        self.assertTrue(self.plan.is_on("race"))
        self.assertTrue(self.plan.marker_exists("race"), "the marker is written again after the row commits")
        self.assertEqual(calls, ["race", "race"])

    def test_the_marker_is_what_blocks_when_the_database_fails_afterwards(self):
        racing, _ = self.racing_write_marker("race")
        with mock.patch.object(self.plan, "_write_marker", racing):
            self.plan.set_mode("race", True)
        self.corrupt_database()
        self.assertIn("Plan mode could not be checked", self.pre_tool("terminal", session_id="race", conversation_id="race"))

    def test_when_the_marker_cannot_be_written_again_the_new_row_is_rolled_back_and_the_put_is_503(self):
        racing, _ = self.racing_write_marker("race", then_fail=True)
        with mock.patch.object(self.plan, "_write_marker", racing):
            response = self.http.put(f"{self.base}/race", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "store_unavailable")
        self.assertFalse(self.plan.is_on("race"), "no row without a marker")
        self.assertEqual(self.http.get(f"{self.base}/race").json(), {"on": False, "since": None})
        self.assertEqual(self.marker_files(), [])

    def test_a_row_that_was_already_on_is_not_rolled_back_when_the_marker_cannot_be_written_again(self):
        self.plan.set_mode("sess-1", True)
        first = self.plan.get_mode("sess-1")
        real = self.plan._write_marker
        calls = []

        def vanishing(sid):  # the marker is gone again right after the second ``on`` wrote it, and writing it a third time fails
            calls.append(sid)
            if len(calls) == 1:
                real(sid)
                self.plan._remove_marker(sid)
            else:
                raise OSError(28, "No space left on device")

        with mock.patch.object(self.plan, "_write_marker", vanishing):
            response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.plan.get_mode("sess-1"), first, "a chat that was on stays on (it keeps blocking), with its first since")

    def test_a_failed_rollback_is_logged_and_the_put_is_still_503(self):
        racing, calls = self.racing_write_marker("race", then_fail=True)
        real_connection = self.plan._connection

        def failing_after_the_recheck():
            if len(calls) >= 2:  # the row is committed and the marker write failed: the rollback's own connection fails
                raise sqlite3.OperationalError("database is locked")
            return real_connection()

        with mock.patch.object(self.plan, "_write_marker", racing), mock.patch.object(self.plan, "_connection", failing_after_the_recheck):
            with self.assertLogs("positronick.plan_mode", level="ERROR") as logs:
                response = self.http.put(f"{self.base}/race", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertIn("no marker", "\n".join(logs.output))

    def test_a_marker_that_cannot_be_written_first_leaves_the_database_untouched(self):
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError(28, "No space left on device")):
            with mock.patch.object(self.plan, "_connection", side_effect=AssertionError("the database was opened")):
                with self.assertRaises(OSError):
                    self.plan.set_mode("sess-1", True)
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_on_looks_at_the_row_inside_the_write_lock(self):
        """``had_row`` must be the state after any ``off`` that landed first, so the first statement on the connection takes the write lock."""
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
