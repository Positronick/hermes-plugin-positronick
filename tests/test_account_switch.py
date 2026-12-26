"""A ticket whose account is used up starts its next run on the bot's next account (``account_switch.py``).

Everything runs on stock's own code: its plugin manager and hook dispatch, its error classifier, its account list (``CredentialPool``). The keys and
logins are invented, the homes are temporary, and nothing reaches a network.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_account_switch.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import base64
import contextvars
import importlib.util
import json
import logging
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

import httpx

ROOT = pathlib.Path(__file__).resolve().parent.parent
KEY_A, KEY_B, KEY_C = ("sk-invented-" + "0" * 12 + letter for letter in ("-AAAA", "-BBBB", "-CCCC"))
URL, PROVIDER, MODEL = "http://127.0.0.1:9/v1", "fakeprov", "mock-model"
DAY = 86400.0
CONFIG = {"model": {"provider": PROVIDER, "default": MODEL}, "providers": {PROVIDER: {"name": PROVIDER, "base_url": URL, "api_mode": "chat_completions"}}}
try:
    from agent.credential_pool_selection import eligible_pool_entries as _eligible  # noqa: F401
    NEW_HERMES = True
except ImportError:  # 0.23.6
    NEW_HERMES = False
needs_new_hermes = unittest.skipUnless(NEW_HERMES, "this Hermes has no eligible_pool_entries: the feature is off there (OlderHermesTest)")


def load_plugin():
    name = "positronick_plugin"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def row(rid, key, priority, **more):
    return {"id": rid, "label": f"{rid}@example.com", "auth_type": "api_key", "priority": priority, "source": "manual", "access_token": key, "base_url": URL, **more}


def jwt(name, expires_in):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join((part({"alg": "none"}), part({"sub": name, "exp": int(time.time() + expires_in)}), "x"))


def login(rid, priority, expires_in=9 * DAY, **more):
    return {"id": rid, "label": f"{rid}@example.com", "auth_type": "oauth", "priority": priority, "source": "manual:device_code",
            "access_token": jwt(rid, expires_in), "refresh_token": f"refresh-{rid}-0", "base_url": "https://chatgpt.com/backend-api/codex", **more}


class Refused(Exception):
    """A provider's refusal, in the shape stock reads: ``status_code``, ``body`` and ``response.headers``."""

    def __init__(self, status, message="The usage limit has been reached", headers=None, **error):
        super().__init__(message)
        self.status_code = status
        self.body = {"error": {"message": message, "type": "usage_limit_reached", **error}}
        self.response = httpx.Response(status, headers=headers or {}, request=httpx.Request("POST", URL))


def used_up(away=3 * DAY, **more):
    return Refused(429, resets_at=int(time.time() + away), **more)


class Case(unittest.TestCase):
    """A temporary Hermes root, a ticket's environment, and the plugin registered through stock's own plugin manager."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="hb-account-switch-")
        self.addCleanup(shutil.rmtree, self.root, True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN", "HERMES_PROFILE", "ANTHROPIC", "OPENAI", "XAI"))}
        environ = mock.patch.dict(os.environ, {**clean, "HERMES_HOME": self.root, "HERMES_KANBAN_TASK": "t_example1",
                                               "CODEX_HOME": self.root + "/none", "CLAUDE_CONFIG_DIR": self.root + "/none"}, clear=True)
        environ.start()
        self.addCleanup(environ.stop)
        self.plugin = load_plugin()
        self.meta = sys.modules["positronick_ticket_meta"]
        self.switch = getattr(self.plugin, "account_switch", None)  # None on a version without the feature: the first test is then red, not broken
        if self.switch is not None:
            self.patch(self.switch, "SETTLE_SECONDS", 0.05)
        self.home(self.root)
        self.write([row("acc-a", KEY_A, 0), row("acc-b", KEY_B, 1)])

    def patch(self, target, name, value):
        patcher = mock.patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    # -- the homes and the account file
    def home(self, path, config=CONFIG):
        os.makedirs(path, exist_ok=True)
        pathlib.Path(path, "config.yaml").write_text(json.dumps(config))
        os.environ["HERMES_HOME"] = str(path)
        return path

    def bot(self):
        """A named bot under the root, which from here on is the bot the ticket belongs to."""
        return self.home(os.path.join(self.root, "profiles", "bot"))

    def write(self, rows, home=None, provider=PROVIDER):
        pathlib.Path(home or self.root, "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {provider: rows}}))

    def rows(self, home=None, provider=PROVIDER):
        store = json.loads(pathlib.Path(home or self.root, "auth.json").read_text())
        return {r["id"]: r for r in store["credential_pool"].get(provider, [])}

    def marked(self, home=None, provider=PROVIDER):
        return [rid for rid, r in self.rows(home, provider).items() if r.get("last_status") == "exhausted"]

    def next_pick(self, provider=PROVIDER, model=MODEL):
        """The account a new run would get."""
        from agent.credential_pool import load_pool
        entry = load_pool(provider).select(model=model)
        return entry.id if entry else None

    def table(self, name):
        with closing(self.meta.connect()) as conn:
            return [dict(r) for r in conn.execute(f"SELECT * FROM {name}")]

    # -- a ticket run
    def hooks(self):
        """A manager of stock with this plugin registered, installed as the process's own."""
        from hermes_cli import plugins as stock
        from hermes_cli.plugins_context import PluginContext
        from hermes_cli.plugins_manifest import PluginManifest
        manager = stock.PluginManager()
        manager._discovered = True
        self.plugin.register(PluginContext(PluginManifest(name="positronick"), manager))
        self.patch(stock, "get_plugin_manager", lambda: manager)
        self.addCleanup(sys.modules["positronick_delivery_watch"].stop)
        self.manager = manager
        return manager

    def refuse(self, error, key=KEY_A, provider=PROVIDER, base_url=URL, model=MODEL, turn=None):
        """One refused model call, the way stock's turn loop reports it: publish the turn, classify, tell the observers."""
        from agent.auxiliary_client import set_runtime_main
        from agent.error_classifier import classify_api_error
        turn = turn or {}
        set_runtime_main(turn.get("provider", provider), turn.get("model", model), base_url=turn.get("base_url", base_url), api_key=key)
        verdict = classify_api_error(error, provider=provider, model=model, base_url=base_url)
        self.manager.invoke_hook("api_request_error", task_id="t", turn_id="u", session_id="s", model=model, provider=provider, base_url=base_url,
                                 status_code=getattr(error, "status_code", None), reason=verdict.reason.value,
                                 error={"type": type(error).__name__, "message": str(error)})
        return verdict

    def run_ticket(self, error, **call):
        """A whole run that ends on this refusal, in a context of its own."""
        if not hasattr(self, "manager"):
            self.hooks()

        def run():
            verdict = self.refuse(error, **call)
            self.manager.invoke_hook("on_session_end", session_id="s", completed=False, failed=True)
            return verdict
        return contextvars.copy_context().run(run)

    def assertNothingDone(self, home=None, provider=PROVIDER):
        self.assertEqual(self.marked(home, provider), [])
        self.assertEqual((self.table("account_moves"), self.table("quota_seen")), ([], []))


@needs_new_hermes
class NextRunTest(Case):
    """The table of decisions, row by row."""

    def test_after_a_refused_ticket_run_the_next_pick_is_the_next_account(self):
        self.assertEqual(self.next_pick(), "acc-a")
        self.run_ticket(used_up())
        self.assertEqual(self.next_pick(), "acc-b")

    def test_an_account_that_was_not_refused_stays(self):  # near the limit, or usage unknown
        self.hooks().invoke_hook("on_session_end", session_id="s", completed=True)
        self.assertNothingDone()
        self.assertEqual(self.next_pick(), "acc-a")

    def test_a_known_return_time_is_kept_and_the_account_comes_back_then(self):
        error = used_up()
        self.run_ticket(error)
        (move,), ref = self.table("account_moves"), self.switch.account_ref
        back = error.body["error"]["resets_at"]
        self.assertEqual((move["profile"], move["provider"], move["from_id"], move["to_id"], move["why"], move["back_at"], move["undone_at"]),
                         ("default", PROVIDER, ref("acc-a"), ref("acc-b"), "used_up", back * 1000, None))
        self.assertEqual(self.rows()["acc-a"]["last_error_reset_at"], back)
        with mock.patch("time.time", return_value=back + 1.0):
            self.assertEqual(self.next_pick(), "acc-a")

    def test_a_402_without_a_time_moves_on_and_hermes_tries_again_after_an_hour(self):
        self.run_ticket(Refused(402, "Insufficient credits", type="billing_error"))
        self.assertEqual(self.next_pick(), "acc-b")
        (move,) = self.table("account_moves")
        self.assertAlmostEqual(move["back_at"] / 1000, time.time() + 3600, delta=30)
        with mock.patch("time.time", return_value=time.time() + 3700):
            self.assertEqual(self.next_pick(), "acc-a")

    def test_with_every_account_used_up_the_last_one_stays_and_only_we_note_its_time(self):
        self.run_ticket(used_up())
        error = used_up(2 * DAY)
        self.run_ticket(error, key=KEY_B)
        self.assertEqual(self.marked(), ["acc-a"])
        self.assertEqual(self.next_pick(), "acc-b", "the ticket waits on it, as without the plugin")
        self.assertEqual(self.table("quota_seen"), [{"profile": "default", "provider": PROVIDER, "account": self.switch.account_ref("acc-b"), "windows": None,
                                                     "as_of": None, "blocked_until": error.body["error"]["resets_at"] * 1000}])
        self.assertEqual(len(self.table("account_moves")), 1)

    def test_a_bot_with_one_account_behaves_as_today(self):
        self.write([row("acc-a", KEY_A, 0)])
        self.run_ticket(used_up())
        self.assertEqual((self.marked(), self.next_pick(), len(self.table("quota_seen"))), ([], "acc-a", 1))

    def test_a_note_leaves_a_saved_reading_alone(self):
        self.write([row("acc-a", KEY_A, 0)])
        with closing(self.meta.connect()) as conn, conn:
            conn.execute("INSERT INTO quota_seen VALUES ('default', ?, ?, '[1]', 7, NULL)", (PROVIDER, self.switch.account_ref("acc-a")))
        self.run_ticket(used_up())
        (seen,) = self.table("quota_seen")
        self.assertEqual((seen["windows"], seen["as_of"], seen["blocked_until"] is None), ("[1]", 7, False))


@needs_new_hermes
class WhichAccountTest(Case):
    """F1, F12: only the one account whose key the turn used, and only accounts already in the bot's list."""

    def test_a_key_that_is_in_no_list_marks_nothing(self):
        self.run_ticket(used_up(), key=KEY_C)
        self.assertNothingDone()

    def test_a_key_that_is_in_the_list_twice_marks_nothing(self):
        self.write([row("acc-a", KEY_A, 0), row("acc-a2", KEY_A, 1), row("acc-b", KEY_B, 2)])
        self.run_ticket(used_up())
        self.assertNothingDone()

    def test_a_refusal_of_a_fallback_marks_nothing(self):
        for turn in ({"provider": "otherprov"}, {"base_url": "http://127.0.0.1:8/v1"}, {"model": "other-model"}):
            with self.subTest(turn):
                self.run_ticket(used_up(), turn=turn)
                self.assertNothingDone()

    def test_the_error_of_another_call_is_not_used(self):
        from agent.auxiliary_client import set_runtime_main
        self.hooks()

        def run(reported):
            set_runtime_main(PROVIDER, MODEL, base_url=URL, api_key=KEY_A)
            self.manager.invoke_hook("transform_api_error_classification", error=used_up(message="one"))
            self.manager.invoke_hook("api_request_error", provider=PROVIDER, base_url=URL, model=MODEL, reason="rate_limit", status_code=429, error={"message": reported})
            self.manager.invoke_hook("on_session_end")
        contextvars.copy_context().run(run, "two")
        self.assertNothingDone()
        contextvars.copy_context().run(run, "one")
        self.assertEqual(self.marked(), ["acc-a"])

    def test_no_account_is_added_or_removed(self):
        before = self.rows()
        self.run_ticket(used_up())
        after = self.rows()
        self.assertEqual({k: (v["access_token"], v["priority"]) for k, v in after.items()}, {k: (v["access_token"], v["priority"]) for k, v in before.items()})
        self.assertIn(self.table("account_moves")[0]["to_id"], [self.switch.account_ref(rid) for rid in before])

    def test_an_account_for_another_address_is_not_a_next_account(self):
        self.write([row("acc-a", KEY_A, 0), {**row("acc-b", KEY_B, 1), "base_url": "http://127.0.0.1:7/v1"}])
        self.run_ticket(used_up())
        self.assertEqual((self.marked(), len(self.table("quota_seen"))), ([], 1))


@needs_new_hermes
class HiccupTest(Case):
    """F2: anything that isn't clearly a used-up account marks nothing."""

    def test_a_hiccup_or_a_signed_out_account_marks_nothing(self):
        cases = {
            "429 without a time": Refused(429, "Too many requests", type="rate_limit_error"),
            "429, back in 2 minutes": used_up(120),
            "429, just under 5 minutes": used_up(295),
            "429, back in the past": used_up(-3600),
            "429, the plan still has room": used_up(headers={"anthropic-ratelimit-unified-status": "allowed"}),
            "500": Refused(500, "Internal error", resets_at=int(time.time() + DAY)),
            "503": Refused(503, "Overloaded", resets_at=int(time.time() + DAY)),
            "401": Refused(401, "Invalid key", resets_at=int(time.time() + DAY)),
            "403": Refused(403, "Forbidden", resets_at=int(time.time() + DAY)),
            "timeout": TimeoutError("timed out"),
            "a 402 that only asks for a shorter answer": Refused(402, "You requested up to 65536 tokens, but can only afford 56272"),
        }
        for name, error in cases.items():
            with self.subTest(name):
                self.run_ticket(error)
                self.assertNothingDone()
                self.assertEqual(self.next_pick(), "acc-a")

    def test_a_little_over_5_minutes_counts(self):
        self.run_ticket(used_up(330))
        self.assertEqual(self.marked(), ["acc-a"])


@needs_new_hermes
class PrivacyTest(Case):
    """F3: no key, token, email or path in a table or a log line."""

    def test_nothing_private_is_stored_or_logged(self):
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage() + repr(record.exc_info))
        log = logging.getLogger("positronick.account_switch")
        self.addCleanup(log.setLevel, log.level)
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        self.run_ticket(used_up(message=f"limit reached for {KEY_A} of acc-a@example.com"))
        self.run_ticket(used_up(message=f"limit reached for {KEY_B}"), key=KEY_B)
        self.patch(self.switch.ticket_meta, "connect", mock.Mock(side_effect=OSError(f"{self.root}/x {KEY_B}")))
        self.run_ticket(used_up(4 * DAY), key=KEY_B)
        self.patch(self.switch, "_hermes", mock.Mock(side_effect=OSError(f"{self.root}/x {KEY_B}")))
        self.run_ticket(used_up(), key=KEY_B)
        self.assertEqual(len(records), 4, records)
        stored = "".join(repr(r) for name in ("account_moves", "quota_seen") for r in self.read(name))
        self.assertIn("used_up", stored)
        for private in (KEY_A, KEY_B, "acc-a", "acc-b", "@example.com", self.root, "limit reached"):
            self.assertNotIn(private, stored + "".join(records))
        self.assertNotIn(KEY_A, self.rows()["acc-a"]["last_error_message"], "Hermes's own function masks it")

    def read(self, name):
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            return conn.execute(f"SELECT * FROM {name}").fetchall()


@needs_new_hermes
class InheritedTest(Case):
    """F4: a list taken over from the default bot."""

    def test_an_inherited_plain_key_is_never_marked_or_copied(self):
        bot = self.bot()
        self.write([], home=bot)
        before = [pathlib.Path(home, "auth.json").read_bytes() for home in (self.root, bot)]
        self.assertEqual(self.next_pick(), "acc-a")
        self.run_ticket(used_up())
        self.assertEqual([pathlib.Path(home, "auth.json").read_bytes() for home in (self.root, bot)], before)
        self.assertNothingDone()

    def test_an_account_file_that_cannot_be_read_marks_nothing(self):
        pathlib.Path(self.bot(), "auth.json").write_text("{")
        self.run_ticket(used_up())
        self.assertNothingDone()

    def test_a_bots_own_list_is_marked_and_the_default_bots_is_not_touched(self):
        bot = self.bot()
        self.write([row("own-a", KEY_A, 0), row("own-b", KEY_B, 1)], home=bot)
        before = pathlib.Path(self.root, "auth.json").read_bytes()
        self.run_ticket(used_up())
        self.assertEqual((self.marked(bot), self.next_pick()), (["own-a"], "own-b"))
        self.assertEqual(pathlib.Path(self.root, "auth.json").read_bytes(), before)
        self.assertEqual([m["profile"] for m in self.table("account_moves")], ["bot"])

    def test_an_inherited_sign_in_is_marked_in_the_default_bots_list(self):
        for provider in ("openai-codex", "xai-oauth"):
            with self.subTest(provider):
                self.write([login("in-a", 0), login("in-b", 1)], provider=provider)
                bot = self.bot()
                self.write([], home=bot, provider=provider)
                a = self.rows(provider=provider)["in-a"]
                self.run_ticket(used_up(), key=a["access_token"], provider=provider, base_url=a["base_url"])
                self.assertEqual(self.marked(provider=provider), ["in-a"])
                self.assertEqual(self.rows(bot, provider), {}, "no login is copied into the bot")
                self.assertEqual(self.next_pick(provider), "in-b")


@needs_new_hermes
class VerdictTest(Case):
    """F6: looking at the error changes nothing."""

    def test_the_verdict_is_the_same_with_and_without_the_plugin(self):
        errors = [used_up(), Refused(402, "Insufficient credits"), Refused(401, "no"), Refused(500, "no"), TimeoutError("no")]
        from agent.error_classifier import classify_api_error

        def told(verdict):
            return {k: v for k, v in vars(verdict).items() if k != "error_context"}, set(verdict.error_context or {})
        without = [told(classify_api_error(e, provider=PROVIDER, model=MODEL)) for e in errors]
        self.assertEqual([told(self.run_ticket(e)) for e in errors], without)

    def test_the_hook_returns_none_on_every_path(self):
        look = self.switch.AccountSwitch(lambda: False).on_classify
        self.assertIsNone(look(error=used_up()))
        self.assertIsNone(look(error=used_up(), error_code="usage_window_and_credits_exhausted"))
        self.assertIsNone(look())
        with mock.patch.object(self.switch, "_hermes", side_effect=RuntimeError("no")):
            self.assertIsNone(look(error=used_up()))
        self.assertIsNone(self.switch.AccountSwitch(mock.Mock(side_effect=RuntimeError("no"))).on_classify(error=used_up()))

    def test_an_error_in_the_look_leaves_the_verdict_and_marks_nothing(self):
        self.patch(self.switch, "_hermes", mock.Mock(side_effect=RuntimeError("no")))
        self.assertEqual(self.run_ticket(used_up()).reason.value, "rate_limit")
        self.assertNothingDone()


@needs_new_hermes
class RunGoesOnTest(Case):
    """F7: it never breaks a run and never holds its end up for long."""

    def test_a_locked_database_costs_only_the_mark(self):
        self.patch(self.switch, "CLAIM_WAIT_MS", 100)
        with closing(self.meta.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.run_ticket(used_up())
        self.assertNothingDone()
        self.run_ticket(used_up())
        self.assertEqual(self.marked(), ["acc-a"], "the next refusal tries again")

    def test_an_error_inside_hermes_costs_only_the_mark(self):
        from agent.credential_pool import CredentialPool
        with mock.patch.object(CredentialPool, "_mark_exhausted", side_effect=TimeoutError("busy")):
            self.run_ticket(used_up())
        self.assertNothingDone()

    def test_the_refusal_itself_waits_for_nothing_and_the_end_waits_at_most_its_limit(self):
        self.assertLessEqual(self.switch.END_WAIT_SECONDS, 20.0)
        from hermes_cli.plugins import _resolve_hook_callback_timeout
        self.assertLess(self.switch.END_WAIT_SECONDS, _resolve_hook_callback_timeout())
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.patch(self.switch, "settle", lambda refusal: (started.set(), release.wait(30)))
        self.patch(self.switch, "END_WAIT_SECONDS", 0.4)
        self.hooks()
        begin = time.monotonic()
        contextvars.copy_context().run(self.refuse, used_up())
        self.assertLess(time.monotonic() - begin, 0.35)
        self.assertTrue(started.wait(5))
        begin = time.monotonic()
        self.manager.invoke_hook("on_session_end")
        self.assertTrue(0.3 < time.monotonic() - begin < 3)

    def test_retries_of_one_refusal_start_one_write(self):
        calls = []
        self.patch(self.switch, "settle", lambda refusal: (calls.append(1), time.sleep(0.3)))
        self.hooks()
        for _ in range(3):
            contextvars.copy_context().run(self.refuse, used_up())
        self.manager.invoke_hook("on_session_end")
        self.assertEqual(calls, [1])

    def test_a_plugin_whose_module_does_not_load_still_registers_its_tools(self):
        self.patch(self.plugin, "account_switch", None)
        self.assertNotIn("api_request_error", self.hooks()._hooks)
        self.assertIn("post_tool_call", self.manager._hooks)


@needs_new_hermes
class OnlyTicketsTest(Case):
    """F8: only a ticket's own run."""

    def test_outside_a_ticket_no_hook_is_registered(self):
        del os.environ["HERMES_KANBAN_TASK"]
        registered = self.hooks()._hooks
        self.assertFalse(set(self.switch.HOOKS) & set(registered))

    def test_hooks_that_are_there_do_nothing_outside_a_ticket(self):
        self.hooks()
        del os.environ["HERMES_KANBAN_TASK"]
        self.run_ticket(used_up())
        self.assertNothingDone()

    def test_a_delegated_child_does_nothing(self):
        from agent.delegation_context import delegated_child_context
        self.hooks()
        with delegated_child_context("child"):
            self.run_ticket(used_up())
        self.assertNothingDone()


@needs_new_hermes
class StandAsideTest(Case):
    def test_when_hermes_has_marked_the_account_we_write_nothing(self):
        from agent.credential_pool import load_pool
        self.patch(self.switch, "SETTLE_SECONDS", 0.5)
        self.hooks()

        def run():
            self.refuse(used_up())
            load_pool(PROVIDER).mark_exhausted_and_rotate(status_code=429, credential_id="acc-a", error_context={"reset_at": time.time() + DAY}, failure_reason="rate_limit")
            before = pathlib.Path(self.root, "auth.json").read_bytes()
            self.manager.invoke_hook("on_session_end")
            return before
        before = contextvars.copy_context().run(run)
        self.assertEqual(pathlib.Path(self.root, "auth.json").read_bytes(), before)
        self.assertEqual((self.table("account_moves"), self.table("quota_seen")), ([], []))

    def test_it_waits_2_seconds_before_it_looks_again(self):
        source = (ROOT / "account_switch.py").read_text()
        self.assertIn("\nSETTLE_SECONDS = 2.0 ", source)


@needs_new_hermes
class LastReadyTest(Case):
    """F13: two runs refused in the same moment, one on each account."""

    def refusal(self, key, away=3 * DAY):
        until = time.time() + away
        return SimpleNamespace(provider=PROVIDER, base_url=URL, model=MODEL, key=key, details={"reset_at": until}, reason="rate_limit", until=until, status=429)

    def test_two_runs_on_two_accounts_never_mark_both(self):
        real, answers = self.switch._ready_ids, []

        def slow(*args):  # without the claim both would read "two ready" before either one marks
            found = real(*args)
            time.sleep(0.4)
            return found
        self.patch(self.switch, "_ready_ids", slow)
        threads = [threading.Thread(target=lambda k=key: answers.append(self.switch.settle(self.refusal(k)))) for key in (KEY_A, KEY_B)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(answers), ["last one", "marked"])
        self.assertEqual((len(self.marked()), len(self.table("account_moves")), len(self.table("quota_seen"))), (1, 1, 1))

    def test_an_account_that_is_signed_out_is_not_ready(self):
        self.write([row("acc-a", KEY_A, 0), row("acc-b", KEY_B, 1, last_status="dead", last_status_at=time.time())])
        self.assertEqual(self.switch.settle(self.refusal(KEY_A)), "last one")
        self.assertEqual(self.marked(), [])

    def test_the_moves_kept_per_bot_are_limited(self):
        self.patch(self.switch, "KEEP_MOVES", 2)
        with closing(self.meta.connect()) as conn, conn:
            for profile in ("default", "default", "default", "other"):
                conn.execute("INSERT INTO account_moves (profile, provider, from_id, why, at) VALUES (?, 'p', 'x', 'used_up', 1)", (profile,))
        self.assertEqual(self.switch.settle(self.refusal(KEY_A)), "marked")
        self.assertEqual([m["profile"] for m in self.table("account_moves")], ["default", "other", "default"])


WORKER = r"""
import json, os, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
import _live_home_guard
import test_account_switch as t
from hermes_cli import auth
server, me = pathlib.Path(sys.argv[2]), sys.argv[3]

def renew(access_token, refresh_token, **_kwargs):  # a login server: every refresh token works once
    with open(server / "calls", "a") as handle:
        handle.write(me + "\n")
    name, number = refresh_token.rsplit("-", 1)
    (server / refresh_token).mkdir()  # raises when this token was used before
    time.sleep(0.2)
    return {"access_token": t.jwt(name, 9 * t.DAY), "refresh_token": f"{name}-{int(number) + 1}", "last_refresh": "2030-01-01T00:00:00Z"}
auth.refresh_codex_oauth_pure = renew

plugin = t.load_plugin()
print("ready", flush=True)
sys.stdin.readline()
if me == "default":
    from agent.credential_pool import load_pool
    print(load_pool("openai-codex").select().id)
else:
    print(plugin.account_switch.settle(t.SimpleNamespace(provider="openai-codex", base_url=sys.argv[5], model="m", key=sys.argv[4], details={"reset_at": time.time() + t.DAY},
                                                         reason="rate_limit", until=time.time() + t.DAY, status=429)))
"""


@needs_new_hermes
class LoginsTest(Case):
    """F9: a mark never costs a login. The next login's token has run out, so whoever takes that login has to renew it."""

    CODEX = "openai-codex"

    def setUp(self):
        super().setUp()
        self.write([login("in-a", 0), login("in-b", 1, expires_in=-60), login("in-c", 2)], provider=self.CODEX)
        self.a = self.rows(provider=self.CODEX)["in-a"]

    def refusal(self):
        until = time.time() + DAY
        return SimpleNamespace(provider=self.CODEX, base_url=self.a["base_url"], model="m", key=self.a["access_token"], details={"reset_at": until},
                               reason="rate_limit", until=until, status=429)

    def tokens(self):
        return {k: (v["access_token"], v["refresh_token"]) for k, v in self.rows(provider=self.CODEX).items()}

    def test_a_mark_renews_no_login_with_any_strategy(self):
        from hermes_cli import auth
        renew = self.patch(auth, "refresh_codex_oauth_pure", mock.Mock(side_effect=AssertionError("renewed")))
        probe = self.patch(auth, "_probe_codex_quota_restored", mock.Mock(return_value=None))
        start = [login("in-a", 0), login("in-b", 1, expires_in=-60), login("in-c", 2)]
        for strategy in ("fill_first", "round_robin", "least_used", "random"):
            for home in (self.root, os.path.join(self.root, "profiles", "bot")):
                with self.subTest(strategy=strategy, inherited=home != self.root):
                    self.home(home, {**CONFIG, "credential_pool_strategies": {self.CODEX: strategy}})
                    self.write(start, provider=self.CODEX)
                    self.a = self.rows(provider=self.CODEX)["in-a"]
                    before = self.tokens()
                    self.assertEqual(self.switch.settle(self.refusal()), "marked")
                    self.assertEqual((self.tokens(), self.marked(provider=self.CODEX)), (before, ["in-a"]))
        self.assertEqual((renew.call_count, probe.call_count), (0, 0))

    def test_a_mark_on_each_shared_sign_in_changes_no_login_of_the_default_bot(self):
        """Of every provider whose inherited logins may be marked, with the next login run out: each stored login is the same afterwards."""
        import agent.anthropic_credentials as claude
        from agent.credential_pool import CredentialPool
        self.patch(claude, "read_claude_code_credentials", lambda *a, **k: None)  # never this machine's own Claude login
        refresh = self.patch(CredentialPool, "_refresh_entry", mock.Mock(side_effect=AssertionError("renewed")))
        status = ("last_", "failure_reason", "cooldown_kind", "model_cooldown", "request_count", "transient_")
        for provider in sorted(self.switch.SHARED_SIGN_INS):
            with self.subTest(provider):
                more = {"expires_at_ms": int(time.time() * 1000) + 10 ** 9, "scope": "inference:invoke", "base_url": URL}
                self.write([login("in-a", 0, **more), login("in-b", 1, expires_in=-60, **{**more, "expires_at_ms": 1}), login("in-c", 2, **more)], provider=provider)
                bot = self.bot()
                self.write([], home=bot, provider=provider)
                before, until = self.rows(provider=provider), time.time() + DAY
                refusal = SimpleNamespace(provider=provider, base_url=URL, model="m", key=before["in-a"]["access_token"], details={"reset_at": until},
                                          reason="rate_limit", until=until, status=429)
                self.assertEqual(self.switch.settle(refusal), "marked")
                after = self.rows(provider=provider)

                def kept(rows):
                    return {rid: {k: v for k, v in r.items() if not k.startswith(status)} for rid, r in rows.items()}
                self.assertEqual(kept(after), kept(before))
                self.assertTrue(after["in-a"].get("last_status") == "exhausted" or after["in-a"].get("model_cooldowns"), after["in-a"])
                self.assertEqual(self.rows(bot, provider), {}, "no login is copied into the bot")
        self.assertEqual(refresh.call_count, 0)

    def test_a_login_renewed_by_another_process_meanwhile_is_kept(self):
        fresh, real, looks = login("in-b", 1, refresh_token="refresh-in-b-1"), self.switch._may_mark, []

        def renewed_after_our_load(*args):
            looks.append(1)
            if len(looks) == 2:  # the second look comes right before the mark
                rows = self.rows(provider=self.CODEX)
                self.write([rows["in-a"], fresh, rows["in-c"]], provider=self.CODEX)
            return real(*args)
        for home in (self.root, os.path.join(self.root, "profiles", "bot")):
            with self.subTest(inherited=home != self.root):
                self.home(home)
                self.write([self.a, login("in-b", 1, expires_in=-60), login("in-c", 2)], provider=self.CODEX)
                looks.clear()
                with mock.patch.object(self.switch, "_may_mark", renewed_after_our_load):
                    self.assertEqual(self.switch.settle(self.refusal()), "marked")
                self.assertEqual(self.tokens()["in-b"], (fresh["access_token"], fresh["refresh_token"]))
                self.assertEqual(self.marked(provider=self.CODEX), ["in-a"])

    def test_three_processes_at_once_lose_no_login(self):
        server = pathlib.Path(self.root, "login-server")
        server.mkdir()
        bots = {name: self.home(os.path.join(self.root, "profiles", name)) for name in ("one", "two")}
        workers = {}
        for name, home in {**bots, "default": self.root}.items():
            workers[name] = subprocess.Popen([sys.executable, "-c", WORKER, str(ROOT / "tests"), str(server), name, self.a["access_token"], self.a["base_url"]],
                                             env={**os.environ, "HERMES_HOME": str(home)}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True)
        for name, worker in workers.items():
            self.addCleanup(worker.kill)
            self.assertEqual(worker.stdout.readline(), "ready\n", name)
        for worker in workers.values():
            worker.stdin.write("go\n")
            worker.stdin.flush()
        done = {name: worker.communicate(timeout=60) for name, worker in workers.items()}
        self.assertEqual({name: worker.returncode for name, worker in workers.items()}, dict.fromkeys(workers, 0), done)
        self.assertEqual(sorted(done[name][0].strip() for name in bots), ["already marked", "marked"], done)
        self.assertEqual((server / "calls").read_text().split(), ["default"], "the default bot's own pick renews the login once, and a mark never does")
        self.assertEqual(self.marked(provider=self.CODEX), ["in-a"])
        after = self.rows(provider=self.CODEX)
        self.assertEqual(set(after), {"in-a", "in-b", "in-c"})
        for rid, stored in after.items():
            self.assertFalse((server / stored["refresh_token"]).exists(), f"{rid}: the stored token was already used, the login is lost")
        for home in bots.values():
            self.assertFalse(pathlib.Path(home, "auth.json").exists() and self.rows(home, self.CODEX), "no login is copied into a bot")
        self.assertEqual((after["in-b"]["refresh_token"], self.next_pick(self.CODEX)), ("refresh-in-b-1", "in-b"))


CHILD = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
import _live_home_guard
import test_account_switch as t
role, *args = sys.argv[2:]
if role == "store":  # another Hermes process that renews a login holds the lock of that account file
    import pathlib
    from hermes_cli.auth import _auth_store_lock
    held = _auth_store_lock(target_path=pathlib.Path(args[0]))
    held.__enter__()
elif role == "database":  # another bot in the middle of a write
    t.load_plugin()
    conn = sys.modules["positronick_ticket_meta"].connect()
    conn.execute("BEGIN IMMEDIATE")
else:  # another ticket run, slow between its check and its mark
    switch = t.load_plugin().account_switch
    real = switch._ready_ids
    switch._ready_ids = lambda *a: (real(*a), time.sleep(0.5))[0]
print("ready", flush=True)
sys.stdin.readline()
if role == "settle":
    until = time.time() + t.DAY
    print(switch.settle(t.SimpleNamespace(provider=args[0], base_url=args[1], model="m", key=args[2], details={"reset_at": until}, reason="rate_limit",
                                          until=until, status=429)))
"""


@needs_new_hermes
class LockOrderTest(Case):
    """Hermes's locks first, ours last: nobody waits for our database while we wait for Hermes, and Hermes waits for us at most a moment."""

    def child(self, *args, home=None):
        """Another process, which has what it should hold when this returns, and gives it back at ``release``."""
        child = subprocess.Popen([sys.executable, "-c", CHILD, str(ROOT / "tests"), *map(str, args)], env={**os.environ, "HERMES_HOME": str(home or self.root)},
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (child.kill(), child.communicate()))
        self.assertEqual(child.stdout.readline(), "ready\n")
        return child

    def release(self, child):
        out, err = child.communicate("go\n", timeout=60)
        self.assertEqual(child.returncode, 0, err)
        return out.strip()

    def refusal(self, provider=PROVIDER, key=KEY_A):
        until = time.time() + DAY
        return SimpleNamespace(provider=provider, base_url=URL, model="m", key=key, details={"reset_at": until}, reason="rate_limit", until=until, status=429)

    def start(self, refusal):
        """``settle`` in the background. Returns its thread and the list its answer (or its error) goes into."""
        answers = []

        def run():
            try:
                answers.append(self.switch.settle(refusal))
            except Exception as exc:  # noqa: BLE001 - the test looks at it
                answers.append(exc)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, answers

    def write_while_waiting(self, store, refusal):
        """The seconds another write to our database takes while ``settle`` waits for the lock on *store*; then ``settle``'s answer."""
        holder = self.child("store", store)
        thread, answers = self.start(refusal)
        time.sleep(1.0)
        self.assertEqual(answers, [], "it waits for Hermes's lock")
        begin = time.monotonic()
        try:
            self.meta.put_item("default", "t_other", {"size": "S"})
        except sqlite3.OperationalError as exc:
            self.fail(f"another bot's write failed after {time.monotonic() - begin:.1f} s: {exc}")
        took = time.monotonic() - begin
        self.release(holder)
        thread.join(30)
        return took, answers

    def sign_ins(self):
        more = {"expires_at_ms": int(time.time() * 1000) + 10 ** 9, "base_url": URL}
        import agent.anthropic_credentials as claude
        self.patch(claude, "read_claude_code_credentials", lambda *a, **k: None)  # never this machine's own Claude login
        return [login("in-a", 0, **more), login("in-b", 1, **more)]

    def store_is_free(self, home=None):
        from hermes_cli.auth import _auth_store_lock
        found = []

        def look():  # in a thread of its own: Hermes lets the thread that holds the lock in again
            try:
                with _auth_store_lock(0, target_path=pathlib.Path(home or self.root, "auth.json")):
                    found.append(True)
            except TimeoutError:
                found.append(False)
        thread = threading.Thread(target=look)
        thread.start()
        thread.join(10)
        return found == [True]

    def test_a_write_to_our_database_does_not_wait_for_hermes(self):
        took, answers = self.write_while_waiting(os.path.join(self.root, "auth.json"), self.refusal())
        self.assertLess(took, 0.5)
        self.assertEqual((answers, self.marked()), (["marked"], ["acc-a"]))

    def test_nor_for_the_default_bots_lock_when_the_sign_in_is_taken_over(self):
        rows = self.sign_ins()
        self.write(rows, provider="anthropic")
        self.write([], home=self.bot(), provider="anthropic")
        took, answers = self.write_while_waiting(os.path.join(self.root, "auth.json"), self.refusal("anthropic", rows[0]["access_token"]))
        self.assertLess(took, 0.5)
        self.assertEqual((answers, len(self.table("account_moves"))), (["marked"], 1))

    def test_nor_for_the_default_bots_lock_when_the_bot_has_its_own_sign_ins(self):
        """Hermes compares such a list with the default bot's when it loads it, and takes both locks for that."""
        rows, bot = self.sign_ins(), self.bot()
        self.write([login("root-x", 0)], provider="anthropic")
        self.write(rows, home=bot, provider="anthropic")
        took, answers = self.write_while_waiting(os.path.join(self.root, "auth.json"), self.refusal("anthropic", rows[0]["access_token"]))
        self.assertLess(took, 0.5)
        self.assertEqual((answers, len(self.table("account_moves"))), (["marked"], 1))

    def test_a_plain_list_of_the_bots_own_does_not_wait_for_the_default_bots_lock(self):
        bot = self.bot()
        self.write([row("own-a", KEY_A, 0), row("own-b", KEY_B, 1)], home=bot)
        self.child("store", os.path.join(self.root, "auth.json"))
        thread, answers = self.start(self.refusal())
        thread.join(5)
        self.assertEqual((answers, self.marked(bot)), (["marked"], ["own-a"]))

    def test_our_database_is_opened_before_hermes_is_locked(self):
        """Opening it creates tables and has a longer wait of its own."""
        real, free = self.meta.connect, []
        self.patch(self.switch.ticket_meta, "connect", lambda: (free.append(self.store_is_free()), real())[1])
        self.assertEqual(self.switch.settle(self.refusal()), "marked")
        self.assertEqual(free, [True])

    def test_a_locked_database_holds_hermes_up_for_a_second_at_most(self):
        self.assertLessEqual(self.switch.CLAIM_WAIT_MS, 1000)
        self.child("database")
        begin = time.monotonic()
        with self.assertRaises(sqlite3.OperationalError):
            self.switch.settle(self.refusal())
        self.assertTrue(0.8 < time.monotonic() - begin < 3, time.monotonic() - begin)
        self.assertTrue(self.store_is_free())
        self.assertEqual(self.marked(), [])

    def test_a_lock_that_stays_held_costs_only_the_mark(self):
        self.patch(self.switch, "STORE_WAIT_SECONDS", 1.5)
        holder = self.child("store", os.path.join(self.root, "auth.json"))
        with self.assertLogs("positronick.account_switch", "INFO") as logs:
            begin = time.monotonic()
            self.run_ticket(used_up())
            took = time.monotonic() - begin
        self.assertEqual(logs.output, ["WARNING:positronick.account_switch:account switch: the used-up account was not set aside (TimeoutError)"])
        self.assertTrue(1.3 < took < 4, took)
        self.release(holder)
        self.assertNothingDone()
        self.run_ticket(used_up())
        self.assertEqual(self.marked(), ["acc-a"], "the next refusal tries again")

    def test_both_locks_share_one_deadline_that_fits_into_the_wait_at_the_end(self):
        switch = self.switch
        settle_seconds = 2.0  # the real one: setUp shortens it. Hermes rounds the last wait for a lock up to a second.
        self.assertLess(settle_seconds + 1.0 + switch.STORE_WAIT_SECONDS + switch.CLAIM_WAIT_MS / 1000, switch.END_WAIT_SECONDS)
        rows, bot = self.sign_ins(), self.bot()
        self.write(rows, provider="anthropic")
        self.write([], home=bot, provider="anthropic")
        self.patch(switch, "STORE_WAIT_SECONDS", 3.0)
        own = self.child("store", os.path.join(bot, "auth.json"))
        self.child("store", os.path.join(self.root, "auth.json"))
        begin = time.monotonic()
        thread, answers = self.start(self.refusal("anthropic", rows[0]["access_token"]))
        time.sleep(1.5)
        self.release(own)  # the first lock comes after half the time, the second one never
        thread.join(30)
        self.assertLess(time.monotonic() - begin, 4.0)
        self.assertIsInstance(answers[0], TimeoutError)
        self.assertTrue(self.store_is_free(bot), "the first lock is given back")
        self.assertEqual(self.marked(provider="anthropic"), [])

    def slow_keychain(self, seconds):
        """Hermes borrows an invented Claude Code login from a ``security`` of our own, which takes *seconds*. Returns its token and the log of the reads."""
        import agent.anthropic_credentials as claude
        self.patch(claude, "platform", SimpleNamespace(system=lambda: "Darwin"))  # Hermes asks the Keychain only on a Mac
        tools, reads, token = pathlib.Path(self.root, "bin"), pathlib.Path(self.root, "reads"), jwt("claude", 9 * DAY)
        tools.mkdir(exist_ok=True)
        answer = json.dumps({"claudeAiOauth": {"accessToken": token, "refreshToken": "refresh-claude-0", "expiresAt": int(time.time() * 1000) + 10 ** 9}})
        (tools / "security").write_text(f"#!/bin/sh\necho read >> '{reads}'\nsleep {seconds}\necho '{answer}'\n")
        (tools / "security").chmod(0o755)
        reads.write_text("")
        os.environ.update(HOME=self.root, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        self.assertEqual(shutil.which("security"), str(tools / "security"))
        return token, reads

    def claude_refusal(self, token, status):
        refusal = self.refusal("anthropic", token)
        refusal.base_url, refusal.status = "https://api.anthropic.com", status
        refusal.reason = "billing" if status == 402 else "rate_limit"
        return refusal

    def assertClaudeLoginMarked(self):
        (stored,) = [r for r in self.rows(provider="anthropic").values() if r["source"] == "claude_code"]
        self.assertTrue(stored.get("last_status") == "exhausted" or stored.get("model_cooldowns"), stored)

    def test_a_write_to_our_database_does_not_wait_for_the_keychain(self):
        """Hermes reads it when it loads the list, and after a 402 on that login once more in its rotation, which we leave out."""
        for status in (429, 402):
            with self.subTest(status):
                token, reads = self.slow_keychain(4)
                self.write([login("in-a", 1, base_url="https://api.anthropic.com")], provider="anthropic")
                thread, answers = self.start(self.claude_refusal(token, status))
                longest = 0.0
                while thread.is_alive():
                    begin = time.monotonic()
                    try:
                        self.meta.put_item("default", "t_other", {"size": "S"})
                    except sqlite3.OperationalError as exc:
                        self.fail(f"another bot's write failed after {time.monotonic() - begin:.1f} s: {exc}")
                    longest = max(longest, time.monotonic() - begin)
                    time.sleep(0.05)
                self.assertLess(longest, 0.5)
                self.assertEqual((answers, reads.read_text().split()), (["marked"], ["read"]))
                self.assertClaudeLoginMarked()

    def test_a_list_that_loads_past_the_deadline_marks_nothing(self):
        import agent.credential_pool as pools
        real = pools.load_pool
        self.patch(self.switch, "STORE_WAIT_SECONDS", 0.5)
        self.hooks()
        with mock.patch.object(pools, "load_pool", lambda provider: (time.sleep(0.8), real(provider))[1]):
            with self.assertLogs("positronick.account_switch", "INFO") as logs:
                begin = time.monotonic()
                self.run_ticket(used_up())
                took = time.monotonic() - begin
        self.assertEqual(logs.output, ["WARNING:positronick.account_switch:account switch: the used-up account was not set aside (TimeoutError)"])
        self.assertLess(took, 4)
        self.assertNothingDone()
        self.assertTrue(self.store_is_free())
        self.run_ticket(used_up())
        self.assertEqual(self.marked(), ["acc-a"], "the next refusal tries again")

    def settle_with_our_lock_watched(self, refusal):
        real_ready, locked = self.switch._ready_ids, []

        def ready_ids(*args):
            locked.append(self.opened[-1].in_transaction)
            return real_ready(*args)
        with mock.patch.object(self.switch, "_ready_ids", ready_ids):
            answer, slow = self.with_our_lock_watched(lambda: self.switch.settle(refusal))
        if not slow:
            self.assertEqual(locked, [True], "the check runs inside our lock, so the watch was on")
        return answer, slow

    def with_our_lock_watched(self, work):
        """The answer of *work*, and every slow thing it began while our database was locked: a process, a connection, a sleep, a lock, Hermes's quota probe."""
        import socket
        from hermes_cli import auth
        real_connect, opened, slow, said = self.meta.connect, [], [], []
        self.opened = opened
        others = set(threading.enumerate()) - {threading.current_thread()}  # left over from other tests

        def connect(**wait):
            opened.append(real_connect(**wait))
            opened[-1].set_trace_callback(said.append)
            return opened[-1]

        def watched(name, real):
            def call(*args, **kwargs):
                if opened and opened[-1].in_transaction and threading.current_thread() not in others:
                    slow.append(name)  # Hermes catches many errors, so raising alone would not be seen
                    raise AssertionError(f"{name} while our database is locked")
                return real(*args, **kwargs)
            return call
        with mock.patch.object(self.switch.ticket_meta, "connect", connect), \
                mock.patch.object(auth, "_probe_codex_quota_restored", watched("the quota probe", lambda *_args, **_kwargs: None)), \
                mock.patch.object(subprocess, "run", watched("subprocess.run", subprocess.run)), \
                mock.patch.object(subprocess.Popen, "__init__", watched("subprocess.Popen", subprocess.Popen.__init__)), \
                mock.patch.object(socket.socket, "connect", watched("socket.connect", socket.socket.connect), create=True), \
                mock.patch.object(time, "sleep", watched("time.sleep", time.sleep)), \
                mock.patch.object(auth, "_kernel_lock", watched("_kernel_lock", auth._kernel_lock)):
            try:
                answer = work()
            except AssertionError as exc:
                answer = str(exc)
        self.assertIn("BEGIN IMMEDIATE", said, "our database was locked, so the watch was on")
        return answer, slow

    def test_nothing_slow_runs_while_our_database_is_locked(self):
        """The rule itself: every bot writes to this database, so whatever can wait has to come before our lock."""
        for status in (429, 402):
            with self.subTest("the Claude Code login", status=status):
                token, _reads = self.slow_keychain(0)
                self.write([login("in-a", 1, base_url="https://api.anthropic.com")], provider="anthropic")
                self.assertEqual(self.settle_with_our_lock_watched(self.claude_refusal(token, status)), ("marked", []))
                self.assertClaudeLoginMarked()
        more = {"expires_at_ms": int(time.time() * 1000) + 10 ** 9, "scope": "inference:invoke", "base_url": URL}
        for provider, status in ((provider, status) for provider in sorted(self.switch.SHARED_SIGN_INS) for status in (429, 402)):
            with self.subTest("a sign-in of the default bot", provider=provider, status=status):
                self.write([login("in-a", 0, **more), login("in-b", 1, expires_in=-60, **{**more, "expires_at_ms": 1}), login("in-c", 2, **more)], provider=provider)
                self.write([], home=self.bot(), provider=provider)
                refusal = self.refusal(provider, self.rows(provider=provider)["in-a"]["access_token"])
                refusal.status, refusal.reason = status, "billing" if status == 402 else "rate_limit"
                self.assertEqual(self.settle_with_our_lock_watched(refusal), ("marked", []))
        with self.subTest("a ChatGPT account that is still set aside, which Hermes would ask about"):
            aside = {"last_status": "exhausted", "last_status_at": time.time() - 60, "last_error_code": 429, "last_error_reset_at": time.time() + DAY}
            self.write([login("in-a", 0), login("in-b", 1, **aside), login("in-c", 2)], provider="openai-codex")
            self.write([], home=self.bot(), provider="openai-codex")
            in_a = self.rows(provider="openai-codex")["in-a"]
            refusal = self.refusal("openai-codex", in_a["access_token"])
            refusal.base_url = in_a["base_url"]
            self.assertEqual(self.settle_with_our_lock_watched(refusal), ("marked", []))
        bot = self.bot()
        self.write([row("own-a", KEY_A, 0), row("own-b", KEY_B, 1)], home=bot)
        with self.subTest("plain keys of the bot's own"):
            self.assertEqual(self.settle_with_our_lock_watched(self.refusal()), ("marked", []))
        with self.subTest("the last ready account"):
            self.assertEqual(self.settle_with_our_lock_watched(self.refusal(key=KEY_B)), ("last one", []))

    def test_nothing_slow_runs_while_our_database_is_locked_for_an_undo(self):
        token, _reads = self.slow_keychain(0)
        self.write([login("in-a", 1, base_url="https://api.anthropic.com")], provider="anthropic")
        self.assertEqual(self.switch.settle(self.claude_refusal(token, 402)), "marked")
        (borrowed,) = [rid for rid, r in self.rows(provider="anthropic").items() if r["source"] == "claude_code"]
        self.assertEqual(self.with_our_lock_watched(lambda: self.switch.undo("anthropic", self.switch.account_ref(borrowed))), (True, []))
        self.assertEqual(self.marked(provider="anthropic"), [])

    def test_nothing_slow_runs_while_our_database_is_locked_for_a_reading(self):
        quota = sys.modules["positronick_quota"] if "positronick_quota" in sys.modules else self.switch._helper("quota.py")
        quota.reset()
        self.addCleanup(quota.reset)

        def fetch(_provider, _on_error, **_kwargs):
            time.sleep(0.01)  # a slow provider
            return SimpleNamespace(windows=[SimpleNamespace(label="Current week", used_percent=41.0, reset_at=None)], plan=None)
        self.patch(quota, "_usage_fetcher", fetch)
        self.patch(quota, "_read_config", lambda: {})
        self.patch(quota, "_process_route", lambda _cfg: None)
        self.write([login("in-a", 0)], provider="anthropic")
        answer, slow = self.with_our_lock_watched(lambda: quota._provider("default", "anthropic", False)["state"])
        self.assertEqual((answer, slow), ("ok", []))
        self.assertEqual([seen["account"] for seen in self.table("quota_seen")], [self.switch.account_ref("in-a")])

    def test_two_bots_refused_at_once_on_one_shared_list_never_mark_both(self):
        self.write([login("in-a", 0), login("in-b", 1)], provider="openai-codex")
        rows = self.rows(provider="openai-codex")
        runs = [self.child("settle", "openai-codex", rows[rid]["base_url"], rows[rid]["access_token"], home=self.home(os.path.join(self.root, "profiles", name)))
                for name, rid in (("one", "in-a"), ("two", "in-b"))]
        for run in runs:
            run.stdin.write("go\n")
            run.stdin.flush()
        self.assertEqual(sorted(run.communicate(timeout=60)[0].strip() for run in runs), ["last one", "marked"])
        self.assertEqual(len(self.marked(provider="openai-codex")), 1)


@needs_new_hermes
class MissingInternalsTest(Case):
    def test_everything_there_is_on(self):
        self.assertEqual(self.switch.status(), {"on": True, "why": ""})

    def test_each_missing_or_changed_internal_turns_it_off_and_the_run_goes_on(self):
        import importlib
        from agent.credential_pool import CredentialPool
        gone = [(importlib.import_module(module), name) for module, name in self.switch._NEEDED if name not in ("FailoverReason", "CredentialPool")]
        self.hooks()
        # Stock's own turn uses some of these too, so its verdict is taken before the internal goes, and only our hooks run without it.
        owners = [(next(cls for cls in CredentialPool.__mro__ if name in vars(cls)), name) for name in self.switch._POOL_METHODS]
        for target, name in gone + owners:
            with self.subTest(name):
                saved = getattr(target, name)
                delattr(target, name)
                try:
                    status = self.switch.status()
                    self.observe(used_up())
                finally:
                    setattr(target, name, saved)
                self.assertFalse(status["on"])
                self.assertIn(name, status["why"])
                self.assertNothingDone()
        with mock.patch.object(CredentialPool, "_mark_failed_entry", lambda self, status_code: None):
            self.assertIn("other arguments", self.switch.status()["why"])
            self.observe(used_up())
        self.assertNothingDone()

    def test_every_step_we_replace_on_our_own_list_is_checked_first(self):
        """One that Hermes renames would otherwise run again, unnoticed: a renewal, or a wait while our database is locked."""
        replaced = vars(self.switch._offline(SimpleNamespace()))
        self.assertIn("_sync_anthropic_entry_from_credentials_file", replaced)
        self.assertLessEqual(set(replaced), set(self.switch._POOL_METHODS))

    def test_the_search_for_a_newer_claude_code_login_is_left_out(self):
        """Hermes 1.1.0 looks for one while it marks, and asks the Keychain for it."""
        import agent.anthropic_credentials as claude
        from agent.credential_pool import CredentialPool, load_pool
        if not hasattr(CredentialPool, "_maybe_hydrate_claude_code_row"):
            self.skipTest("this Hermes has no such search")
        read = self.patch(claude, "read_claude_code_credentials", mock.Mock(return_value=None))
        self.write([login("in-a", 0)], provider="anthropic")
        for ours in (False, True):
            pool = load_pool("anthropic")
            self.write([login("in-a", 0), {**login("in-b", 1), "source": "claude_code", "claude_owner_fp": "x"}], provider="anthropic")
            read.reset_mock()
            (self.switch._offline(pool) if ours else pool)._maybe_hydrate_claude_code_row(True)
            self.assertEqual(read.call_count, 0 if ours else 1)
            self.write([login("in-a", 0)], provider="anthropic")

    def observe(self, error):
        def run():
            answers = self.manager.invoke_hook("transform_api_error_classification", error=error)
            answers += self.manager.invoke_hook("api_request_error", provider=PROVIDER, base_url=URL, model=MODEL, reason="rate_limit", status_code=429,
                                                error={"message": str(error)})
            return answers + self.manager.invoke_hook("on_session_end")
        self.assertEqual(contextvars.copy_context().run(run), [])

    def test_a_missing_hook_registers_nothing(self):
        from hermes_cli import plugins as stock
        self.patch(stock, "VALID_HOOKS", stock.VALID_HOOKS - {"api_request_error"})
        self.assertEqual(self.switch.status(), {"on": False, "why": "this Hermes has no hook api_request_error"})
        self.assertFalse(set(self.switch.HOOKS) & set(self.hooks()._hooks))


@unittest.skipIf(NEW_HERMES, "this Hermes has all the feature needs")
class OlderHermesTest(Case):
    def test_the_feature_is_off_and_the_run_goes_on(self):
        self.assertFalse(self.switch.status()["on"])
        self.assertIn("this Hermes has no", self.switch.status()["why"])
        self.assertEqual(self.run_ticket(used_up()).reason.value, "rate_limit")
        self.assertNothingDone()


class TablesTest(Case):
    def test_an_older_database_gains_both_tables_without_a_version_step(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn, conn:
            conn.execute("DROP TABLE account_moves")
            conn.execute("DROP TABLE quota_seen")
        self.assertEqual((self.table("account_moves"), self.table("quota_seen")), ([], []))
        self.assertEqual(max(r["v"] for r in self.table("schema_version")), 7)

    def test_the_module_never_opens_the_account_file_for_writing(self):
        source = (ROOT / "account_switch.py").read_text()
        self.assertEqual([line.strip() for line in source.splitlines() if "open(" in line], ['with open(hermes._auth_file_path(), encoding="utf-8-sig") as handle:'])
        for name in ("_save_auth_store", "write_credential_pool", "persist_pool_entries", "atomic_json_write", "write_text"):
            self.assertNotIn(name, source)


if __name__ == "__main__":
    unittest.main()
