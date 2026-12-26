"""v0.5 memory review, C1: a record Hermes refused for the MEMORY BUDGET is not re-judged every sweep.

The judge is the same FAKE ``agent.auxiliary_client`` as in test_memory_review_judge.py (whose fixtures this file
reuses); the memory code is the real Hermes one on a TEMP HERMES_HOME, so "over budget" is Hermes's own refusal
(``tools.memory_tool_store.FAILURE_CLASS == "over_budget"``), not a message this file made up.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_memory_review*.py' -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run that could write into the live ~/.hermes)
import json
import sqlite3
import unittest
from contextlib import closing

from test_memory_review import mt, snapshot  # noqa: F401 - fixtures
from test_memory_review_judge import JudgeCase

FILLER = "Filler " + "x" * 2100  # leaves the 2200-char memory file with ~60 chars of room
SMALL = ["Lives in Rome", "Likes tea in the morning"]
BIG_ADDITION = "Prefers coffee " + "y" * 200  # the judge-bound patch below grows the entry by ~200 chars: over budget


class BudgetCase(JudgeCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.script = ["APPLY: the coffee line replaces the tea line"]
        self.seed(SMALL + [FILLER])

    def stage_over_budget(self):
        return self.stage(self.patch_payload("Likes tea in the morning", BIG_ADDITION))

    def free_room(self):
        self.seed(SMALL + ["Filler"])  # memory changed: plenty of room now

    def held_reasons(self, result):
        return [h["reason"] for h in result["held"]]


class BudgetHoldTest(BudgetCase):
    def test_1_a_budget_refusal_is_not_judged_again_while_memory_is_unchanged(self):
        record = self.stage_over_budget()
        first = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 1, "the first sweep asks the judge")
        (decision,) = first["decided"]
        self.assertEqual((decision["verdict"], decision["pending_id"]), ("failed", record["id"]))
        self.assertIn("chars", decision["reason"], "Hermes's own over-budget error")
        (row,) = self.rows()
        self.assertTrue(row["hold_hash"], "the failed row carries a fingerprint of the memory it failed on")
        memory_before, rows_before = self.read_bytes(), self.rows()
        for _ in range(3):  # three more sweeps, as the app would run every 15 minutes
            again = self.mr.sweep("bot")
            self.assertEqual(again["decided"], [])
            self.assertEqual(again["held"], [{"pending_id": record["id"], "reason": "memory full: waiting for room"}])
        self.assertEqual(len(self.calls), 1, "no further judge call while the memory is unchanged")
        self.assertEqual(self.pending_ids(), [record["id"]], "the record is still staged")
        self.assertEqual(self.read_bytes(), memory_before)
        self.assertEqual(self.rows(), rows_before, "a held record writes no row")

    def test_2_when_memory_changes_the_record_is_judged_and_applied_again_on_the_same_row(self):
        record = self.stage_over_budget()
        (failed,) = self.mr.sweep("bot")["decided"]
        self.assertEqual(self.mr.sweep("bot")["decided"], [])
        self.assertEqual(len(self.calls), 1)
        self.free_room()
        result = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2, "memory changed: the rules and the judge run again")
        self.assertIn("Likes tea in the morning", self.user_message(1), "and the judge sees the memory as it is now")
        (decision,) = result["decided"]
        self.assertEqual((decision["verdict"], decision["rule"]), ("applied", "judge"))
        self.assertEqual(decision["decision_id"], failed["decision_id"], "a retried failure reuses its row")
        self.assertEqual(self.pending_ids(), [])
        self.assertEqual(self.entries(), ["Lives in Rome", BIG_ADDITION, "Filler"])
        (row,) = self.rows()
        self.assertEqual(row["verdict"], "applied")
        self.assertIsNone(row["hold_hash"], "an applied row holds nothing")

    def test_3_a_change_that_does_not_make_room_is_judged_once_more_then_held_on_the_new_memory(self):
        record = self.stage_over_budget()
        self.mr.sweep("bot")
        self.seed(SMALL + [FILLER.replace("x", "z")])  # same size, other text: still full, but the fingerprint differs
        second = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([d["verdict"] for d in second["decided"]], ["failed"])
        third = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2, "held again, on the new fingerprint")
        self.assertEqual(self.held_reasons(third), ["memory full: waiting for room"])
        self.assertEqual(len(self.rows()), 1)

    def test_4_an_adds_only_record_over_budget_is_judged_once_then_held_without_re_running_anything(self):
        self.seed(SMALL + [FILLER])
        record = self.stage(self.patch_payload("Likes tea", "Likes strong black tea " + "w" * 200))  # only adds: the judge (I1)
        first = self.mr.sweep("bot")
        (decision,) = first["decided"]
        self.assertEqual((decision["verdict"], decision["rule"]), ("failed", "judge"))
        self.assertEqual(len(self.calls), 1, "only adds: it goes to the judge, there is no rule that applies it")
        (row,) = self.rows()
        self.assertTrue(row["hold_hash"])
        calls_to_rules = []
        original = self.mr._decide_by_rules
        self.mr._decide_by_rules = lambda *a: calls_to_rules.append(1) or original(*a)
        try:
            again = self.mr.sweep("bot")
        finally:
            self.mr._decide_by_rules = original
        self.assertEqual(self.held_reasons(again), ["memory full: waiting for room"])
        self.assertEqual(calls_to_rules, [], "held before the rules, too")
        self.assertEqual(len(self.calls), 1, "and before the judge")
        self.free_room()
        retried = self.mr.sweep("bot")
        self.assertEqual([(d["verdict"], d["rule"]) for d in retried["decided"]], [("applied", "judge")])
        self.assertEqual(len(self.calls), 2, "memory changed: asked again")

    def test_5_the_hold_is_per_record_and_per_target(self):
        stuck = self.stage_over_budget()
        self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 1)
        self.seed(["Likes quiet", "Has a cat"], target="user")  # the user file is another target, with room
        other = self.stage(self.patch_payload("Has a cat", "Has two dogs", target="user"))
        self.script = ["APPLY: fine"]
        result = self.mr.sweep("bot")
        self.assertEqual(self.held_reasons(result), ["memory full: waiting for room"])
        self.assertEqual([(d["pending_id"], d["verdict"]) for d in result["decided"]], [(other["id"], "applied")])
        self.assertEqual(len(self.calls), 2, "only the new record reached the judge")

    def test_6_a_dry_run_honours_the_hold_and_writes_nothing(self):
        record = self.stage_over_budget()
        self.mr.sweep("bot")
        snap = snapshot(self.root)
        dry = self.mr.sweep("bot", dry_run=True)
        self.assertEqual(dry["decided"], [])
        self.assertEqual(self.held_reasons(dry), ["memory full: waiting for room"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(snapshot(self.root), snap)

    def test_7_the_fingerprint_follows_the_entries_and_the_limit(self):
        fingerprint = self.mr._memory_fingerprint
        self.assertEqual(fingerprint(["a", "b"], 2200), fingerprint(["a", "b"], 2200))
        self.assertNotEqual(fingerprint(["a", "b"], 2200), fingerprint(["a", "c"], 2200))
        self.assertNotEqual(fingerprint(["a", "b"], 2200), fingerprint(["b", "a"], 2200))
        self.assertNotEqual(fingerprint(["a", "b"], 2200), fingerprint(["a", "b"], 3000), "a raised limit makes room too")
        self.assertNotEqual(fingerprint(["a", "b"], 2200), fingerprint(["a\nb"], 2200))


class OtherFailuresTest(BudgetCase):
    """A refusal that is not the budget leaves no hold: the record is judged again, as before this change."""

    def _stage_and_fail_with(self, result_or_exc, before_sweep=None):
        record = self.stage(self.patch_payload("Likes tea in the morning", "Prefers coffee"))
        original = mt.apply_memory_pending

        def fake(payload, store):
            if isinstance(result_or_exc, BaseException):
                raise result_or_exc
            return result_or_exc

        mt.apply_memory_pending = fake
        try:
            if before_sweep is not None:
                before_sweep()  # staging itself sets Hermes's class, so a stale one is planted after it
            return record, self.mr.sweep("bot")
        finally:
            mt.apply_memory_pending = original

    def test_8_an_exception_in_hermes_apply_is_judged_again_next_sweep(self):
        record, first = self._stage_and_fail_with(OSError("disk full"))
        self.assertEqual([d["verdict"] for d in first["decided"]], ["failed"])
        (row,) = self.rows()
        self.assertIsNone(row["hold_hash"])
        second = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2, "asked again: nothing about this failure says the memory must change")
        self.assertEqual([d["verdict"] for d in second["decided"]], ["applied"], "and this time Hermes applied it")
        self.assertEqual(len(self.rows()), 1, "on the same row")

    def test_9_a_refusal_hermes_does_not_class_as_over_budget_is_judged_again_next_sweep(self):
        record, first = self._stage_and_fail_with({"success": False, "error": "Hermes said no"})
        self.assertEqual((first["decided"][0]["verdict"], first["decided"][0]["reason"]), ("failed", "Hermes said no"))
        self.assertIsNone(self.rows()[0]["hold_hash"])
        self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2)

    def test_9b_an_error_text_that_says_budget_is_not_enough_without_hermes_class(self):
        """The class is read from Hermes's FAILURE_CLASS, never guessed from the message."""
        text = "Memory at 2,150/2,200 chars; adding this entry would exceed the limit by 5 chars (over budget)"
        record, first = self._stage_and_fail_with({"success": False, "error": text})
        self.assertEqual(first["decided"][0]["verdict"], "failed")
        self.assertIsNone(self.rows()[0]["hold_hash"])
        self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2)

    def test_9c_a_stale_over_budget_class_left_in_the_context_does_not_leak_into_a_later_failure(self):
        from tools import memory_tool_store
        token = None

        def plant():
            nonlocal token
            token = memory_tool_store.FAILURE_CLASS.set("over_budget")  # as if an earlier Hermes call left it

        try:
            record, first = self._stage_and_fail_with({"success": False, "error": "Hermes said no"}, before_sweep=plant)
            self.assertEqual(first["decided"][0]["verdict"], "failed")
            self.assertIsNone(self.rows()[0]["hold_hash"], "the class is cleared before the apply, so this is not a budget hold")
            self.assertEqual(memory_tool_store.FAILURE_CLASS.get(), "over_budget", "and the caller's value is put back")
        finally:
            if token is not None:
                memory_tool_store.FAILURE_CLASS.reset(token)

    def test_10_when_memory_changed_so_the_record_went_stale_it_is_rejected_not_held(self):
        record = self.stage_over_budget()
        self.mr.sweep("bot")
        self.seed(["Lives in Rome", "Lives in Milan"])  # the pinned entry is gone
        result = self.mr.sweep("bot")
        (decision,) = result["decided"]
        self.assertEqual((decision["verdict"], decision["rule"]), ("rejected", "stale"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.pending_ids(), [])


class SchemaV5Test(BudgetCase):
    def test_11_a_v4_database_gets_the_column_and_its_old_failed_rows_hold_nothing(self):
        self.stage_over_budget()
        self.mr.sweep("bot")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:  # rebuild the v4 table, without hold_hash
            conn.executescript("""
                ALTER TABLE memory_review_log RENAME TO v5_log;
                CREATE TABLE memory_review_log (decision_id TEXT PRIMARY KEY, profile TEXT NOT NULL, pending_id TEXT NOT NULL,
                    target TEXT NOT NULL, created_at REAL, decided_at REAL NOT NULL,
                    verdict TEXT NOT NULL CHECK (verdict IN ('applied', 'rejected', 'failed')), rule TEXT, reason TEXT,
                    payload_json TEXT NOT NULL, before_json TEXT, after_json TEXT, undone_at REAL);
                INSERT INTO memory_review_log SELECT decision_id, profile, pending_id, target, created_at, decided_at,
                    verdict, rule, reason, payload_json, before_json, after_json, undone_at FROM v5_log;
                DROP TABLE v5_log;
                DELETE FROM schema_version WHERE v >= 5;  -- the later versions too: MAX(v) must drop below 5 for the v5 step to run again
            """)
            conn.commit()
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_review_log)")}
            self.assertIn("hold_hash", columns)
            self.assertEqual(conn.execute("SELECT MAX(v) FROM schema_version").fetchone()[0], 7)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_review_log").fetchone()[0], 1, "the row survived")
        self.assertIsNone(self.rows()[0]["hold_hash"])
        self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 2, "a failed row from before v5 has no fingerprint: judged again, as before")
        self.assertTrue(self.rows()[0]["hold_hash"], "and now it has one")

    def test_12_running_the_upgrade_twice_is_harmless(self):
        self.meta.init_db()
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual([row[1] for row in conn.execute("PRAGMA table_info(memory_review_log)")].count("hold_hash"), 1)


if __name__ == "__main__":
    unittest.main()
