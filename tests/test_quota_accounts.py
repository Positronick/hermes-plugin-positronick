"""Quota 0.9.0 (A1 of the accounts spec): ``accounts[]`` on the Claude row of GET /quota: TeamClaude, the Hermes pool (inherited rows too) and an
external-process route. Read only: nothing here reaches the network or a login; every upstream is a stub.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_accounts.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import httpx

from test_quota import (BASE, BODY_MARK, TC_STATUS_URL, TC_URL, TOKEN, QuotaCase, claude_row, json_response, load_api, snapshot,  # noqa: E402
                        window)

EMAIL_A, EMAIL_B = "alice@example.test", "bob@example.test"
NOW_MS = 1_797_000_000_000


def bucket(used, reset=1_797_498_000_000):
    return {"utilization": used, "remaining": 1 - used, "resetAt": reset}


def tc_quota(*accounts):
    return {"accounts": list(accounts), "aggregate": {"weeklyShared": {"utilization": 0.3, "nextResetAt": 1797498000160}, "fiveHour": None}}


def tc_account(name, week, fable=None, tier="default_claude_max_20x", **over):
    buckets = {"fiveHour": None, "weeklyShared": bucket(week), "weeklySonnet": bucket(week)}
    if fable is not None:
        buckets["weeklyFable"] = bucket(fable)
    return {"name": name, "type": "oauth", "disabled": False, "status": "active", "tier": {"rateLimitTier": tier}, "buckets": buckets, **over}


def tc_status_account(name, **over):
    base = {"name": name, "provider": "anthropic", "status": "active", "subscriptionLost": None, "lastRefreshAt": NOW_MS, "refreshTokenExpiresAt": NOW_MS + 90 * 86_400_000,
            "disabled": False}
    base.update(over)
    return base


class TeamClaudeAccountsTest(QuotaCase):
    def tc(self, quota, status):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(quota)
        self.net.routes[TC_STATUS_URL] = json_response(status)

    def test_teamclaude_lists_each_account_with_email_and_active(self):  # R1's live shapes, two accounts
        self.tc(tc_quota(tc_account(EMAIL_A, 0.91, 0.10), tc_account(EMAIL_B, 0.06, 0.12)),
                {"accounts": [tc_status_account(EMAIL_A), tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual([a["email"] for a in row["accounts"]], [EMAIL_B, EMAIL_A], "the active account first, then the source's own order")
        self.assertEqual([a["active"] for a in row["accounts"]], [True, False])
        first = row["accounts"][0]
        self.assertEqual((first["plan"], first["state"], first["inherited"]), ("Max 20x", "ok", False))
        self.assertEqual([(w["id"], w["used_percent"], w["scope"]) for w in first["windows"]],
                         [("week", 6.0, "account"), ("sonnet_week", 6.0, "model"), ("fable_week", 12.0, "model")])
        self.assertEqual(first["windows"][0]["resets_at"], "2026-12-17T09:00:00Z")
        self.assertEqual(row["accounts"][1]["windows"][0]["used_percent"], 91.0)
        self.assertEqual(set(first), {"id", "email", "label", "active", "plan", "state", "windows", "as_of", "reason", "inherited", "login"})
        self.assertEqual(row["windows"][0]["used_percent"], 30.0, "the row keeps TeamClaude's aggregate (D2)")
        self.assertEqual(self.claude_calls(), [], "a TeamClaude route never calls Hermes's fetcher")
        self.assertEqual(len(self.net.requests), 2, "no extra request: the same two reads as 0.8.2")

    def test_account_id_never_contains_email(self):
        self.tc(tc_quota(tc_account(EMAIL_A, 0.1)), {"accounts": [tc_status_account(EMAIL_A)], "currentAccounts": {"anthropic": EMAIL_A}})
        response = self.get()
        aid = self.row(response, "anthropic")["accounts"][0]["id"]
        self.assertRegex(aid, r"^tc:[0-9a-f]{16}$")
        self.assertNotIn("alice", aid)
        self.assertNotIn("example.test", aid)
        self.assertNotIn("teamclaude@", aid)
        self.assertNotEqual(aid, self.row(response, "anthropic")["account_key"])

    def test_a_name_that_is_not_an_email_is_a_label_and_the_email_is_null(self):
        long_name = "x" * 65 + "@example.test"  # a local part over 64 characters is no email (D3)
        self.tc(tc_quota(tc_account("work account", 0.1), tc_account(long_name, 0.1)),
                {"accounts": [tc_status_account("work account"), tc_status_account(long_name)], "currentAccounts": {"anthropic": "work account"}})
        accounts = self.row(self.get(), "anthropic")["accounts"]
        self.assertEqual((accounts[0]["email"], accounts[0]["label"]), (None, "work account"))
        self.assertIsNone(accounts[1]["email"], "a local part over 64 characters is no email (D3)")
        self.assertEqual(accounts[1]["label"], "x" * 60, "a label is cut at 60 characters")

    def test_a_name_with_an_org_keeps_the_email_part(self):
        name = f"{EMAIL_A} (Acme)"
        self.tc(tc_quota(tc_account(name, 0.1)), {"accounts": [tc_status_account(name)], "currentAccounts": {"anthropic": name}})
        account = self.row(self.get(), "anthropic")["accounts"][0]
        self.assertEqual((account["email"], account["label"]), (EMAIL_A, "Acme"))
        self.assertNotIn("Acme", account["id"])

    def test_one_dead_of_two_teamclaude_accounts_is_expiring_not_relogin(self):
        dead = tc_status_account(EMAIL_A, status="error", errorReason={"code": "refresh_failed", "remedy": "teamclaude login"})
        self.tc(tc_quota(tc_account(EMAIL_A, 0.1), tc_account(EMAIL_B, 0.2)), {"accounts": [dead, tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        row = self.row(self.get(), "anthropic")
        by_email = {a["email"]: a for a in row["accounts"]}
        self.assertEqual(by_email[EMAIL_A]["login"]["state"], "relogin")
        self.assertEqual(by_email[EMAIL_B]["login"]["state"], "ok")
        self.assertEqual(by_email[EMAIL_A]["windows"], [], "a dead account has no numbers")
        self.assertEqual((row["login"]["state"], row["login"]["why"], row["login"]["command"]), ("expiring", "1 of 2 Claude accounts needs a new login", "teamclaude login"))

    def test_one_dead_of_three_teamclaude_accounts_is_expiring_1_of_3_and_two_dead_say_2_of_3(self):
        email_c = "c.person@example.com"
        quota = tc_quota(tc_account(EMAIL_A, 0.1), tc_account(EMAIL_B, 0.2), tc_account(email_c, 0.3))
        for dead_emails, why in (([EMAIL_A], "1 of 3 Claude accounts needs a new login"), ([EMAIL_A, email_c], "2 of 3 Claude accounts need a new login")):
            with self.subTest(dead=len(dead_emails)):
                self.quota.reset()
                status = [tc_status_account(e, status="error", errorReason={"code": "refresh_failed", "remedy": "teamclaude login"}) if e in dead_emails else tc_status_account(e)
                          for e in (EMAIL_A, EMAIL_B, email_c)]
                self.tc(quota, {"accounts": status, "currentAccounts": {"anthropic": EMAIL_B}})
                login = self.row(self.get(), "anthropic")["login"]
                self.assertEqual((login["state"], login["why"], login["command"]), ("expiring", why, "teamclaude login"))

    def test_a_teamclaude_account_that_the_status_lists_as_another_provider_is_not_listed(self):
        self.tc(tc_quota(tc_account(EMAIL_A, 0.1), tc_account("codex-user", 0.2)),
                {"accounts": [tc_status_account(EMAIL_A), tc_status_account("codex-user", provider="openai-codex")], "currentAccounts": {"anthropic": EMAIL_A}})
        self.assertEqual([a["email"] for a in self.row(self.get(), "anthropic")["accounts"]], [EMAIL_A])

    def test_a_teamclaude_that_is_down_lists_no_accounts_and_never_falls_back_to_stock(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = httpx.Response(503, text=BODY_MARK)
        self.net.routes[TC_STATUS_URL] = httpx.Response(503, text=BODY_MARK)
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["accounts"]), ("unknown", []))
        self.assertEqual(self.claude_calls(), [])
        self.assertNotIn(BODY_MARK, response.text)


class PoolBase(QuotaCase):
    """Two owned pool rows (tok-A 40 %, tok-B 7 %), read through a keyed fetcher stub."""

    def setUp(self):
        super().setUp()
        self.model_cfg = {}
        self.claude_rows = [claude_row("aaa111", "tok-A"), claude_row("bbb222", "tok-B")]
        self.per_key = {"tok-A": snapshot("anthropic", [window("Current week", 40.0)], plan="Max"), "tok-B": snapshot("anthropic", [window("Current week", 7.0)])}
        self.quota._usage_fetcher = self._keyed_fetch

    def _keyed_fetch(self, provider, on_error, api_key=None, **kw):
        self.usage_calls.append(provider)
        if provider != "anthropic":
            return None
        self.fetch_keys.append(api_key)
        answer = self.per_key.get(api_key)
        if isinstance(answer, Exception):
            on_error(answer)
            return None
        return answer

    def accounts(self, **params):
        return self.row(self.get(**params), "anthropic")["accounts"]


class PoolAccountsTest(PoolBase):
    def test_hermes_pool_reads_every_owned_row_explicitly(self):
        row = self.row(self.get(), "anthropic")
        self.assertEqual(self.fetch_keys, ["tok-A", "tok-B"], "two fetcher calls, each with that row's own key, in the pool's order")
        self.assertEqual([a["id"] for a in row["accounts"]], ["pool:aaa111", "pool:bbb222"])
        self.assertEqual([(a["state"], a["windows"][0]["used_percent"], a["active"]) for a in row["accounts"]], [("ok", 40.0, True), ("ok", 7.0, False)])
        self.assertEqual((row["state"], row["windows"][0]["used_percent"], row["source"]), ("ok", 40.0, "hermes"), "the row is the active account (D2)")
        self.assertNotIn("tok-A", json.dumps(row))

    def test_a_poll_never_loads_the_pool_selects_refreshes_or_saves(self):
        """The spy: stock's pool object, the resolver, every refresh and the auth-store save raise if touched."""
        import types

        def boom(*_a, **_k):
            raise AssertionError("forbidden call")
        names = ("agent.credential_pool", "agent.anthropic_credentials", "hermes_cli.auth")
        saved = {n: _sys.modules.get(n) for n in names}
        fake_pool = types.ModuleType("agent.credential_pool")
        fake_pool.load_pool = boom
        fake_pool.CredentialPool = SimpleNamespace(select=boom, _refresh_entry=boom, try_refresh_current=boom, try_refresh_matching=boom)
        fake_creds = types.ModuleType("agent.anthropic_credentials")
        for name in ("resolve_anthropic_token", "refresh_anthropic_oauth_pure", "refresh_anthropic_token_for_failed_key"):
            setattr(fake_creds, name, boom)
        fake_auth = types.ModuleType("hermes_cli.auth")
        for name in ("load_pool", "_save_auth_store", "save_auth_store", "refresh_nous_oauth_from_state", "_refresh_access_token"):
            setattr(fake_auth, name, boom)
        for mod in (fake_pool, fake_creds, fake_auth):
            _sys.modules[mod.__name__] = mod

        def restore():
            for n, m in saved.items():
                if m is None:
                    _sys.modules.pop(n, None)
                else:
                    _sys.modules[n] = m
        self.addCleanup(restore)
        self.claude_rows = [claude_row("aaa111", "tok-A"), claude_row("bbb222", "tok-B", inherited=True), claude_row("ccc333", "tok-C", dead=True, status="dead")]
        row = self.row(self.get(refresh=1), "anthropic")
        self.assertEqual(len(row["accounts"]), 3)
        self.assertEqual(self.fetch_keys, ["tok-A", "tok-B"], "the dead row is not read")

    def test_inherited_pool_row_is_listed_and_marked(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", inherited=True)]
        account = self.accounts()[0]
        self.assertEqual((account["inherited"], account["state"], self.fetch_keys), (True, "ok", ["tok-A"]))
        self.claude_rows = [claude_row("aaa111", "tok-A")]
        self.quota.reset()
        self.assertFalse(self.accounts()[0]["inherited"])

    def test_a_row_401_is_unknown_not_relogin(self):
        self.per_key["tok-A"] = httpx.HTTPStatusError("401", request=httpx.Request("GET", "https://x"), response=httpx.Response(401, text=BODY_MARK))
        row = self.row(self.get(), "anthropic")
        first = row["accounts"][0]
        self.assertEqual((first["state"], first["reason"]), ("unknown", "Not read: its sign-in renews when Hermes next uses it."))
        self.assertEqual(first["login"]["state"], "unknown", "a 401 is not a dead login (D4)")
        self.assertEqual(row["login"]["state"], "ok", "the provider is not relogin: the other account answered")
        self.assertEqual(row["accounts"][1]["state"], "ok")
        self.assertNotIn(BODY_MARK, json.dumps(row))

    def test_one_dead_of_two_is_expiring_not_relogin(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", dead=True, status="dead", status_at=1_797_000_000, status_reason="refresh_failed"), claude_row("bbb222", "tok-B")]
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["login"]["state"], row["login"]["why"]), ("expiring", "1 of 2 Claude accounts needs a new login"))
        self.assertEqual(row["login"]["command"], "hermes auth add anthropic")
        dead, alive = row["accounts"][1], row["accounts"][0]  # the active account first
        self.assertEqual((alive["id"], alive["active"], alive["login"]["state"]), ("pool:bbb222", True, "ok"))
        self.assertEqual((dead["login"]["state"], dead["login"]["code"], dead["state"]), ("relogin", "refresh_failed", "unknown"))
        self.assertEqual(self.fetch_keys, ["tok-B"])
        self.assertEqual((row["state"], row["windows"][0]["used_percent"]), ("ok", 7.0))

    def test_every_account_dead_is_relogin(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", dead=True, status="dead"), claude_row("bbb222", "tok-B", dead=True, status="dead")]
        row = self.row(self.get(), "anthropic")
        self.assertEqual(row["login"]["state"], "relogin")
        self.assertEqual(self.fetch_keys, [])
        self.assertEqual([a["login"]["state"] for a in row["accounts"]], ["relogin", "relogin"])

    def test_label_not_email_gives_null_email(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", label="anthropic-oauth-1"), claude_row("bbb222", "tok-B", label=EMAIL_B)]
        first, second = self.accounts()
        self.assertEqual((first["email"], first["label"]), (None, "anthropic-oauth-1"))
        self.assertEqual((second["email"], second["label"]), (EMAIL_B, None))
        self.assertNotIn("bob", second["id"])
        self.assertNotIn("example", second["id"])

    def test_only_the_first_row_that_is_not_cooling_down_is_active_under_fill_first(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", status="exhausted", status_at=self.clock.now - 60), claude_row("bbb222", "tok-B")]
        self.assertEqual([a["active"] for a in self.accounts()], [True, False])
        self.assertEqual(self.accounts()[0]["id"], "pool:bbb222")

    def test_under_another_strategy_no_account_is_active(self):
        self.model_cfg = {"credential_pool_strategies": {"anthropic": "round_robin"}}
        accounts = self.accounts()
        self.assertEqual([a["active"] for a in accounts], [False, False])
        self.assertEqual(self.row(self.get(), "anthropic")["windows"][0]["used_percent"], 40.0, "the first readable account, as in 0.8.2")

    def test_a_row_that_fails_after_a_good_read_is_stale_with_its_own_numbers_and_the_other_row_is_unaffected(self):
        self.accounts()
        self.clock.advance(301)
        self.per_key["tok-A"] = httpx.ConnectError("refused " + TOKEN)
        response = self.get()
        first, second = self.row(response, "anthropic")["accounts"]
        self.assertEqual((first["state"], first["windows"][0]["used_percent"], first["reason"]), ("stale", 40.0, "Claude usage not readable: ConnectError."))
        self.assertEqual((second["state"], second["windows"][0]["used_percent"]), ("ok", 7.0))
        self.assertNotIn(TOKEN, response.text)

    def test_the_300_second_floor_is_one_read_per_row(self):
        self.get()
        for step in (61, 100, 138):
            self.clock.advance(step)
            self.get(refresh=1)
        self.assertEqual(self.fetch_keys, ["tok-A", "tok-B"])

    def test_more_than_16_rows_are_cut_at_16(self):
        self.claude_rows = [claude_row(f"r{i:02d}", f"tok-{i}") for i in range(20)]
        self.per_key = {f"tok-{i}": snapshot("anthropic", [window("Current week", float(i))]) for i in range(20)}
        self.assertEqual(len(self.accounts()), 16)
        self.assertEqual(len(self.fetch_keys), 16)

    def test_a_list_that_cannot_be_read_is_not_connected_and_calls_nothing(self):
        def boom():
            raise RuntimeError("auth broke " + TOKEN)
        self.quota._claude_accounts = boom
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["accounts"], self.fetch_keys), ("not_connected", [], []))
        self.assertNotIn(TOKEN, response.text)

    def test_the_token_is_in_no_answer_cache_entry_or_account(self):
        response = self.get()
        self.assertNotIn("tok-A", response.text)
        for entry in self.quota._entries.values():
            self.assertNotIn("tok-A", repr([getattr(entry, name, None) for name in type(entry).__slots__]))
        self.assertNotIn("tok-A", repr(self.quota._row_cache))


class StaleRowAndEnvKeyTest(PoolBase):
    """Round 2 (QA's NO-GO on e671048): a stale row keeps its old numbers and never its old login verdict; an env key that answers 401 is relogin."""

    def _status_401(self):
        return httpx.HTTPStatusError("401", request=httpx.Request("GET", "https://x"), response=httpx.Response(401, text=BODY_MARK))

    def _both_ok_then(self, dead_a=True, fail_b=None):
        self.assertEqual([a["state"] for a in self.accounts()], ["ok", "ok"])
        self.clock.advance(301)
        if dead_a:
            self.claude_rows = [claude_row("aaa111", "tok-A", dead=True, status="dead", status_at=1_797_000_000, status_reason="refresh_failed"), self.claude_rows[1]]
        if fail_b is not None:
            self.per_key["tok-B"] = fail_b
        return self.row(self.get(), "anthropic")

    def _check_a_dead_b_stale(self, row):
        by = {a["id"]: a for a in row["accounts"]}
        self.assertEqual((by["pool:aaa111"]["login"]["state"], by["pool:aaa111"]["state"]), ("relogin", "unknown"))
        self.assertEqual((by["pool:bbb222"]["state"], by["pool:bbb222"]["windows"][0]["used_percent"]), ("stale", 7.0))
        self.assertEqual(by["pool:bbb222"]["login"]["state"], "ok", "b's login verdict is that of its last read that answered")
        self.assertEqual((row["login"]["state"], row["login"]["why"]), ("expiring", "1 of 2 Claude accounts needs a new login"))

    def test_a_dead_and_b_connect_error_is_expiring_with_b_stale(self):  # QA's d2-stale-edge
        self._check_a_dead_b_stale(self._both_ok_then(fail_b=httpx.ConnectError("refused " + TOKEN)))

    def test_a_dead_and_b_answering_401_is_expiring_with_b_stale(self):  # QA's d2-401-edge
        row = self._both_ok_then(fail_b=self._status_401())
        by = {a["id"]: a for a in row["accounts"]}
        self.assertEqual((by["pool:bbb222"]["state"], by["pool:bbb222"]["reason"]), ("stale", "Not read: its sign-in renews when Hermes next uses it."))
        self._check_a_dead_b_stale(row)

    def test_every_row_failing_shows_every_account_stale_and_none_as_ok(self):  # QA's all-fail-stale
        self.assertEqual([a["state"] for a in self.accounts()], ["ok", "ok"])
        self.clock.advance(301)
        self.per_key["tok-A"] = self.per_key["tok-B"] = httpx.ConnectError("refused")
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(a["state"], a["windows"][0]["used_percent"]) for a in row["accounts"]], [("stale", 40.0), ("stale", 7.0)])
        self.assertEqual(row["state"], "stale")
        self.assertEqual(row["source"], "hermes", "a stale row shows the last good read's source, as in 0.8.2")

    def test_every_row_failing_with_a_dead_one_before_keeps_the_last_fresh_verdicts(self):
        self.assertEqual([a["state"] for a in self.accounts()], ["ok", "ok"])
        self.clock.advance(301)
        self.claude_rows = [claude_row("aaa111", "tok-A", dead=True, status="dead"), self.claude_rows[1]]
        self.per_key["tok-B"] = httpx.ConnectError("refused")
        row = self.row(self.get(), "anthropic")
        self.assertEqual(row["login"]["state"], "expiring")

    def test_one_dead_and_one_never_read_is_not_relogin(self):
        self.claude_rows = [claude_row("aaa111", "tok-A", dead=True, status="dead"), claude_row("bbb222", "tok-B")]
        self.per_key["tok-B"] = httpx.ConnectError("refused")  # b has never answered
        row = self.row(self.get(), "anthropic")
        by = {a["id"]: a for a in row["accounts"]}
        self.assertEqual((by["pool:bbb222"]["state"], by["pool:bbb222"]["login"]["state"]), ("unknown", "unknown"), "never read: neither dead nor alive")
        self.assertEqual((by["pool:aaa111"]["login"]["state"], row["login"]["state"]), ("relogin", "expiring"))

    def test_every_row_failing_and_never_read_has_an_unknown_login(self):
        self.per_key["tok-A"] = self.per_key["tok-B"] = httpx.ConnectError("refused")
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(a["state"], a["login"]["state"]) for a in row["accounts"]], [("unknown", "unknown")] * 2)
        self.assertEqual(row["login"]["state"], "unknown", "never ok, never relogin")
        self.assertIsNone(row["source"])

    def test_an_env_oauth_key_answering_401_is_relogin_http_401(self):
        self.claude_rows = [claude_row("@env", "sk-ant-oat-X", env=True, label="Environment key")]
        self.per_key = {"sk-ant-oat-X": self._status_401()}
        response = self.get()
        row = self.row(response, "anthropic")
        account = row["accounts"][0]
        self.assertTrue(account["id"].startswith("env:") and not account["id"].startswith("pool:"), account["id"])
        self.assertNotIn("renews", json.dumps(row))
        self.assertEqual((account["state"], account["login"]["state"], account["login"]["code"]), ("unknown", "relogin", "http_401"))
        self.assertEqual((row["login"]["state"], row["login"]["code"], row["login"]["why"]), ("relogin", "http_401", "Usage check answered 401"))
        self.assertNotIn(BODY_MARK, response.text)

    def test_a_pool_row_401_still_gets_the_renews_text_and_no_relogin(self):
        self.claude_rows = [claude_row("aaa111", "tok-A")]
        self.per_key = {"tok-A": self._status_401()}
        row = self.row(self.get(), "anthropic")
        self.assertEqual(row["accounts"][0]["reason"], "Not read: its sign-in renews when Hermes next uses it.")
        self.assertEqual(row["login"]["state"], "unknown", "no fresh verdict either way: never relogin (D4), never ok")

    def test_an_account_id_is_the_same_on_three_polls(self):
        self.claude_rows = [claude_row("aaa111", "tok-A"), claude_row("@env", "tok-E", env=True)]
        self.per_key["tok-E"] = snapshot("anthropic", [window("Current week", 3.0)])
        seen = []
        for _ in range(3):
            seen.append([a["id"] for a in self.accounts()])
            self.clock.advance(301)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[1], seen[2])
        self.assertEqual(seen[0][0], "pool:aaa111")
        self.assertRegex(seen[0][1], r"^env:[0-9a-f]{16}$")

    def test_a_stale_pool_row_that_answers_403_is_not_shown_with_an_ok_login(self):  # QA's login_ok-always mutant
        self.assertEqual([a["state"] for a in self.accounts()], ["ok", "ok"])
        self.clock.advance(301)
        self.per_key["tok-B"] = httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403, text=BODY_MARK))
        row = self.row(self.get(), "anthropic")
        b = {a["id"]: a for a in row["accounts"]}["pool:bbb222"]
        self.assertEqual((b["state"], b["windows"][0]["used_percent"]), ("stale", 7.0))
        self.assertNotEqual(b["login"]["state"], "ok", "this very read was refused: the old good read does not make its login ok")

    def test_a_teamclaude_account_id_is_the_same_on_three_polls(self):
        quota = tc_quota(tc_account(EMAIL_A, 10))
        status = {"accounts": [tc_status_account(EMAIL_A)], "currentAccounts": {"anthropic": EMAIL_A}}
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(quota)
        self.net.routes[TC_STATUS_URL] = json_response(status)
        seen = []
        for _ in range(3):
            seen.append([a["id"] for a in self.accounts()])
            self.clock.advance(301)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[1], seen[2])
        self.assertRegex(seen[0][0], r"^tc:[0-9a-f]{16}$")


class StaleTeamClaudeAccountsTest(QuotaCase):
    """Round 3 (QA's NO-GO on ef1433d): on the TeamClaude route this poll's /status verdict wins over a stale account's old one."""

    def _two_ok_then(self, status_a, quota_answer, status_b=None):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(tc_quota(tc_account(EMAIL_A, 0.5), tc_account(EMAIL_B, 0.2)))
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_A), tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        self.assertEqual([a["state"] for a in self.get_accounts()], ["ok", "ok"])
        self.clock.advance(301)
        self.net.routes[TC_URL] = quota_answer
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [status_a, status_b or tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        return self.row(self.get(), "anthropic")

    def get_accounts(self):
        return self.row(self.get(), "anthropic")["accounts"]

    @staticmethod
    def _dead(name):
        return tc_status_account(name, status="error", errorReason={"code": "refresh_failed", "remedy": "teamclaude login"})

    def _check_a_dead_b_stale(self, row):
        by = {a["email"]: a for a in row["accounts"]}
        self.assertEqual((by[EMAIL_A]["login"]["state"], by[EMAIL_A]["login"]["command"], by[EMAIL_A]["windows"]), ("relogin", "teamclaude login", []))
        self.assertEqual(by[EMAIL_A]["state"], "unknown")
        self.assertEqual((by[EMAIL_B]["state"], by[EMAIL_B]["windows"][0]["used_percent"], by[EMAIL_B]["login"]["state"]), ("stale", 20.0, "ok"))
        self.assertEqual(row["state"], "stale")

    def test_an_account_dead_per_status_while_quota_answers_503_is_relogin_with_no_numbers(self):
        row = self._two_ok_then(self._dead(EMAIL_A), httpx.Response(503, text=BODY_MARK))
        self._check_a_dead_b_stale(row)
        self.assertEqual((row["login"]["state"], row["login"]["why"], row["login"]["command"]), ("expiring", "1 of 2 Claude accounts needs a new login", "teamclaude login"))

    def test_an_account_dead_per_status_while_quota_has_an_empty_aggregate_is_relogin_with_no_numbers(self):
        row = self._two_ok_then(self._dead(EMAIL_A), json_response({"accounts": [], "aggregate": {"weeklyShared": None, "fiveHour": None}}))
        self._check_a_dead_b_stale(row)

    def test_both_accounts_dead_per_status_is_relogin_on_the_provider_and_on_both_accounts(self):
        row = self._two_ok_then(self._dead(EMAIL_A), httpx.Response(503, text=BODY_MARK), self._dead(EMAIL_B))
        self.assertEqual([(a["login"]["state"], a["windows"]) for a in row["accounts"]], [("relogin", [])] * 2)
        self.assertEqual(row["login"]["state"], "relogin")

    def test_a_stale_account_that_status_says_is_alive_keeps_its_numbers_and_an_ok_login(self):
        row = self._two_ok_then(tc_status_account(EMAIL_A), httpx.Response(503, text=BODY_MARK))
        by = {a["email"]: a for a in row["accounts"]}
        self.assertEqual([(by[e]["state"], by[e]["login"]["state"]) for e in (EMAIL_A, EMAIL_B)], [("stale", "ok"), ("stale", "ok")])
        self.assertEqual(by[EMAIL_A]["windows"][0]["used_percent"], 50.0)

    def test_a_stale_account_keeps_its_old_verdict_when_status_did_not_answer_either(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(tc_quota(tc_account(EMAIL_A, 0.5)))
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_A)], "currentAccounts": {"anthropic": EMAIL_A}})
        self.get_accounts()
        self.clock.advance(301)
        self.net.routes[TC_URL] = httpx.Response(503, text=BODY_MARK)
        self.net.routes[TC_STATUS_URL] = httpx.Response(503, text=BODY_MARK)
        account = self.row(self.get(), "anthropic")["accounts"][0]
        self.assertEqual((account["state"], account["login"]["state"], account["windows"][0]["used_percent"]), ("stale", "ok", 50.0))


    def test_a_stale_account_that_status_says_is_alive_takes_this_polls_login_source(self):
        """r3-alive-old-src: the old _src is replaced by this poll's /status, so a refresh-token expiry that came in since shows as `expiring`."""
        soon = {"refreshTokenExpiresAt": 1_797_000_000_000 + 2 * 3_600_000 + 301_000}
        row = self._two_ok_then(tc_status_account(EMAIL_A, **soon), httpx.Response(503, text=BODY_MARK))
        by = {a["email"]: a for a in row["accounts"]}
        self.assertEqual((by[EMAIL_A]["state"], by[EMAIL_A]["login"]["state"]), ("stale", "expiring"))
        self.assertEqual(by[EMAIL_B]["login"]["state"], "ok")

    def test_a_stale_account_that_status_no_longer_lists_is_dropped(self):
        """r3-unlisted-kept: /status answered and does not list A any more: A is not Claude's, so it is not shown."""
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(tc_quota(tc_account(EMAIL_A, 0.5), tc_account(EMAIL_B, 0.2)))
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_A), tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        self.get_accounts()
        self.clock.advance(301)
        self.net.routes[TC_URL] = httpx.Response(503, text=BODY_MARK)
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        self.assertEqual([a["email"] for a in self.get_accounts()], [EMAIL_B])


class ProcessRouteTest(QuotaCase):
    SLUG = "claude-subscription-directsdk-experimental"

    def setUp(self):
        super().setUp()
        self.model_cfg = {"model": {"provider": self.SLUG, "base_url": "process://claude"}}
        self.route_on = True
        self.quota._process_route = lambda cfg: (self.SLUG, "Claude Code (subscription)", True) if self.route_on else None  # restored by QuotaCase's own cleanup
        self.slug_asked = []

        def fetch(provider, on_error, api_key=None, **kw):
            if provider == "openai-codex":  # the other provider's read, not this test's subject
                return None
            self.slug_asked.append((provider, api_key))
            answer = self.usage.get(provider)
            if isinstance(answer, Exception):
                on_error(answer)
                return None
            return answer
        self.quota._usage_fetcher = fetch

    def test_process_route_reads_its_hook_windows(self):  # a 3 % / 5 % shape
        self.usage[self.SLUG] = snapshot(self.SLUG, [window("Current week", 3.0), window("Fable week", 5.0, scope="model")], plan="Max")
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["connected"], row["source"]), ("ok", True, "process"))
        self.assertEqual([(w["id"], w["used_percent"]) for w in row["windows"]], [("week", 3.0), ("fable_week", 5.0)])
        self.assertEqual(self.slug_asked, [(self.SLUG, None)], "asked by its own slug with no key: the plugin's own hook, never stock's resolver")
        account = row["accounts"][0]
        self.assertRegex(account["id"], r"^proc:[0-9a-f]{16}$")
        self.assertEqual((account["email"], account["label"], account["active"], account["state"]), (None, "Claude Code (subscription)", True, "ok"))
        self.assertNotIn(self.SLUG, account["id"])
        self.assertEqual(len(row["accounts"]), 1)

    def test_process_route_without_reader_is_cant_read_not_not_connected(self):
        for answer in (None, snapshot(self.SLUG, [])):
            with self.subTest(answer=answer):
                self.quota.reset()
                self.usage[self.SLUG] = answer
                row = self.row(self.get(), "anthropic")
                self.assertEqual((row["state"], row["connected"]), ("unknown", True))
                self.assertEqual(row["reason"], "Claude via Claude Code (subscription): Hermes can't read its limits.")
                self.assertEqual(row["accounts"][0]["reason"], "Claude via Claude Code (subscription): Hermes can't read its limits.")
                self.assertEqual(row["accounts"][0]["state"], "unknown")
                self.assertEqual(row["login"]["state"], "unknown")

    def test_a_hook_that_raises_is_cant_read_with_fixed_text(self):
        self.usage[self.SLUG] = RuntimeError("hook broke " + TOKEN)
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["connected"]), ("unknown", True))
        self.assertNotIn(TOKEN, response.text)

    def test_a_route_that_is_not_a_process_route_never_asks_a_slug(self):
        self.route_on = False
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.claude_rows = [claude_row("r1", "tok")]
        self.get()
        self.assertEqual([p for p, _k in self.slug_asked], ["anthropic"])

    def test_a_teamclaude_route_never_asks_a_process_route(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(tc_quota(tc_account(EMAIL_A, 0.1)))
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_A)], "currentAccounts": {"anthropic": EMAIL_A}})
        self.get()
        self.assertEqual(self.slug_asked, [])

    def test_the_default_route_lookup_is_by_auth_type_and_slug_never_the_url(self):
        import types
        registry = {"claude-x": SimpleNamespace(auth_type="external_process"), "claude-api": SimpleNamespace(auth_type="api_key"),
                    "other-proc": SimpleNamespace(auth_type="external_process")}
        pkg, mod = types.ModuleType("hermes_cli"), types.ModuleType("hermes_cli.auth_plugin_providers")
        pkg.__path__ = []
        mod.registry_lookup = lambda slug: registry.get(slug)
        saved = {n: _sys.modules.get(n) for n in ("hermes_cli", "hermes_cli.auth_plugin_providers", "providers")}

        def restore():
            for n, m in saved.items():
                if m is None:
                    _sys.modules.pop(n, None)
                else:
                    _sys.modules[n] = m
        self.addCleanup(restore)
        _sys.modules["hermes_cli"], _sys.modules["hermes_cli.auth_plugin_providers"] = pkg, mod
        _sys.modules["providers"] = types.ModuleType("providers")  # no get_provider_profile: the slug is the display name
        look = load_api().quota._default_process_route
        self.assertEqual(look({"model": {"provider": "claude-x", "base_url": "https://api.anthropic.com"}}), ("claude-x", "claude-x", True))
        self.assertIsNone(look({"model": {"provider": "claude-api", "base_url": "process://x"}}), "an api_key route is no process route whatever its URL says")
        self.assertIsNone(look({"model": {"provider": "other-proc"}}), "a process route whose slug is not claude- is not Claude")
        self.assertEqual(look({"model": {"provider": "openrouter"}, "fallback_model": [{"provider": "x"}, {"provider": "claude-x"}]}), ("claude-x", "claude-x", False))
        self.assertIsNone(look({}))


class ReasonSentenceTest(QuotaCase):
    """Every account `reason` is one sentence that ends with a full stop (an app shows another sentence after it); None stays None."""

    def test_the_sentence_helper(self):
        for text, want in (("a b", "a b."), ("a b.", "a b."), ("a b ", "a b."), ("", ""), (None, None), ("What?", "What?")):
            self.assertEqual(self.quota._sentence(text), want)

    def test_every_account_reason_ends_with_a_full_stop(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        dead = tc_status_account(EMAIL_A, status="error", errorReason={"code": "refresh_failed", "remedy": "teamclaude login"})
        self.net.routes[TC_URL] = json_response(tc_quota(tc_account(EMAIL_A, 0.5), tc_account(EMAIL_B, 0.2)))
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [dead, tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        accounts = self.row(self.get(), "anthropic")["accounts"]
        reasons = {a["email"]: a["reason"] for a in accounts}
        self.assertEqual(reasons[EMAIL_B], None)
        self.assertEqual(reasons[EMAIL_A], "TeamClaude: account needs a new login.")
        self.clock.advance(301)
        self.net.routes[TC_URL] = httpx.Response(503, text=BODY_MARK)
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [tc_status_account(EMAIL_A), tc_status_account(EMAIL_B)], "currentAccounts": {"anthropic": EMAIL_B}})
        stale = [a["reason"] for a in self.row(self.get(), "anthropic")["accounts"]]
        self.assertEqual(len(stale), 2)
        self.assertTrue(all(r.endswith(".") for r in stale), stale)


class PrivacyAndShapeTest(QuotaCase):
    def test_every_provider_row_has_accounts_and_not_connected_has_none(self):
        for p in self.get().json()["providers"]:
            self.assertEqual(p["accounts"], [])

    def test_the_answer_for_a_pool_has_no_email_in_any_id(self):
        self.model_cfg = {}
        self.claude_rows = [claude_row("aaa111", "tok", label=EMAIL_A)]
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 1.0)])
        text = json.dumps(self.get().json())
        accounts = json.loads(text)["providers"][0]["accounts"]
        self.assertEqual(accounts[0]["email"], EMAIL_A, "the email travels in the authenticated answer only")
        self.assertNotIn(EMAIL_A, accounts[0]["id"])


class DefaultAccountListTest(unittest.TestCase):
    """The real ``_default_claude_accounts`` against a temp root + profile home: the real ``read_credential_pool`` (read-only) and no stub."""

    def setUp(self):
        self.quota = load_api().quota
        self.root = tempfile.mkdtemp(prefix="hb-accts-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.profile = os.path.join(self.root, "profiles", "bot")
        os.makedirs(self.profile)
        keys = ("HERMES_HOME", "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
        saved = {k: os.environ.get(k) for k in keys}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        for k in keys[1:]:
            os.environ.pop(k, None)

    def write(self, home, rows):
        with open(os.path.join(home, "auth.json"), "w") as handle:
            json.dump({"version": 1, "credential_pool": {"anthropic": rows}}, handle)

    def row(self, rid, token, **over):
        return {"id": rid, "label": "x", "auth_type": "oauth", "priority": 0, "source": "manual:hermes_pkce", "access_token": token, **over}

    def test_a_profile_with_no_rows_of_its_own_lists_the_roots_marked_inherited_and_the_file_is_not_written(self):
        self.write(self.root, [self.row("a", "tok-R")])
        os.environ["HERMES_HOME"] = self.profile
        before = open(os.path.join(self.root, "auth.json"), "rb").read()
        found = self.quota._default_claude_accounts()
        self.assertEqual([(r["key"], r["inherited"], r["token"]) for r in found], [("a", True, "tok-R")])
        self.assertEqual(open(os.path.join(self.root, "auth.json"), "rb").read(), before, "read only")
        self.assertFalse(os.path.exists(os.path.join(self.profile, "auth.json")), "no copy of the root's grant is made in the profile")

    def test_a_profile_with_its_own_rows_lists_only_those_not_inherited(self):
        self.write(self.root, [self.row("a", "tok-R")])
        self.write(self.profile, [self.row("b", "tok-P")])
        os.environ["HERMES_HOME"] = self.profile
        self.assertEqual([(r["key"], r["inherited"]) for r in self.quota._default_claude_accounts()], [("b", False)])

    def test_rows_are_in_priority_order_and_claude_code_and_env_rows_and_api_key_rows_are_skipped(self):
        self.write(self.root, [self.row("late", "t1", priority=5), self.row("early", "t2", priority=1), self.row("cc", "t3", source="claude_code"),
                               self.row("env", "t4", source="env:ANTHROPIC_API_KEY"), self.row("key", "t5", auth_type="api_key"),
                               self.row("dead", "t6", priority=9, last_status="dead")])
        os.environ["HERMES_HOME"] = self.root
        found = self.quota._default_claude_accounts()
        self.assertEqual([(r["key"], r["dead"]) for r in found], [("early", False), ("late", False), ("dead", True)])


if __name__ == "__main__":
    unittest.main()
