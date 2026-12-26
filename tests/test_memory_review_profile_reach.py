"""R1: the memory-review routes serve only the profile they run in, and a call stops calling the judge after 25 s.

Hermes runs a bot's plugin code in that bot's own plugin host (PLG-3) and strips ``?profile=`` on the way, so the plugin
must name its profile itself: an empty ``profile`` is the active one, any other valid name is ``WrongProfile`` (the route
answers 400 ``wrong_profile``), and an undo of another profile's row is refused. Everything runs against a temp
HERMES_HOME; the active profile is patched (``self.active``, see ``ReviewCase.setUp``) and the judge is a stub: no model.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_memory_review_profile_reach.py' -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run that could write into the live ~/.hermes)
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_memory_review_judge import JudgeCase  # noqa: E402
from test_memory_review import snapshot  # noqa: E402


class ProfileReachCase(JudgeCase):
    """``self.active`` is "bot". "default" is the root home, "other" another named profile."""

    def setUp(self):
        super().setUp()
        self.seed(["Lives in Rome", "Likes tea in the morning"], profile="bot")
        self.seed(["Lives in Rome", "Likes tea in the morning"], profile="other")
        self.seed(["Lives in Rome", "Likes tea in the morning"], profile="default")

    def stage_tea(self, profile):
        return self.stage(self.patch_payload("Likes tea", "Likes strong tea"), profile=profile)


class ActiveProfileTest(ProfileReachCase):
    def test_1_an_empty_profile_means_the_active_one(self):
        record = self.stage_tea("bot")
        other = self.stage_tea("other")
        default_before = (snapshot(self.home("default") / "memories"), snapshot(self.home("default") / "pending"))
        other_before = snapshot(self.home("other"))
        result = self.mr.sweep("", judge=self.apply_judge)
        self.assertEqual((result["profile"], [d["pending_id"] for d in result["decided"]]), ("bot", [record["id"]]))
        self.assertEqual(self.entries("bot"), ["Lives in Rome", "Likes strong tea in the morning"])
        self.assertEqual(self.pending_ids("other"), [other["id"]])
        self.assertEqual(snapshot(self.home("other")), other_before)
        self.assertEqual((snapshot(self.home("default") / "memories"), snapshot(self.home("default") / "pending")),
                         default_before, "the root home is another profile here: untouched")
        # the route with no ?profile= at all, and the explicit name of the active profile, mean the same
        self.stage(self.remove_payload("Lives in Rome"), profile="bot", pin=False)  # a legacy record: a rule rejects it, no judge
        self.assertEqual(self.http.post(f"{self.base}/sweep").json()["profile"], "bot")
        self.assertEqual(self.http.post(f"{self.base}/sweep", params={"profile": "bot"}).json()["profile"], "bot")
        self.assertEqual(self.http.post(f"{self.base}/sweep", params={"profile": " BOT "}).json()["profile"], "bot")
        # log too
        rows = self.http.get(f"{self.base}/log").json()["rows"]
        self.assertEqual({row["profile"] for row in rows}, {"bot"})
        self.assertEqual([row["profile"] for row in self.mr.log()], ["bot"] * len(rows))

    def test_1b_the_root_home_serves_as_default(self):
        record = self.stage_tea("default")
        other_before = snapshot(self.home("other"))
        with self.serving("default"):
            result = self.mr.sweep("", judge=self.apply_judge)
            self.assertEqual((result["profile"], [d["pending_id"] for d in result["decided"]]), ("default", [record["id"]]))
            self.assertEqual(self.mr.sweep("DEFAULT")["profile"], "default")
        self.assertEqual(snapshot(self.home("other")), other_before)

    def test_1c_a_home_that_is_not_a_named_profile_cannot_be_reviewed(self):
        self.stage_tea("bot")
        before = snapshot(self.root)
        for name in ("custom", "", None, "Bad Name"):
            with self.serving(name):
                for call in (lambda: self.mr.sweep(""), lambda: self.mr.sweep("bot"), lambda: self.mr.log("")):
                    with self.assertRaises(self.mr.Unavailable, msg=repr(name)):
                        call()
                response = self.http.post(f"{self.base}/sweep")
                self.assertEqual(response.status_code, 503, repr(name))
                self.assertEqual(self.http.get(f"{self.base}/log").status_code, 503)
        self.assertEqual(snapshot(self.root), before, "nothing was written")

    def test_1d_a_process_that_is_not_hermes_cannot_name_its_profile(self):
        with mock.patch.dict(sys.modules, {"hermes_cli.profiles": None}):  # the import fails
            with self.assertRaises(self.mr.Unavailable):
                self.mr.active_profile()


class WrongProfileTest(ProfileReachCase):
    def test_2_another_profile_raises_wrong_profile_and_the_route_answers_400(self):
        self.stage_tea("bot")
        self.stage_tea("default")
        self.stage_tea("other")
        before = snapshot(self.root)
        for name in ("default", "DEFAULT", "other", " other "):
            with self.assertRaises(self.mr.WrongProfile, msg=name):
                self.mr.sweep(name)
            with self.assertRaises(self.mr.WrongProfile, msg=name):
                self.mr.sweep(name, dry_run=True)
            with self.assertRaises(self.mr.WrongProfile, msg=name):
                self.mr.log(name)
            for method, path in (("post", "/sweep"), ("post", "/sweep?dry_run=1"), ("get", "/log")):
                response = getattr(self.http, method)(self.base + path + ("&" if "?" in path else "?") + f"profile={name.strip()}")
                self.assertEqual(response.status_code, 400, (name, path))
                body = response.json()
                self.assertEqual((body["ok"], body["error"]), (False, "wrong_profile"), (name, path))
                self.assertIn("bot", body["detail"])
        self.assertEqual(snapshot(self.root), before, "a refused call wrote nothing anywhere, not even the database")

    def test_2b_wrong_profile_is_a_bad_profile_and_a_value_error(self):
        # the existing handlers (BadProfile -> 400, ValueError -> 400) still catch it if the new branch is ever missed
        self.assertTrue(issubclass(self.mr.WrongProfile, self.mr.BadProfile))
        self.assertTrue(issubclass(self.mr.WrongProfile, ValueError))

    def test_2c_a_malformed_name_is_still_a_bad_profile_not_a_wrong_one(self):
        for bad in ("../other", "a/b", "x" * 65, "-x"):
            with self.assertRaises(self.mr.BadProfile) as raised:
                self.mr.sweep(bad)
            self.assertNotIsInstance(raised.exception, self.mr.WrongProfile, bad)
            response = self.http.post(f"{self.base}/sweep", params={"profile": bad})
            self.assertEqual(response.status_code, 400)
            self.assertNotEqual(response.json()["error"], "wrong_profile")

    def test_3_a_direct_call_for_another_profile_changes_nothing_under_its_home(self):
        """The gap in v0.5: the function itself swept another profile inside this process, with this process's secrets."""
        self.stage_tea("other")
        self.stage(self.remove_payload("Lives in Rome"), profile="other", pin=False)
        other_before = snapshot(self.home("other"))
        everything_before = snapshot(self.root)
        calls_before = len(self.calls)
        with self.assertRaises(self.mr.WrongProfile):
            self.mr.sweep("other", judge=self.apply_judge)
        with self.assertRaises(self.mr.WrongProfile):
            self.mr.sweep(profile="other")
        self.assertEqual(snapshot(self.home("other")), other_before, "byte for byte")
        self.assertEqual(snapshot(self.root), everything_before)
        self.assertEqual(len(self.pending_ids("other")), 2)
        self.assertEqual(len(self.calls), calls_before, "no judge call was made for it")
        # and the same name is served by the process that runs for it
        with self.serving("other"):
            self.assertEqual(len(self.mr.sweep("other", judge=self.apply_judge)["decided"]), 2)


class UndoReachTest(ProfileReachCase):
    def applied_row(self, profile):
        self.stage_tea(profile)
        with self.serving(profile):
            (decision,) = self.mr.sweep("", judge=self.apply_judge)["decided"]
        return decision["decision_id"]

    def test_4_undo_of_another_profiles_row_is_refused_and_writes_nothing(self):
        decision_id = self.applied_row("default")
        self.assertEqual(self.entries("default"), ["Lives in Rome", "Likes strong tea in the morning"])
        memory_before = self.read_bytes("default")
        everything_before = snapshot(self.root)
        rows_before = self.rows()
        result = self.mr.undo(decision_id)  # this process serves "bot"
        self.assertEqual(result, {"ok": False, "error": "this change belongs to another bot; open it there",
                                  "before": ["Likes tea in the morning"]})
        self.assertEqual(self.read_bytes("default"), memory_before, "memory is byte-identical")
        self.assertEqual(snapshot(self.root), everything_before, "no file under any home or the database changed")
        self.assertEqual(self.rows(), rows_before)
        self.assertIsNone(self.rows()[0]["undone_at"])
        route = self.http.post(f"{self.base}/undo/{decision_id}")
        self.assertEqual(route.status_code, 200)
        self.assertFalse(route.json()["ok"])
        self.assertEqual(route.json()["before"], ["Likes tea in the morning"])
        self.assertEqual(self.read_bytes("default"), memory_before)
        # the profile it belongs to can still undo it
        with self.serving("default"):
            self.assertEqual(self.mr.undo(decision_id), {"ok": True})
        self.assertEqual(self.entries("default"), ["Lives in Rome", "Likes tea in the morning"])

    def test_4b_undo_of_the_active_profiles_own_row_still_works(self):
        decision_id = self.applied_row("bot")
        self.assertEqual(self.http.post(f"{self.base}/undo/{decision_id}").json(), {"ok": True})
        self.assertEqual(self.entries("bot"), ["Lives in Rome", "Likes tea in the morning"])

    def test_4c_the_profile_check_does_not_hide_the_other_refusals(self):
        self.assertEqual(self.mr.undo("0" * 32), {"ok": False, "error": "unknown decision"})
        for bad in ("", "abc", "G" * 32):
            with self.assertRaises(ValueError):
                self.mr.undo(bad)


class TimeBudgetTest(ProfileReachCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        patcher = mock.patch.object(self.mr, "_clock", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def slow_judge(self, seconds, verdict="reject"):
        def judge(record, entries):
            self.now += seconds
            return (verdict, "stub")
        return judge

    def test_5_the_budget_is_25_seconds(self):
        self.assertEqual(self.mr.CALL_TIME_BUDGET_SECS, 25)

    def test_6_past_the_budget_the_records_are_held_and_counted_in_remaining(self):
        ids = [self.stage_tea("bot")["id"] for _ in range(4)]
        for number, pending_id in enumerate(ids):  # oldest first, whatever the clock's resolution
            path = self.home("bot") / "pending" / "memory" / f"{pending_id}.json"
            record = json.loads(path.read_text())
            record["created_at"] = 1000.0 + number
            path.write_text(json.dumps(record))
        result = self.mr.sweep("", judge=self.slow_judge(41))  # the first call alone uses up the budget
        self.assertEqual([d["pending_id"] for d in result["decided"]], [ids[0]])
        self.assertEqual([(h["pending_id"], h["reason"]) for h in result["held"]],
                         [(pending_id, "time budget of this call used; retried on the next call") for pending_id in ids[1:]])
        self.assertEqual(result["remaining"], 3, "a caller that loops on remaining asks again")
        self.assertEqual(sorted(self.pending_ids("bot")), sorted(ids[1:]))
        self.assertEqual([row["pending_id"] for row in self.rows()], [ids[0]], "a held record is not logged or touched")
        # the next call has a fresh budget and decides the rest
        again = self.mr.sweep("", judge=self.slow_judge(1))
        self.assertEqual((len(again["decided"]), len(again["held"]), again["remaining"]), (3, 0, 0))

    def test_6b_inside_the_budget_nothing_is_held(self):
        for _ in range(3):
            self.stage_tea("bot")
        result = self.mr.sweep("", judge=self.slow_judge(8))  # 3 x 8 s: the third call starts at 16 s
        self.assertEqual((len(result["decided"]), result["held"], result["remaining"]), (3, [], 0))

    def test_6g_a_judge_call_that_would_start_after_25_seconds_is_not_made(self):
        for _ in range(3):
            self.stage_tea("bot")
        calls = []

        def judge(record, entries):
            calls.append(record["id"])
            self.now += 26  # the first call ends at 26 s: past the budget
            return ("reject", "stub")
        result = self.mr.sweep("", judge=judge)
        self.assertEqual(len(calls), 1, "no second judge call after the budget")
        self.assertEqual((len(result["decided"]), len(result["held"]), result["remaining"]), (1, 2, 2))

    def test_6h_a_judge_call_that_starts_just_inside_the_budget_is_made(self):
        for _ in range(2):
            self.stage_tea("bot")
        result = self.mr.sweep("", judge=self.slow_judge(24))  # the second call starts at 24 s
        self.assertEqual((len(result["decided"]), result["held"]), (2, []))

    def test_6c_the_budget_runs_from_the_start_of_the_call_not_from_module_load(self):
        self.now = 5_000_000.0
        self.stage_tea("bot")
        result = self.mr.sweep("", judge=self.slow_judge(1))
        self.assertEqual((len(result["decided"]), result["held"]), (1, []))

    def test_6d_a_rule_still_decides_after_the_budget_and_costs_no_judge_call(self):
        self.stage_tea("bot")
        self.stage(self.remove_payload("Lives in Rome"), profile="bot", pin=False)  # legacy: rule R0, staged later
        result = self.mr.sweep("", judge=self.slow_judge(41))
        self.assertEqual(sorted(d["rule"] for d in result["decided"]), ["judge", "legacy"])
        self.assertEqual((result["held"], result["remaining"]), ([], 0))

    def test_6e_a_dry_run_has_the_same_budget(self):
        for _ in range(2):
            self.stage_tea("bot")
        before = snapshot(self.root)
        result = self.mr.sweep("", dry_run=True, judge=self.slow_judge(41))
        self.assertEqual((len(result["decided"]), len(result["held"]), result["remaining"]), (1, 1, 1))
        self.assertEqual(snapshot(self.root), before)

    def test_6f_an_unrelated_hold_is_not_counted_in_remaining(self):
        self.stage_tea("bot")
        self.stage(self.patch_payload("Likes tea", "Likes strong tea"), profile="bot", origin="a_person")  # left for a person
        result = self.mr.sweep("", judge=self.slow_judge(1))
        self.assertEqual(len(result["decided"]), 1)
        self.assertEqual((len(result["held"]), result["remaining"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
