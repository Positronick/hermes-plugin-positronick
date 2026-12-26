"""v0.5 memory review, I1 / M3 / M4 of the independent safety review.

I1  a change that only ADDS words is never applied by rule (``do not push to main`` -> ``do not hesitate to push to
    main``, ``likes tea`` -> ``never likes tea`` flip a meaning): it goes to the judge, which is told it only adds words.
M3  the kill switch is read on every call (it needs no module reload); setting it from outside is a dashboard restart.
M4  when a private Hermes name the plugin uses is gone, ``FEATURES`` loses ``memory_review`` and the routes answer
    ``{"enabled": false, "reason": "hermes internals changed"}``.

The judge is the same FAKE ``agent.auxiliary_client`` as in test_memory_review_judge.py; no model is ever called.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_memory_review*.py' -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run that could write into the live ~/.hermes)
import contextlib
import os
import sys
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import hermes_cli.profiles as hermes_profiles
import hermes_constants
from tools import memory_tool_store as store_module

from test_memory_review import ROOT, load_module, mt, snapshot  # noqa: F401 - fixtures
from test_memory_review_judge import JudgeCase

REVIEW = "positronick_memory_review"
API = "positronick_plugin_api"
HINT = "Plugin check: the change only adds words"


class OnlyAddsGoToTheJudgeTest(JudgeCase):
    PROBES = (  # (the review's probe, the entry, the old span, the new text)
        ("P10", "Rule: do not push to main", "do not push to main", "do not hesitate to push to main"),
        ("P1", "Alex likes tea", "likes tea", "never likes tea"),
    )

    def test_1_the_two_probes_go_to_the_judge_and_a_reject_leaves_memory_byte_identical(self):
        for name, entry, old, new in self.PROBES:
            with self.subTest(probe=name):
                self.script = ["REJECT: the added words reverse the meaning"]
                self.seed(["Lives in Rome", entry])
                original = self.read_bytes()
                calls_before = len(self.calls)
                record = self.stage(self.patch_payload(old, new))
                result = self.mr.sweep("bot")
                self.assertEqual(len(self.calls), calls_before + 1, "the judge was asked")
                (decision,) = result["decided"]
                self.assertEqual((decision["verdict"], decision["rule"], decision["pending_id"]),
                                 ("rejected", "judge", record["id"]))
                self.assertEqual(self.read_bytes(), original, "memory is byte-identical")
                self.assertEqual(self.pending_ids(), [])

    def test_2_a_judge_that_cannot_answer_holds_it_and_nothing_is_applied(self):
        for answer in (RuntimeError("no model"), "garbage"):
            with self.subTest(answer=repr(answer)):
                self.script = [answer]
                self.seed(["Lives in Rome", "Alex likes tea"])
                original = self.read_bytes()
                record = self.stage(self.patch_payload("likes tea", "never likes tea"))
                result = self.mr.sweep("bot")
                self.assertEqual(result["decided"], [])
                self.assertEqual([h["pending_id"] for h in result["held"]], [record["id"]])
                self.assertEqual(self.read_bytes(), original)
                self.assertEqual(self.pending_ids(), [record["id"]])
                (self.home() / "pending" / "memory" / f"{record['id']}.json").unlink()

    def test_3_no_rule_applies_an_adds_only_change_of_any_shape_without_the_judge(self):
        self.seed(["Lives in Rome", "Alex likes tea"])
        self.stage(self.patch_payload("likes tea", "never likes tea"))
        self.stage(self.batch_payload([{"action": "patch", "old_text": "likes tea", "content": "likes strong tea"},
                                       {"action": "add", "content": "Owns a bike"}]))
        self.stage(self.batch_payload([{"action": "add", "content": "Owns a bike"}]))
        self.script = ["UNSURE: cannot tell"]
        result = self.mr.sweep("bot")
        self.assertEqual(len(self.calls), 3, "each of the three records was asked")
        self.assertEqual(sorted(d["rule"] for d in result["decided"]), ["judge"] * 3)
        self.assertEqual({d["verdict"] for d in result["decided"]}, {"rejected"})
        self.assertEqual(self.entries(), ["Lives in Rome", "Alex likes tea"])

    def test_4_the_judge_is_told_the_change_only_adds_words_as_a_fact_in_the_user_message_only(self):
        self.script = ["REJECT: x"]
        self.seed(["Lives in Rome", "Alex likes tea"])
        self.stage(self.patch_payload("likes tea", "never likes tea"))
        self.mr.sweep("bot")
        self.assertIn(HINT, self.user_message(0))
        self.assertNotIn(HINT, self.calls[0]["messages"][0]["content"], "the system prompt is a constant")
        self.assertEqual(self.calls[0]["messages"][0]["content"], self.mr.JUDGE_SYSTEM_PROMPT)
        self.assertIn("never", self.mr.JUDGE_SYSTEM_PROMPT, "and it says added words can flip a meaning")

    def test_5_no_hint_when_a_word_is_lost_and_none_for_a_removal(self):
        self.script = ["REJECT: x"]
        self.seed(["Lives in Rome", "Alex likes tea in the morning"])
        self.stage(self.patch_payload("likes tea in the morning", "likes coffee"))
        self.mr.sweep("bot")
        self.assertNotIn(HINT, self.user_message(0))
        self.seed(["Lives in Rome", "Alex likes tea"])
        self.stage(self.remove_payload("Lives in Rome"))
        self.mr.sweep("bot")
        self.assertNotIn(HINT, self.user_message(1))

    def test_6_an_exact_duplicate_removal_is_still_applied_by_rule_without_the_judge(self):
        self.seed(["Lives in Rome", "likes   TEA", "Likes tea"])
        record = self.stage(self.remove_payload("Likes tea"))
        result = self.mr.sweep("bot")
        (decision,) = result["decided"]
        self.assertEqual((decision["pending_id"], decision["verdict"], decision["rule"]), (record["id"], "applied", "duplicate"))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.entries(), ["Lives in Rome", "likes   TEA"])

    def test_7_there_is_no_adds_only_rule_left(self):
        self.assertNotIn("adds-only", {d["rule"] for d in self._sweep_everything()})

    def _sweep_everything(self):
        self.script = ["APPLY: fine"]
        self.seed(["Lives in Rome", "Alex likes tea"])
        self.stage(self.patch_payload("likes tea", "likes strong tea"))
        return self.mr.sweep("bot")["decided"]


class KillSwitchTest(JudgeCase):
    def test_1_it_is_read_on_every_call_so_flipping_it_needs_no_reload_and_writes_nothing(self):
        self.script = ["APPLY: fine"]
        self.seed(["Lives in Rome", "Alex likes tea"])
        record = self.stage(self.patch_payload("likes tea", "likes strong tea"))
        self.mr.sweep("bot", dry_run=True)
        before = snapshot(self.root)
        same_module = self.mr
        for value in ("off", "0", "false", "no", "OFF "):
            os.environ["POSITRONICK_MEMORY_REVIEW"] = value
            self.assertEqual(self.mr.sweep("bot"), {"enabled": False})  # the module imported long ago, the next call obeys
            response = self.http.post(f"{self.base}/sweep", params={"profile": "bot"})
            self.assertEqual((response.status_code, response.json()), (200, {"enabled": False}), value)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.pending_ids(), [record["id"]])
        del os.environ["POSITRONICK_MEMORY_REVIEW"]  # turned back on: the very next request works
        self.assertIs(self.mr, same_module)
        self.assertEqual(len(self.http.post(f"{self.base}/sweep", params={"profile": "bot"}).json()["decided"]), 1)

    def test_2_the_docs_say_a_restart_is_needed_to_set_it_from_outside(self):
        for path in (ROOT / "README.md", ROOT / "memory_review.py", ROOT / "dashboard" / "plugin_api.py"):
            self.assertIn("restart the dashboard", path.read_text().lower(), str(path))


@contextlib.contextmanager
def fresh_modules_without(owner, name):
    """Load the review and the API anew while ``owner.name`` is missing; put every module and the name back after."""
    saved_modules = {key: sys.modules.get(key) for key in (REVIEW, API)}
    had = name in vars(owner)
    original = vars(owner)[name] if had else None  # the raw entry: a staticmethod must go back as a staticmethod
    if had:
        delattr(owner, name)
    try:
        for key in (REVIEW, API):
            sys.modules.pop(key, None)
        api = load_module(API, ROOT / "dashboard" / "plugin_api.py")
        yield api, sys.modules[REVIEW]
    finally:
        if had:
            setattr(owner, name, original)
        for key, module in saved_modules.items():
            if module is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = module


class HermesInternalsTest(JudgeCase):
    NAMES = (  # (owner, name, what the startup check calls it)
        (mt, "apply_memory_pending", "tools.memory_tool.apply_memory_pending"),
        (store_module, "FAILURE_CLASS", "tools.memory_tool_store.FAILURE_CLASS"),
        (store_module.MemoryStore, "_read_raw_checked", "tools.memory_tool_store.MemoryStore._read_raw_checked"),
        (hermes_constants, "set_hermes_home_override", "hermes_constants.set_hermes_home_override"),
        (hermes_profiles, "get_profile_dir", "hermes_cli.profiles.get_profile_dir"),
    )

    def test_1_with_the_five_names_present_the_feature_is_listed_and_the_routes_work(self):
        self.assertEqual(self.mr.INTERNALS_MISSING, [])
        self.assertEqual(self.mr.missing_internals(), [])
        self.assertIn("memory_review", self.api.FEATURES)
        self.assertEqual(self.http.post(f"{self.base}/sweep", params={"profile": "bot"}).json()["enabled"], True)

    def test_2_each_missing_name_drops_the_feature_and_makes_every_route_answer_enabled_false(self):
        self.seed(["Lives in Rome", "Alex likes tea"])
        record = self.stage(self.patch_payload("likes tea", "never likes tea"))
        for owner, name, label in self.NAMES:
            with self.subTest(missing=label), fresh_modules_without(owner, name) as (api, review):
                self.assertEqual(review.INTERNALS_MISSING, [label])
                self.assertNotIn("memory_review", api.FEATURES)
                app = FastAPI()
                app.include_router(api.router, prefix="/api/plugins/positronick")
                http = TestClient(app)
                health = http.get("/api/plugins/positronick/health").json()
                self.assertNotIn("memory_review", health["features"])
                self.assertIn("pins", health["features"], "the other features stay")
                before = snapshot(self.root)
                base = "/api/plugins/positronick/memory-review"
                answer = {"enabled": False, "reason": "hermes internals changed"}
                for method, path in (("post", "/sweep?profile=bot"), ("post", "/sweep?profile=bot&dry_run=1"),
                                     ("get", "/log?profile=bot"), ("post", "/undo/" + "0" * 32)):
                    response = getattr(http, method)(base + path)
                    self.assertEqual((response.status_code, response.json()), (200, answer), (label, path))
                self.assertEqual(review.sweep("bot"), answer)
                self.assertEqual(review.undo("0" * 32), answer)
                self.assertEqual(snapshot(self.root), before, "nothing was written, not even the database")
                self.assertEqual(self.pending_ids(), [record["id"]])
        self.assertIn("memory_review", self.api.FEATURES, "the real modules are back")
        self.assertEqual(sys.modules[REVIEW].INTERNALS_MISSING, [])

    def test_3_the_issue_example_failure_class_deleted(self):
        with fresh_modules_without(store_module, "FAILURE_CLASS") as (api, review):
            self.assertNotIn("memory_review", api.FEATURES)
            self.assertEqual(review.sweep("bot"), {"enabled": False, "reason": "hermes internals changed"})

    def test_4_a_process_that_is_not_hermes_is_not_a_changed_hermes(self):
        real_import = __import__("importlib").import_module

        def no_hermes(name, *args, **kwargs):
            if name.startswith(("tools.", "hermes_cli.", "hermes_constants")):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        original = self.mr.importlib.import_module
        self.mr.importlib.import_module = no_hermes
        try:
            self.assertEqual(self.mr.missing_internals(), [], "cannot tell: not counted as changed")
        finally:
            self.mr.importlib.import_module = original

    def test_5_the_kill_switch_answer_has_no_reason(self):
        os.environ["POSITRONICK_MEMORY_REVIEW"] = "off"
        self.assertEqual(self.mr.disabled_answer(), {"enabled": False})


if __name__ == "__main__":
    unittest.main()
