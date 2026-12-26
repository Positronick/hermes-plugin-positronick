"""Quota: a Claude route through an external process (Claude Code) lists every login of the bot, says which one is in use and when a used-up one is back.

A fake provider plugin is registered in the real stock registry, and each bot home is a temp directory with its own ``auth.json``. Stock's own
``read_credential_pool``, ``fetch_account_usage`` and provider lookup run; no program is started and no real login is read: every folder and token is invented.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_quota_process_logins.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

from test_quota import QuotaCase  # noqa: E402

SLUG = "claude-fake-cli"
DISPLAY = "Fake Claude Code"
PREFIX = "claude-config-dir:"
SETUP_TOKEN = "sk-ant-oat01-" + "invented-setup-token"
EMAIL = "alice@example.test"


class FakeCli:
    """What the fake provider plugin answers per reference: a used percent, an exception, None, or an Event to hang on. ``asked`` is every reference it was given."""

    def __init__(self):
        self.asked = []
        self.answers = {}

    def usage(self, api_key):
        self.asked.append(api_key)
        answer = self.answers.get(api_key)
        if isinstance(answer, threading.Event):
            answer.wait(10)
            answer = 77.0
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return None
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        return AccountUsageSnapshot(provider=SLUG, source="fake", fetched_at=datetime.now(timezone.utc), plan="Max",
                                    windows=(AccountUsageWindow("Current session", answer), AccountUsageWindow("Current week", answer / 2)))


CLI = FakeCli()


def register_fake_provider():
    from providers import register_provider
    from providers.base import ProviderProfile

    class FakeProfile(ProviderProfile):
        def fetch_account_usage(self, *, base_url=None, api_key=None):
            return CLI.usage(api_key)

    register_provider(FakeProfile(name=SLUG, display_name=DISPLAY, base_url="process://" + SLUG, auth_type="external_process", process_command="no-such-program"))


def on_disk(path):
    with open(path, "rb") as handle:
        return handle.read(), os.stat(path).st_mtime_ns


def iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ProcessLoginsCase(QuotaCase):
    @classmethod
    def setUpClass(cls):
        register_fake_provider()

    def setUp(self):
        super().setUp()
        CLI.__init__()
        for name in ("_usage_fetcher", "_process_route", "_claude_accounts"):  # the real ones; QuotaCase puts the old ones back
            setattr(self.quota, name, getattr(self.quota, "_default" + name))
        self.model_cfg = {"model": {"provider": SLUG, "base_url": "process://" + SLUG}}
        self.root = tempfile.mkdtemp(prefix="hb-logins-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.root, True)
        old = os.environ.get("HERMES_HOME")
        self.addCleanup(lambda: os.environ.pop("HERMES_HOME", None) if old is None else os.environ.__setitem__("HERMES_HOME", old))
        self.home = self.use_bot(None)

    # helpers -----------------------------------------------------------------------------------------------------------
    def use_bot(self, name):
        """Run as this bot (None: the default one); its home."""
        home = os.path.join(self.root, "profiles", name) if name else self.root
        os.makedirs(home, exist_ok=True)
        os.environ["HERMES_HOME"] = home
        return home

    def folder(self, name):
        """The stored reference of an invented Claude Code folder."""
        path = os.path.join(self.root, "folders", name)
        os.makedirs(path, exist_ok=True)
        return PREFIX + path

    def login(self, rid, ref, **over):
        return {"id": rid, "label": "login-" + rid, "auth_type": "oauth", "priority": 0, "source": "manual:claude_config_dir", "access_token": ref, "last_status": None, **over}

    def used_up(self, back=None, **over):
        return {"last_status": "exhausted", "last_status_at": self.clock.now - 60, "last_error_code": 429, "last_error_reason": "billing", "failure_reason": "billing",
                "last_error_reset_at": back, **over}

    def store(self, *rows, home=None):
        path = os.path.join(home or self.home, "auth.json")
        with open(path, "w") as handle:
            json.dump({"version": 1, "credential_pool": {SLUG: list(rows)}}, handle)
        return path

    def claude(self, bot="default", refresh=False):
        return self.quota.build_answer(bot, refresh)["providers"][0]

    def seam(self, name, value):
        old = getattr(self.quota, name)
        setattr(self.quota, name, value)
        self.addCleanup(setattr, self.quota, name, old)


class ListTest(ProcessLoginsCase):
    def test_a_used_up_login_and_the_one_in_use(self):
        a, b, back = self.folder("a"), self.folder("b"), self.clock.now + 7200
        self.store(self.login("aa", a, **self.used_up(back)), self.login("bb", b, priority=1))
        CLI.answers = {a: 100.0, b: 40.0}
        row = self.claude()
        first, second = row["accounts"]
        self.assertEqual([first["label"], second["label"]], ["login-aa", "login-bb"], "Hermes's own order")
        self.assertEqual([first["active"], second["active"]], [False, True])
        self.assertEqual((first["set_aside"], first["back_at"]), (True, iso(back)))
        self.assertEqual(first["windows"][0], {"id": "limit", "label": "Usage limit", "used_percent": 100.0, "resets_at": iso(back), "scope": "account"})
        self.assertEqual(first["reason"], "Used up: Hermes set it aside until its limit resets.")
        self.assertNotIn("set_aside", second)
        self.assertEqual((row["state"], row["source"], row["connected"], row["plan"]), ("ok", "process", True, "Max"))
        self.assertEqual(row["windows"], second["windows"], "the row is the login in use")
        self.assertEqual([(w["id"], w["used_percent"]) for w in row["windows"]], [("five_hour", 40.0), ("week", 20.0)])
        self.assertEqual(sorted(CLI.asked), sorted([a, b]), "each login is asked with its own reference")

    def test_hermes_order_is_the_priority_not_the_place_in_the_file(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("late", a, priority=5), self.login("early", b, priority=1))
        CLI.answers = {a: 1.0, b: 2.0}
        self.assertEqual([(x["label"], x["active"]) for x in self.claude()["accounts"]], [("login-early", True), ("login-late", False)])

    def test_both_used_up_is_out_with_the_earlier_time_not_unknown(self):
        a, b, now = self.folder("a"), self.folder("b"), self.clock.now
        self.store(self.login("aa", a, **self.used_up(now + 9000)), self.login("bb", b, priority=1, **self.used_up(now + 3000)))
        row = self.claude()  # no numbers can be read: the provider answers None
        self.assertEqual((row["state"], row["connected"]), ("ok", True))
        self.assertEqual([(w["id"], w["used_percent"], w["resets_at"]) for w in row["windows"]], [("limit", 100.0, iso(now + 3000))])
        self.assertEqual([x["active"] for x in row["accounts"]], [False, False])
        self.assertEqual([x["back_at"] for x in row["accounts"]], [iso(now + 9000), iso(now + 3000)], "said although no numbers could be read")

    def test_a_used_up_login_without_a_stored_time_shows_none(self):
        self.store(self.login("aa", self.folder("a"), **self.used_up(None)))
        row = self.claude()
        account = row["accounts"][0]
        self.assertEqual((account["set_aside"], account["back_at"], account["windows"][0]["resets_at"]), (True, None, None))
        self.assertEqual(row["windows"][0]["used_percent"], 100.0)

    def test_a_login_is_back_when_its_time_has_passed(self):
        a = self.folder("a")
        self.store(self.login("aa", a, **self.used_up(self.clock.now - 1)))
        CLI.answers = {a: 3.0}
        account = self.claude()["accounts"][0]
        self.assertEqual((account["active"], account["state"], "set_aside" in account), (True, "ok", False))

    def test_a_login_set_aside_for_a_refused_sign_in_is_not_used_up(self):
        a = self.folder("a")
        self.store(self.login("aa", a, **self.used_up(self.clock.now + 300, last_error_code=401, failure_reason="auth", last_error_reason="auth")))
        row = self.claude()
        account = row["accounts"][0]
        self.assertEqual((account["set_aside"], account["back_at"], account["windows"]), (True, iso(self.clock.now + 300), []))
        self.assertEqual(account["reason"], "Set aside by Hermes for now, after a refused request.")
        self.assertEqual(row["state"], "unknown")

    def test_what_hermes_stored_about_the_refusal_decides_used_up(self):
        cases = (({"cooldown_kind": "window"}, True), ({"cooldown_kind": "quota", "last_error_code": None}, True), ({"cooldown_kind": "transient"}, False),
                 ({"last_error_code": 402, "failure_reason": None}, True), ({"last_error_code": 503, "failure_reason": "overloaded"}, False),
                 ({"last_error_code": 403, "failure_reason": "billing_unverified"}, False))
        for stored, used_up in cases:
            with self.subTest(stored):
                self.quota.reset()
                self.store(self.login("aa", self.folder("a"), **self.used_up(None, **{"last_status_at": self.clock.now - 10, **stored})))  # Hermes waits 30 s at least
                account = self.claude()["accounts"][0]
                self.assertEqual((account["set_aside"], [w["id"] for w in account["windows"]]), (True, ["limit"] if used_up else []))

    def test_without_a_stored_time_a_login_is_set_aside_as_long_as_hermes_waits(self):
        cases = {"a short throttle": (30, {"cooldown_kind": "transient", "transient_strikes": 1, "failure_reason": "rate_limit"}), "a 401": (300, {"last_error_code": 401, "failure_reason": None}),
                 "a 402": (3600, {"last_error_code": 402}), "a usage limit": (3600, {"cooldown_kind": "quota", "failure_reason": "rate_limit"})}
        import inspect
        from agent.credential_pool import _exhausted_ttl
        if "cooldown_kind" not in inspect.signature(_exhausted_ttl).parameters:
            cases["a short throttle"] = (3600, cases["a short throttle"][1])  # 0.23.6 has no short wait for a throttle
        for name, (wait, stored) in cases.items():
            for ago in (wait - 5, wait + 5):
                with self.subTest(name, ago=ago):
                    self.quota.reset()
                    self.store(self.login("aa", self.folder("a"), **self.used_up(None, last_status_at=self.clock.now - ago, **stored)), self.login("bb", self.folder("b"), priority=1))
                    first, second = self.claude()["accounts"]
                    self.assertEqual((first.get("set_aside", False), first["active"], second["active"]), (ago < wait, ago > wait, ago < wait))

    def test_another_strategy_names_no_login_in_use(self):
        a, b = self.folder("a"), self.folder("b")
        self.model_cfg["credential_pool_strategies"] = {SLUG: "round_robin"}
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        CLI.answers = {a: 10.0, b: 20.0}
        row = self.claude()
        self.assertEqual([x["active"] for x in row["accounts"]], [False, False])
        self.assertEqual((row["state"], row["windows"]), ("ok", row["accounts"][0]["windows"]), "the first readable one")

    def test_a_token_login_is_listed_and_never_read(self):
        self.store(self.login("tt", SETUP_TOKEN))
        row = self.claude()
        account = row["accounts"][0]
        self.assertEqual((account["state"], account["active"], account["reason"]), ("unknown", True, "Not read: Claude Code can't report the limits of a token login."))
        self.assertEqual((row["state"], row["reason"]), ("unknown", "Not read: Claude Code can't report the limits of a token login"))
        self.assertEqual(CLI.asked, [])
        self.assertNotIn(SETUP_TOKEN, json.dumps(row))

    def test_a_dead_login_needs_a_new_sign_in_and_is_never_read(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a, last_status="dead", last_status_at=self.clock.now - 5, last_error_reason="invalid_grant"), self.login("bb", b, priority=1))
        CLI.answers = {b: 5.0}
        row = self.claude()
        dead, live = row["accounts"]
        self.assertEqual((dead["state"], dead["active"], dead["login"]["state"], dead["login"]["code"]), ("unknown", False, "relogin", "invalid_grant"))
        self.assertEqual((live["active"], live["login"]["state"]), (True, "ok"))
        self.assertEqual((row["login"]["state"], row["login"]["why"]), ("expiring", "1 of 2 Claude accounts needs a new login"))
        self.assertEqual(CLI.asked, [b])

    def test_only_dead_logins_need_a_new_sign_in_and_a_dead_one_beside_a_used_up_one_is_out(self):
        dead = self.login("aa", self.folder("a"), last_status="dead")
        self.store(dead)
        row = self.claude()
        self.assertEqual((row["state"], row["connected"], row["login"]["state"], row["login"]["command"]), ("unknown", True, "relogin", None))
        self.quota.reset()
        self.store(dead, self.login("bb", self.folder("b"), priority=1, **self.used_up(self.clock.now + 60)))
        row = self.claude()
        self.assertEqual((row["state"], row["windows"][0]["id"], row["windows"][0]["resets_at"]), ("ok", "limit", iso(self.clock.now + 60)))

    def test_a_broken_reference_is_listed_and_never_handed_over(self):
        gone = PREFIX + os.path.join(self.root, "folders", "gone")
        refs = ("", None, 7, "nonsense", PREFIX, PREFIX + "relative/x", PREFIX + "/x\0y", "sk-ant-api03-" + "invented", gone)
        self.store(*[self.login(f"r{i}", ref, priority=i) for i, ref in enumerate(refs)])
        row = self.claude()
        self.assertEqual([x["state"] for x in row["accounts"]], ["unknown"] * len(refs))
        self.assertEqual({x["reason"] for x in row["accounts"][:-1]}, {"Not read: its entry in Hermes's list names no Claude Code folder."})
        self.assertEqual(row["accounts"][-1]["reason"], "Not read: its Claude Code folder is missing.")
        self.assertEqual(len({x["id"] for x in row["accounts"]}), len(refs))
        self.assertEqual(CLI.asked, [], "the provider answers for another login when it does not know the reference")

    def test_two_rows_of_one_folder_are_one_account(self):
        a = self.folder("a")
        self.store(self.login("aa", a, **self.used_up(self.clock.now + 60)), self.login("a2", a, priority=1))
        CLI.answers = {a: 5.0}
        accounts = self.claude()["accounts"]
        self.assertEqual([(x["label"], x["active"]) for x in accounts], [("login-a2", True)])
        self.assertEqual(CLI.asked, [a])


class NoListTest(ProcessLoginsCase):
    def test_without_a_list_the_answer_is_what_it_was(self):
        """The whole row as the version before the lists gave it, for a good read and for one that says nothing."""
        login = {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None}
        windows = [{"id": "five_hour", "label": "5 hours", "used_percent": 8.0, "resets_at": None, "scope": "account"},
                   {"id": "week", "label": "Week", "used_percent": 4.0, "resets_at": None, "scope": "account"}]
        cant = f"Claude via {DISPLAY}: Hermes can't read its limits."
        account = {"id": "proc:" + hashlib.sha256(SLUG.encode()).hexdigest()[:16], "email": None, "label": DISPLAY, "active": True,
                   "plan": "Max", "state": "ok", "windows": windows, "as_of": None, "reason": None, "inherited": False, "login": login}
        row = {"id": "anthropic", "label": "Claude", "connected": True, "source": "process", "account_key": None, "plan": "Max", "windows": windows, "as_of": iso(self.clock.now),
               "state": "ok", "reason": None, "login": login, "accounts": [account], "warn_used_percent": None}
        CLI.answers = {None: 8.0}
        self.assertEqual(json.dumps(self.claude()), json.dumps(row))
        self.assertEqual(CLI.asked, [None], "asked with no key")
        self.quota.reset()
        CLI.answers = {}
        account.update(plan=None, state="unknown", windows=[], reason=cant)
        row.update(plan=None, windows=[], as_of=None, state="unknown", reason=cant)
        self.assertEqual(json.dumps(self.claude()), json.dumps(row))

    def test_a_named_bot_never_lists_the_default_bots_logins(self):
        a = self.folder("a")
        self.store(self.login("aa", a))
        self.use_bot("bob")
        CLI.answers = {None: 8.0, a: 50.0}
        row = self.claude("bob")
        self.assertEqual(([x["label"] for x in row["accounts"]], CLI.asked), ([DISPLAY], [None]))

    def test_a_hermes_without_such_lists_keeps_the_old_answer(self):
        import hermes_cli.auth_plugin_providers as providers_module
        self.store(self.login("aa", self.folder("a")))
        CLI.answers = {None: 8.0}
        rule = providers_module.pool_is_per_profile
        del providers_module.pool_is_per_profile
        self.addCleanup(setattr, providers_module, "pool_is_per_profile", rule)
        self.assertEqual([x["label"] for x in self.claude()["accounts"]], [DISPLAY])


class PrivacyTest(ProcessLoginsCase):
    def test_one_folder_is_one_id_in_two_bots_and_nothing_private_leaves(self):
        shared, link = self.folder("shared"), os.path.join(self.root, "link")
        os.symlink(shared[len(PREFIX):], link)
        path = shared[len(PREFIX):]
        records = []
        handler = logging.Handler(level=0)
        handler.emit = lambda record: records.append(record.getMessage() + repr(record.exc_info))
        logger = logging.getLogger()
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.setLevel, level)
        self.addCleanup(logger.removeHandler, handler)
        CLI.answers = {shared: RuntimeError(f"cannot open {path} with {SETUP_TOKEN}"), PREFIX + link: 5.0}
        self.store(self.login("aa", shared, label=EMAIL), self.login("tt", SETUP_TOKEN, priority=1, label=SETUP_TOKEN), self.login("pp", self.folder("p"), priority=2, label=f"at {path}"),
                   self.login("qq", self.folder("q"), priority=3, label=path + "/me@example.test"))
        one = self.claude()
        self.quota.reset()
        self.store(self.login("zz", PREFIX + link, label="other"), self.login("yy", SETUP_TOKEN, priority=1), home=self.use_bot("bob"))
        two = self.claude("bob")
        self.assertEqual([x["id"] for x in one["accounts"][:2]], [x["id"] for x in two["accounts"]])
        self.assertRegex(one["accounts"][0]["id"], r"^proc:[0-9a-f]{16}$")
        self.assertEqual([(x["email"], x["label"]) for x in one["accounts"]], [(EMAIL, None), (None, None), (None, None), (None, None)])
        self.assertTrue(any("usage fetch failed" in r for r in records), "the log was watched")
        for text in (json.dumps(one), json.dumps(two), "\n".join(records)):
            for secret in (path, link, self.root, SETUP_TOKEN, PREFIX):
                self.assertNotIn(secret, text)
        self.assertNotIn(EMAIL, "\n".join(records) + "".join(x["id"] for x in one["accounts"]))

    def test_nothing_is_loaded_picked_refreshed_or_saved(self):
        import agent.credential_pool as pool_module
        import agent.credential_pool_plugin as plugin_module
        import hermes_cli.auth as auth_module
        a = self.folder("a")
        path = self.store(self.login("aa", a, **self.used_up(self.clock.now - 1)), self.login("bb", self.folder("b"), priority=1, last_status="dead"))
        CLI.answers = {a: 4.0}
        before = on_disk(path)
        touched = []

        def refuse(name):
            def call(*_args, **_kwargs):
                touched.append(name)
                raise AssertionError(name)
            return call
        targets = [(pool_module, "load_pool"), (plugin_module, "external_process_pool_key"), (plugin_module, "external_process_login"), (auth_module, "_save_auth_store")]
        targets += [(pool_module.CredentialPool, n) for n in dir(pool_module.CredentialPool)
                    if n in ("select", "_persist") or ("refresh" in n and callable(getattr(pool_module.CredentialPool, n)))]
        self.assertGreater(len(targets), 6)
        for owner, name in targets:
            patcher = mock.patch.object(owner, name, refuse(name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.assertEqual([x["state"] for x in self.claude(refresh=True)["accounts"]], ["ok", "unknown"])
        self.assertEqual(touched, [])
        self.assertEqual(on_disk(path), before)


class CostTest(ProcessLoginsCase):
    def ten_polls(self, answers):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        CLI.answers = {a: answers, b: answers}
        for _ in range(10):
            self.claude(refresh=True)
            self.clock.advance(6)
        self.assertEqual(sorted(CLI.asked), sorted([a, b]))

    def test_ten_good_polls_in_a_minute_are_one_read_per_login(self):
        self.ten_polls(12.0)

    def test_ten_failing_polls_in_a_minute_are_one_read_per_login(self):
        self.ten_polls(RuntimeError("down"))

    def test_a_login_two_bots_share_is_read_once_in_five_minutes(self):
        a = self.folder("a")
        for answer, state in ((12.0, "ok"), (RuntimeError("down"), "unknown")):
            with self.subTest(state):
                self.quota.reset()
                CLI.asked.clear()
                CLI.answers = {a: answer}
                self.store(self.login("aa", a), home=self.use_bot(None))
                self.assertEqual(self.claude()["state"], state)
                self.clock.advance(100)
                self.store(self.login("zz", a), home=self.use_bot("bob"))
                self.assertEqual(self.claude("bob", refresh=True)["state"], state)
                self.assertEqual(CLI.asked, [a])
                self.clock.advance(301)
                self.claude("bob")
                self.assertEqual(CLI.asked, [a, a])

    def test_while_another_bot_reads_a_login_it_is_said_to_be_read(self):
        a, hang = self.folder("a"), threading.Event()
        self.addCleanup(hang.set)
        self.store(self.login("aa", a), home=self.use_bot("bob"))
        self.store(self.login("aa", a), home=self.use_bot(None))
        CLI.answers = {a: hang}
        first = threading.Thread(target=lambda: self.quota._provider("default", "anthropic", False), daemon=True)
        first.start()
        end = time.monotonic() + 5
        while not CLI.asked and time.monotonic() < end:
            time.sleep(0.01)
        self.use_bot("bob")
        self.assertEqual([x["reason"] for x in self.quota._provider("bob", "anthropic", False)["accounts"]], ["Being read right now."])
        hang.set()
        first.join(10)
        self.clock.advance(1)
        self.quota._entries.clear()
        self.assertEqual([x["state"] for x in self.quota._provider("bob", "anthropic", False)["accounts"]], ["ok"])
        self.assertEqual(CLI.asked, [a])

    def test_a_clock_that_moves_back_does_not_open_a_read(self):
        a = self.folder("a")
        self.store(self.login("aa", a))
        CLI.answers = {a: 12.0}
        self.claude()
        self.clock.advance(-50)
        account = self.claude(refresh=True)["accounts"][0]
        self.assertEqual((CLI.asked, account["state"], account["reason"]), ([a], "unknown", "Not read: it was asked less than 5 minutes ago."))
        self.clock.advance(301)
        self.assertEqual(self.claude()["state"], "ok")

    def test_the_login_in_use_is_read_first_and_four_at_most(self):
        refs = [self.folder(f"f{i}") for i in range(7)]
        self.store(*[self.login(f"r{i}", ref, priority=i, **(self.used_up(self.clock.now + 90_000) if i < 5 else {})) for i, ref in enumerate(refs)])
        CLI.answers = {ref: 10.0 for ref in refs}
        accounts = self.claude()["accounts"]
        self.assertEqual(CLI.asked, [refs[5], refs[0], refs[1], refs[2]])
        self.assertEqual(len(accounts), 7)
        self.assertEqual((accounts[6]["state"], accounts[6]["reason"]), ("unknown", "Not read yet."))
        self.assertEqual(accounts[4]["back_at"], iso(self.clock.now + 90_000), "its return time needs no read")
        self.clock.advance(301)
        CLI.asked.clear()
        accounts = self.claude()["accounts"]
        self.assertEqual(CLI.asked, [refs[5], refs[3], refs[4], refs[6]], "then the ones that waited longest")
        self.assertEqual([w["id"] for w in accounts[0]["windows"]], ["limit", "five_hour", "week"], "its last numbers stay")

    def test_a_login_that_hangs_leaves_the_others_their_numbers_and_never_writes_late(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        self.seam("GET_TOTAL_SECONDS", 0.4)
        self.seam("QUOTA_TOTAL_SECONDS", 2.0)
        hang = threading.Event()
        self.addCleanup(hang.set)
        CLI.answers = {a: hang, b: 40.0}
        began = time.monotonic()
        row = self.claude()
        self.assertLess(time.monotonic() - began, 2.0)
        slow, good = row["accounts"]
        self.assertEqual((slow["state"], slow["reason"]), ("unknown", "Claude usage not readable: did not answer in time."))
        self.assertEqual((good["state"], good["windows"][0]["used_percent"]), ("ok", 40.0))
        cached = repr(self.quota._row_cache)
        hang.set()
        end = time.monotonic() + 5
        while any(t.name == "positronick-quota-usage" for t in threading.enumerate()) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(repr(self.quota._row_cache), cached)

    def test_a_read_is_cut_at_the_one_deadline_not_at_its_own_cap(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        self.seam("GET_TOTAL_SECONDS", 4.0)
        self.seam("QUOTA_TOTAL_SECONDS", 0.5)
        hang = threading.Event()
        self.addCleanup(hang.set)
        CLI.answers = {a: hang, b: 40.0}
        began = time.monotonic()
        accounts = self.claude()["accounts"]
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(({x["reason"] for x in accounts}, CLI.asked), ({"Claude usage not readable: did not answer in time."}, [a]))

    def test_after_the_deadline_no_login_is_asked_and_old_numbers_stay(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        CLI.answers = {a: 10.0, b: 20.0}
        self.claude()
        self.clock.advance(301)
        CLI.asked.clear()
        self.seam("QUOTA_TOTAL_SECONDS", 0.0)
        row = self.claude()
        self.assertEqual(CLI.asked, [])
        self.assertEqual([(x["state"], x["windows"][0]["used_percent"]) for x in row["accounts"]], [("stale", 10.0), ("stale", 20.0)])
        self.assertEqual((row["state"], row["as_of"], row["windows"][0]["used_percent"]), ("stale", iso(self.clock.now - 301), 10.0))

    def test_the_row_never_shows_another_logins_old_numbers(self):
        a, b = self.folder("a"), self.folder("b")
        self.store(self.login("aa", a), self.login("bb", b, priority=1))
        CLI.answers = {a: 95.0}
        self.assertEqual(self.claude()["windows"][0]["used_percent"], 95.0)
        self.clock.advance(301)
        self.store(self.login("aa", a, **self.used_up(self.clock.now + 60)), self.login("bb", b, priority=1))
        row = self.claude()  # b is in use now, and cannot be read
        self.assertEqual((row["state"], row["windows"]), ("unknown", []))


if __name__ == "__main__":
    unittest.main()
