"""One account state for every feature (``account_state.py``), its route, the saved readings, and undo.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_account_state.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import logging
import os
import pathlib
import socket
import subprocess
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

import test_account_switch as base
from test_account_rules import ApiCase
from test_quota_process_logins import PREFIX, SLUG, register_fake_provider

HOUR, DAY, P, CODEX = 3600.0, base.DAY, base.PROVIDER, "openai-codex"


def week(used, resets_in=DAY, wid="week", scope="account"):
    return {"id": wid, "used_percent": used, "resets_at": None if resets_in is None else time.time() + resets_in, "scope": scope}


def aside(ago=60.0, **more):
    return {"last_status": "exhausted", "last_status_at": time.time() - ago, **more}


class StateCase(ApiCase):
    def ref(self, rid):
        return self.meta.account_ref(rid)

    def seen(self, rid, *windows, ago=0.0, until=None, profile="default", provider=P):
        with closing(self.meta.connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO quota_seen VALUES (?, ?, ?, ?, ?, ?)",
                         (profile, provider, self.ref(rid) if ":" not in rid else rid, json.dumps(windows) if windows else None,
                          int((time.time() - ago) * 1000), None if until is None else int(until * 1000)))

    def one(self, rid="acc-a", bot="default", provider=P, model=None, **more):
        return next(s for s in self.state.states(bot, provider, model, **more) if s["account"] == self.ref(rid))

    def is_(self, state, back=None, **where):
        found = self.one(**where)
        self.assertEqual(found["state"], state, found)
        if back is None:
            self.assertIsNone(found["back_at"])
        else:
            self.assertAlmostEqual(found["back_at"] / 1000, back, delta=2)


class ReadingTest(StateCase):
    def test_no_mark_and_no_reading_is_unknown(self):
        self.assertEqual([(s["account"], s["state"]) for s in self.state.states("default", P)], [(self.ref("acc-a"), "unknown"), (self.ref("acc-b"), "unknown")])
        self.assertEqual(self.state.states("default", "nobody"), [])

    def test_99_percent_is_ready_and_100_is_out_until_the_reset(self):
        self.seen("acc-a", week(99))
        self.is_("ready")
        self.seen("acc-a", week(100))
        self.is_("out", time.time() + DAY)
        self.is_("unknown", rid="acc-b")
        self.seen("acc-a", week(100, None))
        self.is_("out")

    def test_a_reset_that_has_passed_counts_no_more(self):
        self.seen("acc-a", week(100, -1), ago=HOUR)
        self.is_("ready")
        self.seen("acc-a", week(100, -1), week(100, 2 * HOUR, "five_hour"), ago=HOUR)
        self.is_("out", time.time() + 2 * HOUR)

    def test_a_reading_counts_for_6_hours(self):
        self.seen("acc-a", week(100), ago=5.9 * HOUR)
        self.is_("out", time.time() + DAY)
        self.seen("acc-a", week(100), ago=7 * HOUR)
        self.is_("unknown")
        self.seen("acc-a", week(100), ago=-HOUR)  # from a clock that ran ahead
        self.is_("unknown")

    def test_the_persons_percentage_takes_the_place_of_100(self):
        self.seen("acc-a", week(79.9))
        self.seen("acc-b", week(80))
        self.rules.put_rules("global", {"early_percent": 80})
        self.is_("ready")
        self.is_("out", time.time() + DAY, rid="acc-b")
        self.rules.put_rules("bot:default", {"early_percent": 90})
        self.is_("ready", rid="acc-b")

    def test_a_window_of_one_model_counts_for_that_model_only(self):
        self.seen("acc-a", week(100, wid="opus_week", scope="model"), week(30))
        self.is_("out", time.time() + DAY, model="claude-Opus-4")
        self.is_("ready", model="claude-sonnet-4")
        self.is_("ready")

    def test_our_note_holds_until_its_time(self):
        self.seen("acc-a", until=time.time() + HOUR)
        self.is_("out", time.time() + HOUR)
        self.seen("acc-a", until=time.time() - 1)
        self.is_("unknown")

    def test_a_broken_reading_or_database_leaves_hermess_marks(self):
        self.write([base.row("acc-a", base.KEY_A, 0, **aside(last_error_reset_at=time.time() + DAY)), base.row("acc-b", base.KEY_B, 1)])
        with closing(self.meta.connect()) as conn, conn:
            conn.execute("INSERT INTO quota_seen VALUES ('default', ?, ?, '{', ?, NULL)", (P, self.ref("acc-b"), int(time.time() * 1000)))
        self.is_("unknown", rid="acc-b")
        self.break_the_database()
        with self.assertLogs("positronick.account_state", "WARNING") as logs:
            self.assertEqual([s["state"] for s in self.state.states("default", P)], ["out", "unknown"])
        self.assertNotIn(self.root, str(logs.output))


class MarkTest(StateCase):
    def mark(self, **mark):
        self.write([base.row("acc-a", base.KEY_A, 0, **mark), base.row("acc-b", base.KEY_B, 1)])

    def test_a_mark_with_a_time(self):
        self.mark(**aside(last_error_reset_at=time.time() + DAY, last_error_code=429))
        self.seen("acc-a", week(3))
        self.is_("out", time.time() + DAY)
        self.mark(**aside(last_error_reset_at=time.time() - 1, last_error_code=429))
        self.is_("ready")

    @base.needs_new_hermes
    def test_a_mark_without_a_time_lasts_as_long_as_hermes_waits(self):
        """And ``/quota`` goes by the same rule."""
        from agent.credential_pool import load_pool
        quota = self.state.quota
        cases = {"a short throttle": (30, dict(last_error_code=429, cooldown_kind="transient", transient_strikes=1)),
                 "its third repeat": (300, dict(last_error_code=429, cooldown_kind="transient", transient_strikes=3)),
                 "a 401": (300, dict(last_error_code=401)),
                 "a 402": (3600, dict(last_error_code=402, cooldown_kind="quota", failure_reason="billing")),
                 "a usage limit": (3600, dict(last_error_code=429, cooldown_kind="quota", failure_reason="rate_limit"))}
        for name, (wait, mark) in cases.items():
            for ago, state in ((wait - 5, "out"), (wait + 5, "unknown")):
                with self.subTest(name, state=state):
                    self.mark(**aside(ago, **mark))
                    self.is_(state, time.time() - ago + wait if state == "out" else None)
                    (item, _other) = quota._process_items("default", P, time.time(), list(self.rows().values()))
                    self.assertEqual(item["aside"], state == "out")
                    self.assertEqual([e.id for e in load_pool(P)._available_entries()[0]], ["acc-b"] if state == "out" else ["acc-a", "acc-b"], "Hermes agrees")

    def test_without_hermess_rule_a_mark_without_a_time_lasts_an_hour(self):
        import agent.credential_pool as pools
        for change in (lambda: mock.patch.object(pools, "_exhausted_until", side_effect=TypeError), lambda: mock.patch.dict("sys.modules", {"agent.credential_pool": None})):
            for ago, state in ((3500, "out"), (3700, "unknown")):
                self.mark(**aside(ago, last_error_code=401))
                with change():
                    self.assertEqual(self.one()["state"], state)

    def test_a_mark_for_one_model_only(self):
        self.mark(model_cooldowns={"model-x": time.time() + HOUR, "model-y": time.time() - 1})
        self.is_("out", time.time() + HOUR, model="model-x")
        self.is_("unknown", model="model-y")
        self.is_("unknown")
        self.assertEqual(list(self.one()["models_out"]), ["model-x"])

    def test_signed_out(self):
        self.mark(last_status="dead", last_status_at=time.time())
        self.seen("acc-a", week(100))
        self.is_("signed_out")
        self.write([base.row("acc-a", "", 0), {**base.row("acc-b", "", 1), "source": "env:SOME_KEY", "secret_fingerprint": "sha256:0"}])
        self.is_("signed_out")
        self.is_("unknown", rid="acc-b")  # a borrowed key is never stored

    def test_a_claude_code_login_that_is_not_borrowed_any_more_is_no_account(self):
        rows = [base.login("in-a", 0), {**base.login("in-b", 1), "source": "claude_code"}]
        self.write(rows, provider="anthropic")
        expected = ["in-a"] if base.NEW_HERMES else ["in-a", "in-b"]
        self.assertEqual([s["account"] for s in self.state.states("default", "anthropic")], [self.ref(r) for r in expected])


class ListTest(StateCase):
    def test_taken_over_from_the_default_bot(self):
        self.write([base.login("in-a", 0, **aside(last_error_reset_at=time.time() + DAY)), base.login("in-b", 1)], provider=CODEX)
        self.write([], home=self.bot(), provider=CODEX)
        self.seen("in-b", week(100), provider=CODEX)  # what the default bot read
        found = self.state.states("bot", CODEX)
        self.assertEqual([(s["state"], s["inherited"]) for s in found], [("out", True), ("out", True)])
        self.assertEqual(self.state.providers("bot"), [CODEX])
        self.write([base.login("own", 0)], home=os.environ["HERMES_HOME"], provider=CODEX)
        self.assertEqual([(s["account"], s["inherited"]) for s in self.state.states("bot", CODEX)], [(self.ref("own"), False)])

    def test_another_bot_can_be_asked_for_by_name_only(self):
        bot = self.bot("other")
        self.write([base.row("own", base.KEY_C, 0)], home=bot)
        self.home(self.root)
        self.assertEqual([s["account"] for s in self.state.states("other", P)], [self.ref("own")])
        for name in ("../other", "", "a/b", None):
            with self.subTest(name), self.assertRaises(ValueError):
                self.state.states(name, P)

    def test_a_file_that_cannot_be_read_is_not_an_empty_list(self):
        for text in ("{", "[]", "\x00"):
            pathlib.Path(self.root, "auth.json").write_text(text)
            with self.subTest(text), self.assertRaises(self.state.Unreadable):
                self.state.states("default", P)
        self.assertEqual(self.call("GET", "/state", 503)["error"], "accounts_unreadable")
        self.assertEqual(os.listdir(self.root).count("auth.json.corrupt"), 0)
        pathlib.Path(self.root, "auth.json").unlink()
        self.assertEqual(self.state.states("default", P), [])

    def test_the_order_is_hermess(self):
        self.write([base.row("acc-b", base.KEY_B, 1), base.row("acc-a", base.KEY_A, 0)])
        self.assertEqual([s["account"] for s in self.state.states("default", P)], [self.ref("acc-a"), self.ref("acc-b")])

    def test_it_only_reads_files(self):
        """No connection, no process, no lock, no ``load_pool``, and not one byte written."""
        import agent.credential_pool as pools
        from hermes_cli import auth
        self.write([base.row("acc-a", base.KEY_A, 0, **aside(last_error_code=429)), base.row("acc-b", base.KEY_B, 1)])
        self.seen("acc-b", week(50))
        self.write([], home=self.bot())
        before = pathlib.Path(self.root, "auth.json").read_bytes()
        refuse = mock.Mock(side_effect=AssertionError("not a plain read"))
        with mock.patch.object(socket.socket, "connect", refuse, create=True), mock.patch.object(subprocess.Popen, "__init__", refuse), mock.patch.object(time, "sleep", refuse), \
                mock.patch.object(auth, "_auth_store_lock", refuse), mock.patch.object(auth, "_kernel_lock", refuse, create=True), mock.patch.object(pools, "load_pool", refuse), \
                mock.patch.object(self.meta, "connect", refuse):
            self.assertEqual([s["state"] for s in self.state.states("bot", P)], ["out", "ready"])
        self.assertEqual((refuse.call_count, pathlib.Path(self.root, "auth.json").read_bytes()), (0, before))

    def test_a_writer_does_not_hold_it_up(self):
        self.seen("acc-a", week(100))
        with closing(self.meta.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            begin = time.monotonic()
            self.is_("out", time.time() + DAY)
            self.assertLess(time.monotonic() - begin, 0.2)


class ProcessLoginTest(StateCase):
    """The logins of a command-line agent carry the id that ``/quota`` shows."""

    def setUp(self):
        super().setUp()
        register_fake_provider()
        self.folder = os.path.join(self.root, "folder")
        os.makedirs(self.folder)
        self.aid = self.state.quota._process_login(PREFIX + self.folder, "")[1]

    def store(self, *marks, home=None):
        self.write([{"id": f"row{n}", "auth_type": "oauth", "priority": n, "source": "manual:x", "access_token": PREFIX + self.folder, **mark} for n, mark in enumerate(marks)],
                   provider=SLUG, home=home)

    def test_a_note_of_the_switch_and_a_reading_meet_on_one_account(self):
        self.store({})
        self.assertEqual([(s["account"], s["state"]) for s in self.state.states("default", SLUG)], [(self.aid, "unknown")])
        self.seen(self.aid, week(20), provider=SLUG)
        self.assertEqual(self.state.states("default", SLUG)[0]["state"], "ready")
        self.seen("row0", until=time.time() + HOUR, provider=SLUG)  # as the switch files it: under the hash of the row's id
        self.assertEqual(self.state.states("default", SLUG)[0]["state"], "out")

    def test_a_bot_never_sees_the_default_bots_logins(self):
        self.store({})
        self.bot()
        self.assertEqual([(s["account"], s["inherited"]) for s in self.state.states("bot", SLUG)], [(self.state.quota._hash_id("proc", SLUG), False)],
                         "the one login the agent itself is signed in with")
        self.assertEqual(self.state.providers("bot"), [])

    @base.needs_new_hermes
    def test_undo_clears_every_row_of_the_login(self):
        self.store(aside(last_error_reset_at=time.time() + DAY), aside(last_error_reset_at=time.time() + DAY))
        self.assertEqual([s["state"] for s in self.state.states("default", SLUG)], ["out"])
        self.assertTrue(self.switch.undo(SLUG, self.aid))
        self.assertEqual((self.marked(provider=SLUG), [s["state"] for s in self.state.states("default", SLUG)]), ([], ["unknown"]))


class SavedReadingTest(StateCase):
    """Every good read of ``/quota`` is kept, under the same account."""

    def setUp(self):
        super().setUp()
        self.quota = self.state.quota
        self.quota.reset()
        self.addCleanup(self.quota.reset)
        self.answers, self.now = {}, time.time()
        self.patch(self.quota, "_clock", lambda: self.now)
        self.patch(self.quota, "_usage_fetcher", self.fetch)
        self.patch(self.quota, "_read_config", lambda: {})
        self.patch(self.quota, "_process_route", lambda _cfg: None)

    def fetch(self, provider, on_error, api_key=None, **_kwargs):
        answer = self.answers.get(api_key, 40.0)
        if isinstance(answer, threading.Event):
            answer.wait(10)
            answer = 40.0
        if isinstance(answer, Exception):
            on_error(answer)
            return None
        return SimpleNamespace(windows=[SimpleNamespace(label={"anthropic": "Current week", CODEX: "Weekly"}[provider], used_percent=answer, reset_at=None)], plan=None, identity=None)

    def read(self, provider, profile="default"):
        return self.quota._provider(profile, provider, False)

    def test_each_account_that_was_read_is_saved(self):
        rows = [base.login("in-a", 0), base.login("in-b", 1), base.login("in-c", 2)]
        self.write(rows, provider="anthropic")
        self.answers = {rows[1]["access_token"]: 100.0, rows[2]["access_token"]: RuntimeError("down")}
        self.read("anthropic")
        self.assertEqual([s["state"] for s in self.state.states("default", "anthropic")], ["ready", "out", "unknown"])
        (first, _second) = self.table("quota_seen")
        self.assertEqual((first["account"], json.loads(first["windows"])[0]["used_percent"], first["as_of"]), (self.ref("in-a"), 40.0, int(self.now) * 1000))
        for private in ("in-a", "@example.com", rows[0]["access_token"], self.root):
            self.assertNotIn(private, repr(self.table("quota_seen")))

    def test_a_key_from_the_environment_meets_its_row_in_hermess_list(self):
        from agent.credential_persistence import fingerprint_secret_value
        key = "sk-ant-oat-invented-" + "0" * 20
        os.environ["ANTHROPIC_TOKEN"] = key
        self.write([{**base.login("in-e", 0), "source": "env:ANTHROPIC_TOKEN", "access_token": "", "refresh_token": None, "secret_fingerprint": fingerprint_secret_value(key)}], provider="anthropic")
        self.answers = {key: 100.0}
        self.read("anthropic")
        self.assertEqual([(s["account"], s["state"]) for s in self.state.states("default", "anthropic")], [(self.ref("in-e"), "out")])

    def test_chatgpt_and_an_inherited_account(self):
        self.write([base.login("in-a", 0), base.login("in-b", 1)], provider=CODEX)
        self.write([], home=self.bot(), provider=CODEX)
        self.answers = dict.fromkeys([r["access_token"] for r in self.rows(provider=CODEX).values()], 100.0)
        self.patch(self.quota, "_codex_principal", lambda token: "p:" + self.quota._jwt_claims(token)["sub"] if token else None)
        real = self.fetch
        self.patch(self.quota, "_usage_fetcher", lambda provider, on_error, **more: SimpleNamespace(**{**vars(real(provider, on_error, **more)), "identity": "codex:p:in-a"}))
        self.read(CODEX, "bot")
        self.assertEqual([(r["profile"], r["account"]) for r in self.table("quota_seen")], [("default", self.ref("in-a"))])
        self.assertEqual([s["state"] for s in self.state.states("bot", CODEX)], ["out", "unknown"])

    def test_a_read_that_comes_back_too_late_is_not_saved(self):
        self.write([base.login("in-a", 0)], provider="anthropic")
        hang = threading.Event()
        self.addCleanup(hang.set)
        self.answers = {self.rows(provider="anthropic")["in-a"]["access_token"]: hang}
        self.patch(self.quota, "GET_TOTAL_SECONDS", 0.2)
        self.read("anthropic")
        hang.set()
        end = time.monotonic() + 5
        while any(t.name == "positronick-quota-usage" for t in threading.enumerate()) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.table("quota_seen"), [])

    def test_a_reading_leaves_a_note_alone_and_never_replaces_a_newer_one(self):
        self.write([base.login("in-a", 0)], provider="anthropic")
        until = self.now + DAY
        self.seen("in-a", week(7), ago=-30, until=until, provider="anthropic")
        self.now += 60
        self.read("anthropic")
        (seen,) = self.table("quota_seen")
        self.assertEqual((json.loads(seen["windows"])[0]["used_percent"], seen["blocked_until"]), (40.0, int(until * 1000)))
        self.now -= 30
        self.patch(self.quota, "_iso", lambda _epoch: "2020-01-01T00:00:00Z")
        self.quota._entries.clear()
        self.answers = dict.fromkeys([r["access_token"] for r in self.rows(provider="anthropic").values()], 1.0)
        with mock.patch.object(self.quota, "_clock", lambda: self.now + 60):
            self.read("anthropic")
        self.assertEqual(self.table("quota_seen"), [seen])

    def test_a_database_that_stays_locked_holds_the_answer_up_for_a_moment_only(self):
        self.write([base.login("in-a", 0)], provider="anthropic")
        with closing(self.meta.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            begin = time.monotonic()
            with self.assertLogs("positronick.quota", "WARNING"):
                self.assertEqual(self.read("anthropic")["state"], "ok")
            self.assertLess(time.monotonic() - begin, 2.5)
        self.assertEqual(self.table("quota_seen"), [])

    def test_a_database_that_cannot_be_written_costs_only_the_saving(self):
        self.write([base.login("in-a", 0)], provider="anthropic")
        self.break_the_database()
        with self.assertLogs("positronick.quota", "WARNING") as logs:
            self.assertEqual(self.read("anthropic")["state"], "ok")
        self.assertEqual(logs.output, ["WARNING:positronick.quota:quota: the numbers were read but not saved (DatabaseError)"])


class StateRouteTest(StateCase):
    def test_the_answer(self):
        self.seen("acc-a", week(100))
        self.rules.put_rules("global", {"early_percent": 80})
        body = self.call("GET", "/state?profile=default")
        self.assertEqual((body["profile"], body["early"], body["rules"]["early_percent"], body["switch"]["on"]), ("default", "not yet", 80, base.NEW_HERMES))
        (provider,) = body["providers"]
        self.assertEqual((provider["provider"], [a["state"] for a in provider["accounts"]]), (P, ["out", "unknown"]))
        self.assertEqual(sorted(provider["accounts"][0]), ["account", "back_at", "inherited", "models_out", "state"])


@base.needs_new_hermes
class UndoTest(StateCase):
    def undo(self, rid="acc-a", status=200, provider=P):
        return self.call("POST", "/undo", status, json={"provider": provider, "account": self.ref(rid)})

    def test_a_mark_of_the_bots_own(self):
        self.run_ticket(base.used_up())
        self.seen("acc-a", week(100))
        self.assertEqual((self.marked(), self.next_pick()), (["acc-a"], "acc-b"))
        self.assertEqual(self.undo(), {"ok": True, "undone": True})
        self.assertEqual((self.marked(), self.next_pick(), self.one()["state"]), ([], "acc-a", "unknown"))
        used, undone = self.table("account_moves")
        self.assertEqual((used["why"], used["undone_at"] is None, undone["why"], undone["from_id"]), ("used_up", False, "undo", self.ref("acc-a")))
        self.assertEqual(self.undo(), {"ok": True, "undone": False})
        self.assertEqual(len(self.table("account_moves")), 2)
        self.run_ticket(base.used_up())
        self.assertEqual(self.marked(), ["acc-a"], "still used up: refused once and marked again")

    def test_only_the_one_account_is_cleared(self):
        self.write([base.row(rid, key, n, **aside(last_error_reset_at=time.time() + DAY)) for n, (rid, key) in enumerate((("acc-a", base.KEY_A), ("acc-b", base.KEY_B)))])
        self.assertTrue(self.undo("acc-b")["undone"])
        self.assertEqual(self.marked(), ["acc-a"])

    def test_our_note_and_a_mark_for_one_model_can_be_undone(self):
        self.seen("acc-a", until=time.time() + DAY)
        self.write([base.row("acc-a", base.KEY_A, 0), base.row("acc-b", base.KEY_B, 1, model_cooldowns={"m": time.time() + DAY})])
        self.assertTrue(self.undo()["undone"])
        self.assertTrue(self.undo("acc-b")["undone"])
        self.assertEqual([(s["state"], s["models_out"]) for s in self.state.states("default", P)], [("unknown", {}), ("unknown", {})])

    def test_the_note_of_an_inherited_last_account_holds_for_every_bot_and_the_default_bot_can_undo_it(self):
        self.write([base.login("in-a", 0)], provider=CODEX)
        bot, a = self.bot(), self.rows(provider=CODEX)["in-a"]
        self.write([], home=bot, provider=CODEX)
        self.run_ticket(base.used_up(), key=a["access_token"], provider=CODEX, base_url=a["base_url"])
        self.assertEqual([self.state.states(name, CODEX)[0]["state"] for name in ("bot", "default", "third")], ["out"] * 3)
        self.undo("in-a", 409, CODEX)
        self.home(self.root)
        self.assertTrue(self.undo("in-a", provider=CODEX)["undone"])
        self.assertEqual([self.state.states(name, CODEX)[0]["state"] for name in ("bot", "default", "third")], ["unknown"] * 3)

    def test_an_account_of_the_default_bot_answers_409_and_changes_nothing(self):
        for provider, rows in ((CODEX, [base.login("in-a", 0, **aside(last_error_reset_at=time.time() + DAY)), base.login("in-b", 1)]),
                               (P, [base.row("in-a", base.KEY_A, 0, **aside(last_error_reset_at=time.time() + DAY))])):
            with self.subTest(provider):
                self.write(rows, provider=provider)
                bot = self.bot()
                self.write([], home=bot, provider=provider)
                files = [pathlib.Path(home, "auth.json") for home in (self.root, bot)]
                before, moves = [f.read_bytes() for f in files], self.table("account_moves")
                answer = self.undo("in-a", 409, provider)
                self.assertEqual((answer["error"], answer["bot"]), ("inherited", "default"))
                self.assertIn("default bot", answer["detail"])
                self.assertEqual([f.read_bytes() for f in files], before)
                self.assertEqual(self.table("account_moves"), moves)
                self.home(self.root)
                self.assertTrue(self.undo("in-a", provider=provider)["undone"], "the default bot itself can")

    def test_an_unknown_account_or_a_bad_request(self):
        self.assertEqual(self.undo("nobody", 404)["error"], "unknown_account")
        self.assertEqual(self.undo("acc-a", 404, "nobody")["error"], "unknown_account")
        for body in (None, [], {}, {"provider": P}, {"provider": "", "account": "x"}, {"provider": P, "account": 7}, {"provider": P, "account": ""}):
            with self.subTest(body):
                self.call("POST", "/undo", 400, json=body)

    def test_a_signed_out_account_stays_signed_out(self):
        self.write([base.row("acc-a", base.KEY_A, 0, last_status="dead", last_status_at=time.time())])
        self.assertFalse(self.undo()["undone"])
        self.assertEqual(self.rows()["acc-a"]["last_status"], "dead")

    def test_undo_of_a_signed_out_account_with_a_mark_for_one_model_or_a_full_reading_changes_nothing(self):
        self.write([base.row("acc-a", base.KEY_A, 0, last_status="dead", last_status_at=time.time(), model_cooldowns={"m": time.time() + DAY})])
        self.seen("acc-a", week(100), until=time.time() + DAY)
        self.assertEqual((self.one()["state"], list(self.one()["models_out"])), ("signed_out", ["m"]))
        stored = pathlib.Path(self.root, "auth.json")
        before = stored.read_bytes(), self.table("quota_seen"), self.table("account_moves")
        for _ in range(2):
            self.assertEqual(self.undo(), {"ok": True, "undone": False})
        self.assertEqual((stored.read_bytes(), self.table("quota_seen"), self.table("account_moves")), before)

    def test_two_at_once_undo_it_once(self):
        self.run_ticket(base.used_up())
        real, gate, answers = self.switch._store_locks, threading.Barrier(2, timeout=10), []

        def together(*args):
            gate.wait()  # both have looked, neither has the lock
            return real(*args)
        with mock.patch.object(self.switch, "_store_locks", together):
            threads = [threading.Thread(target=lambda: answers.append(self.switch.undo(P, self.ref("acc-a")))) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(sorted(answers), [False, True])
        self.assertEqual(([m["why"] for m in self.table("account_moves")], self.marked()), (["used_up", "undo"], []))

    def test_nothing_is_written_when_the_rules_cannot_be_read_or_hermes_is_busy_or_changed(self):
        self.write([base.row("acc-a", base.KEY_A, 0, **aside(last_error_reset_at=time.time() + DAY))])
        from agent.credential_pool import CredentialPool
        owner = next(cls for cls in CredentialPool.__mro__ if "reset_status" in vars(cls))
        for error, change in (("failed", mock.patch.object(self.meta, "read_rows", side_effect=OSError(self.root))),
                              ("busy", mock.patch.object(self.switch, "_store_locks", side_effect=TimeoutError(self.root))),
                              ("unavailable", mock.patch.object(owner, "reset_status", None))):
            with self.subTest(error), change:
                answer = self.undo(status=503)
                self.assertEqual(answer["error"], error)
                self.assertNotIn(self.root, str(answer))
            self.assertEqual((self.marked(), self.table("account_moves")), (["acc-a"], []))

    def test_an_undo_keeps_older_numbers_from_coming_back(self):
        self.seen("acc-a", week(100), ago=60)
        self.assertTrue(self.undo()["undone"])
        account = {"id": "x", "state": "ok", "windows": [week(100)], "as_of": self.state.quota._iso(time.time() - 30), "inherited": False, "_src": {"rids": ["acc-a"]}}
        self.state.quota._save_readings("default", P, {"accounts": [account], "process_route": None}, time.time())
        self.is_("unknown")


@base.needs_new_hermes
class NothingPrivateTest(StateCase):
    def test_no_answer_and_no_log_line_holds_a_path_an_email_or_a_key(self):
        records, log = [], logging.getLogger("positronick")
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage() + repr(record.exc_info))
        self.addCleanup(log.setLevel, log.level)
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        self.hooks()
        records.clear()
        self.run_ticket(base.used_up(message=f"limit for {base.KEY_A} of acc-a@example.com"))
        answers = [self.http.get(f"/api/plugins/positronick/accounts/{path}").text for path in ("rules", "state")]
        body = {"provider": P, "account": self.ref("acc-a")}
        with mock.patch.object(self.switch, "_store_locks", side_effect=RuntimeError(f"{self.root} {base.KEY_A}")):
            answers.append(self.http.post("/api/plugins/positronick/accounts/undo", json=body).text)
        answers += [self.http.post("/api/plugins/positronick/accounts/undo", json=body).text, self.http.post("/api/plugins/positronick/accounts/undo", json={**body, "account": base.KEY_B}).text]
        self.assertIn('"undone":true', answers[3])
        self.assertEqual(len(records), 3, records)
        for private in (base.KEY_A, base.KEY_B, "acc-a", "@example.com", self.root):
            self.assertNotIn(private, "".join(answers + records + [repr(self.table("account_moves"))]))


if __name__ == "__main__":
    base.unittest.main()
