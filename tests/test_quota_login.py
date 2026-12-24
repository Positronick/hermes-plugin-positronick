"""Quota Q2 (spec D8): the ``login`` object of every row of GET /quota. Read only: no ``select()``, no refresh, no auth-store save.

Nothing here reaches the network or a login: every upstream is a stub (the httpx mock transport of test_quota, the stubs of the pool rows and
the auth state). The clock is a fake one.

Run: HERMES_HOME=<temp> PYTHONPATH=~/.hermes/hermes-agent <hermes python> -m unittest discover -s tests -p 'test_quota*.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import unittest
from datetime import datetime, timezone

import httpx

from test_quota import (BASE, BODY_MARK, CODEX_TOKEN, GROK_URL, GROK_BILLING, TC_GOOD, TC_STATUS_URL, TC_URL, TOKEN, QuotaCase,  # noqa: E402
                        json_response, snapshot, window)

LOGIN_KEYS = {"state", "since", "code", "why", "expires_at", "command"}
NOW = 1_797_000_000.0  # FakeClock's start
HOUR_MS = 3_600_000
NOW_MS = int(NOW * 1000)


def account(**over):
    base = {"provider": "anthropic", "status": "active", "subscriptionLost": False, "lastRefreshAt": NOW_MS - 5 * HOUR_MS,
            "refreshTokenExpiresAt": NOW_MS + 30 * 24 * HOUR_MS}
    base.update(over)
    return base


def dead(**over):
    over.setdefault("errorReason", {"code": "refresh_failed", "remedy": "teamclaude login"})
    return account(status="error", **over)


class LoginCase(QuotaCase):
    def setUp(self):
        super().setUp()
        self.pool = {}        # provider -> list of rows | Exception
        self.state = {}       # provider -> dict | Exception | None
        self.pool_calls, self.state_calls = [], []
        for name, value in (("_pool_entries", self._pool_entries), ("_auth_state", self._auth_state)):
            old = getattr(self.quota, name)
            setattr(self.quota, name, value)
            self.addCleanup(setattr, self.quota, name, old)

    def _pool_entries(self, pid):
        self.pool_calls.append(pid)
        answer = self.pool.get(pid, [])
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _auth_state(self, pid):
        self.state_calls.append(pid)
        answer = self.state.get(pid)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def tc(self, status_payload, quota_payload=TC_GOOD):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(quota_payload)
        self.net.routes[TC_STATUS_URL] = status_payload if isinstance(status_payload, httpx.Response) or callable(status_payload) \
            else json_response(status_payload)

    def login(self, response, provider="anthropic"):
        row = self.row(response, provider)
        self.assertEqual(set(row["login"]), LOGIN_KEYS)
        return row["login"]


class TeamClaudeLoginTest(LoginCase):
    def test_loopback_route_with_a_dead_stock_pool_reads_teamclaude_only_and_the_pool_is_read_0_times(self):
        self.pool["anthropic"] = [{"last_status": "dead", "last_status_at": NOW - 10, "last_error_reason": "refresh_failed"}]
        self.state["anthropic"] = {"last_auth_error": {"relogin_required": True, "code": "refresh_failed", "at": "2026-12-14T10:00:00+00:00"}}
        self.tc({"accounts": [account(), account()]})
        login = self.login(self.get())
        self.assertEqual(login["state"], "ok")
        self.assertEqual(("anthropic" in self.pool_calls, "anthropic" in self.state_calls, self.claude_calls()), (False, False, []))

    def test_both_teamclaude_accounts_in_error_is_relogin_with_the_vetted_remedy(self):
        self.tc({"accounts": [dead(), dead()]})
        login = self.login(self.get())
        self.assertEqual(login, {"state": "relogin", "since": "2026-12-11T09:40:00Z", "code": "refresh_failed", "why": "TeamClaude: account needs a new login",
                                 "expires_at": None, "command": "teamclaude login"})
        self.assertEqual(("anthropic" in self.pool_calls, "anthropic" in self.state_calls), (False, False))

    def test_a_vetted_remedy_is_used(self):
        self.tc({"accounts": [dead(errorReason={"code": "token_revoked", "remedy": "teamclaude re-login"}), dead()]})
        self.assertEqual(self.login(self.get())["command"], "teamclaude re-login")

    def test_an_unvetted_remedy_is_replaced_by_teamclaude_login(self):
        for remedy in ("teamclaude login; rm x", "teamclaude /bin/sh", "rm -rf teamclaude login", "teamclaude login\n", "teamclaude  Login", "", None, 7,
                       "teamclaude " + "a" * 200):
            with self.subTest(remedy=remedy):
                self.quota.reset()
                self.tc({"accounts": [dead(errorReason={"code": "refresh_failed", "remedy": remedy})]})
                self.assertEqual(self.login(self.get())["command"], "teamclaude login")

    def test_one_dead_account_among_live_ones_is_expiring_not_relogin(self):
        self.tc({"accounts": [dead(), account()]})
        login = self.login(self.get())
        self.assertEqual((login["state"], login["why"], login["command"]), ("expiring", "1 of 2 Claude accounts needs a new login", "teamclaude login"))

    def test_every_account_subscription_lost_is_relogin(self):
        self.tc({"accounts": [account(subscriptionLost=True), account(subscriptionLost=True)]})
        login = self.login(self.get())
        self.assertEqual((login["state"], login["code"], login["command"]), ("relogin", "subscription_lost", "teamclaude login"))

    def test_a_disabled_or_codex_account_is_not_part_of_claudes_login(self):
        self.tc({"accounts": [dead(disabled=True), dead(provider="openai-codex"), account()]})
        self.assertEqual(self.login(self.get())["state"], "ok")

    def test_refresh_token_48_hours_out_is_expiring(self):
        self.tc({"accounts": [account(refreshTokenExpiresAt=NOW_MS + 48 * HOUR_MS), account()]})
        login = self.login(self.get())
        self.assertEqual((login["state"], login["expires_at"], login["command"]), ("expiring", "2026-12-13T14:40:00Z", "teamclaude login"))
        self.assertEqual(login["why"], "Login expires 2026-12-13 14:40 UTC")

    def test_refresh_token_80_hours_out_is_ok(self):
        self.tc({"accounts": [account(refreshTokenExpiresAt=NOW_MS + 80 * HOUR_MS)]})
        self.assertEqual(self.login(self.get())["state"], "ok")

    def test_an_expiry_of_a_dead_account_does_not_count(self):
        self.tc({"accounts": [dead(refreshTokenExpiresAt=NOW_MS + HOUR_MS), account()]})
        login = self.login(self.get())  # the provider is expiring because one account is dead (D2), not because of the dead one's expiry date
        self.assertEqual((login["state"], login["why"], login["expires_at"]), ("expiring", "1 of 2 Claude accounts needs a new login", None))

    def test_an_unreadable_status_is_unknown_and_the_numbers_still_come(self):
        for answer in (httpx.Response(500, text=BODY_MARK), httpx.Response(200, text="not json"), json_response({"nothing": 1}), json_response({"accounts": []})):
            with self.subTest(answer=answer.status_code):
                self.quota.reset()
                self.tc(answer)
                row = self.row(self.get(), "anthropic")
                self.assertEqual(row["login"], {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None})
                self.assertEqual((row["state"], row["source"]), ("ok", "teamclaude"))
                self.assertNotIn(BODY_MARK, json.dumps(row))
        self.assertEqual(("anthropic" in self.pool_calls, "anthropic" in self.state_calls), (False, False))

    def test_a_dead_login_is_read_even_when_the_numbers_fail(self):
        self.tc({"accounts": [dead()]})
        self.net.routes[TC_URL] = httpx.Response(503, text=BODY_MARK)
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["login"]["state"]), ("unknown", "relogin"))

    def test_an_unreadable_config_is_unknown_and_no_source_is_called(self):
        self.pool["anthropic"] = [{"last_status": "dead"}]
        self.state["anthropic"] = {"last_auth_error": {"relogin_required": True}}

        def boom():
            raise RuntimeError("config broke " + TOKEN)
        self.quota._read_config = boom
        row = self.row(self.get(), "anthropic")
        self.assertEqual(row["login"]["state"], "unknown")
        self.assertEqual(("anthropic" in self.pool_calls, "anthropic" in self.state_calls, self.claude_calls(), self.net.requests), (False, False, [], []))
        self.assertNotIn(TOKEN, json.dumps(row))

    def test_status_is_one_read_with_the_numbers_for_the_300_second_floor(self):
        self.tc({"accounts": [account()]})
        self.get()
        self.assertEqual((len(self.net.calls(TC_STATUS_URL)), len(self.net.calls(TC_URL))), (1, 1))
        for step in (61, 100, 138):
            self.clock.advance(step)
            self.get(refresh=1)
        self.assertEqual((len(self.net.calls(TC_STATUS_URL)), len(self.net.calls(TC_URL))), (1, 1), "Refresh inside the floor reads nothing")
        self.clock.advance(2)
        self.get(refresh=1)
        self.assertEqual((len(self.net.calls(TC_STATUS_URL)), len(self.net.calls(TC_URL))), (2, 2))

    def test_the_status_read_is_the_same_origin_get_without_a_key(self):
        self.tc({"accounts": [account()]})
        self.get()
        request = self.net.calls(TC_STATUS_URL)[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(set(request.headers) - {"host", "accept", "accept-encoding", "connection", "user-agent"}, set(), "no key, no cookie")

    def test_a_status_redirect_is_not_followed(self):
        self.tc(httpx.Response(302, headers={"location": "http://169.254.169.254/x"}))
        self.assertEqual(self.login(self.get())["state"], "unknown")
        self.assertEqual([str(r.url) for r in self.net.requests], [TC_STATUS_URL, TC_URL])

    def test_the_login_stays_from_the_last_poll_inside_the_floor(self):
        self.tc({"accounts": [dead()]})
        self.assertEqual(self.login(self.get())["state"], "relogin")
        self.clock.advance(100)
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": [account()]})
        self.assertEqual(self.login(self.get(refresh=1))["state"], "relogin", "no new read inside 300 s")
        self.clock.advance(250)
        self.assertEqual(self.login(self.get(refresh=1))["state"], "ok")


class HermesLoginTest(LoginCase):
    MARKER = {"relogin_required": True, "code": "xai_refresh_failed", "at": "2026-12-14T10:00:00+00:00", "message": "refresh said " + TOKEN, "reason": "x"}

    def test_xai_last_auth_error_is_relogin_with_since_code_and_command(self):
        self.state["xai-oauth"] = {"last_auth_error": dict(self.MARKER)}
        login = self.login(self.get(), "xai-oauth")
        self.assertEqual(login, {"state": "relogin", "since": "2026-12-14T10:00:00Z", "code": "xai_refresh_failed",
                                 "why": "Refresh was refused (xai_refresh_failed)", "expires_at": None, "command": "hermes auth add xai-oauth"})

    def test_a_marker_next_to_a_token_is_stale_and_says_nothing(self):
        for state in ({"last_auth_error": dict(self.MARKER), "tokens": {"access_token": TOKEN}}, {"last_auth_error": dict(self.MARKER), "refresh_token": TOKEN}):
            with self.subTest(state=sorted(state)):
                self.quota.reset()
                self.state["xai-oauth"] = state
                self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "unknown")

    def test_a_marker_that_does_not_require_a_relogin_says_nothing(self):
        self.state["xai-oauth"] = {"last_auth_error": dict(self.MARKER, relogin_required=False)}
        self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "unknown")
        self.state["xai-oauth"] = {"last_auth_error": dict(self.MARKER, relogin_required="yes")}
        self.quota.reset()
        self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "unknown")

    def test_a_marker_code_that_is_not_a_short_word_is_dropped(self):
        self.state["xai-oauth"] = {"last_auth_error": dict(self.MARKER, code="refresh said " + TOKEN)}
        login = self.login(self.get(), "xai-oauth")
        self.assertEqual((login["state"], login["code"], login["why"]), ("relogin", None, "Refresh was refused"))

    def test_a_dead_pool_row_is_relogin_and_select_is_not_needed(self):
        self.pool["openai-codex"] = [{"last_status": "ok"}, {"last_status": "dead", "last_status_at": NOW - 60, "last_error_reason": "invalid_grant"}]
        login = self.login(self.get(), "openai-codex")
        self.assertEqual(login, {"state": "relogin", "since": "2026-12-11T14:39:00Z", "code": "invalid_grant", "why": "Sign-in was revoked or expired",
                                 "expires_at": None, "command": "hermes auth add openai-codex"})

    def test_pool_rows_that_are_objects_are_read_by_attribute(self):
        from types import SimpleNamespace
        self.pool["openai-codex"] = [SimpleNamespace(last_status="dead", last_status_at=None, last_error_reason=None)]
        self.assertEqual(self.login(self.get(), "openai-codex")["state"], "relogin")

    def test_no_dead_row_and_connected_is_ok_not_connected_is_unknown(self):
        self.pool["openai-codex"] = [{"last_status": "ok"}, {"last_status": "exhausted"}]
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)])
        self.assertEqual(self.login(self.get(), "openai-codex")["state"], "ok")
        self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "unknown")

    def test_billing_401_is_an_old_token_not_a_dead_login(self):  # A2, D4: Hermes renews a pool row when it next uses it, so one row's 401 is "Not read", never LOG IN
        self.login_xai()
        self.net.routes[GROK_URL] = httpx.Response(401, text=BODY_MARK)
        response = self.get()
        row = self.row(response, "xai-oauth")
        self.assertEqual((row["login"]["state"], row["accounts"][0]["login"]["state"], row["accounts"][0]["reason"]), ("unknown", "unknown", self.quota.WHY_RENEWS + "."))
        self.assertNotIn(BODY_MARK, response.text)

    def test_403_is_relogin_with_http_403_and_since_is_the_first_poll_of_the_run(self):
        self.login_xai()
        self.net.routes[GROK_URL] = httpx.Response(403, text="")
        self.assertEqual(self.login(self.get(), "xai-oauth")["code"], "http_403")
        self.clock.advance(301)
        login = self.login(self.get(), "xai-oauth")
        self.assertEqual((login["code"], login["since"]), ("http_403", "2026-12-11T14:40:00Z"))
        self.clock.advance(301)  # the login works again
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "ok")

    def test_a_500_is_not_a_login_problem(self):
        self.login_xai()
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        self.assertEqual(self.login(self.get(), "xai-oauth")["state"], "unknown", "never relogin; and a failed read with no account that ever answered says nothing (A1's rule)")

    def test_a_codex_401_from_the_usage_fetcher_is_an_old_token_not_relogin(self):  # 0.9.0: read_only, no refresh: a 401 is the token, not the login (D4)
        self.usage["openai-codex"] = httpx.HTTPStatusError("401", request=httpx.Request("GET", "https://x"), response=httpx.Response(401))
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["login"]["state"], row["login"]["code"]), ("unknown", None))
        self.assertEqual((row["accounts"][0]["state"], row["accounts"][0]["reason"]), ("unknown", "Not read: its sign-in renews when Hermes next uses it."))

    def test_a_codex_403_from_the_usage_fetcher_is_still_relogin(self):
        self.usage["openai-codex"] = httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))
        login = self.login(self.get(), "openai-codex")
        self.assertEqual((login["state"], login["code"]), ("relogin", "http_403"))

    def test_a_non_default_profile_prefixes_the_command(self):
        os.environ["HERMES_PROFILE_NAME"] = "qa"
        self.pool["openai-codex"] = [{"last_status": "dead"}]
        login = self.login(self.get(profile="qa"), "openai-codex")
        self.assertEqual((login["state"], login["command"]), ("relogin", "hermes -p qa auth add openai-codex"))

    def test_a_profile_name_that_is_not_a_plain_word_gets_no_command(self):
        os.environ["HERMES_PROFILE_NAME"] = "qa; rm -rf x"
        self.pool["openai-codex"] = [{"last_status": "dead"}]
        self.assertIsNone(self.login(self.get(), "openai-codex")["command"])

    def test_claude_on_a_non_loopback_route_reads_the_hermes_state(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://api.anthropic.com"}}
        self.pool["anthropic"] = [{"last_status": "dead"}]
        login = self.login(self.get())
        self.assertEqual((login["state"], login["command"]), ("relogin", "hermes auth add anthropic"))
        self.assertEqual(self.net.requests, [], "TeamClaude is not asked")

    def test_a_source_that_raises_says_nothing_and_does_not_lose_the_row(self):
        self.pool["openai-codex"] = RuntimeError("boom " + TOKEN)
        self.state["openai-codex"] = RuntimeError("boom " + TOKEN)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)])
        response = self.get()
        row = self.row(response, "openai-codex")
        self.assertEqual((row["state"], row["login"]["state"]), ("ok", "ok"))
        self.assertNotIn(TOKEN, response.text)


class NotConnectedRecheckTest(LoginCase):
    def test_not_connected_then_a_login_at_10_s_then_refresh_at_11_s_is_connected_within_the_floor(self):
        self.xai_rows = []
        first = self.row(self.get(), "xai-oauth")
        self.assertEqual((first["state"], first["login"]["state"]), ("not_connected", "unknown"))
        self.assertEqual(self.net.requests, [])
        self.clock.advance(10)
        self.login_xai()
        self.present["xai-oauth"] = {"pool": True}  # the fingerprint flips from absent to present: the only way inside the floor (0.8.1, M1)
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.clock.advance(1)
        second = self.row(self.get(refresh=1), "xai-oauth")
        self.assertEqual((second["state"], second["connected"], second["login"]["state"]), ("ok", True, "ok"))
        self.assertEqual(len(self.net.calls(GROK_URL)), 1)
        self.clock.advance(60)
        self.get(refresh=1)
        self.assertEqual(len(self.net.calls(GROK_URL)), 1, "the upstream read obeys the floor once connected")

    def test_a_not_connected_row_makes_no_upstream_call_however_often_it_is_polled(self):
        self.xai_rows = []
        for _ in range(4):
            self.get(refresh=1)
            self.clock.advance(5)
        self.assertEqual(self.net.requests, [])


class NotConnectedFloorTest(LoginCase):
    """A not_connected Claude (Hermes route) or Codex row is NOT local: stock's resolvers behind a ``None`` can refresh (Claude Code's token POST,
    ``load_pool().select()``). So the fetcher runs again inside the 300 s floor only when a local presence check finds a credential that was not there."""
    def polls(self, n=10, step=6, **params):
        for _ in range(n):
            self.get(**params)
            self.clock.advance(step)

    def test_claude_not_connected_polled_10_times_in_60_s_with_refresh_calls_the_fetcher_once(self):
        self.usage["anthropic"] = None
        self.polls(refresh=1)
        self.assertEqual(len(self.claude_calls()), 1)

    def test_codex_not_connected_polled_10_times_in_60_s_with_refresh_calls_the_fetcher_once(self):
        self.usage["openai-codex"] = None
        self.polls(refresh=1)
        self.assertEqual(self.usage_calls.count("openai-codex"), 1)

    def test_claude_not_connected_then_a_pool_entry_at_10_s_then_refresh_at_11_s_is_connected_with_two_fetcher_calls(self):
        self.usage["anthropic"] = None
        self.assertEqual(self.row(self.get(), "anthropic")["state"], "not_connected")
        self.clock.advance(10)
        self.present["anthropic"] = {"pool": True}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.clock.advance(1)
        row = self.row(self.get(refresh=1), "anthropic")
        self.assertEqual((row["state"], row["connected"], row["login"]["state"]), ("ok", True, "ok"))
        self.assertEqual(len(self.claude_calls()), 2)

    def test_codex_not_connected_then_a_stored_token_appears_is_read_again_once(self):
        self.usage["openai-codex"] = None
        self.get()
        self.clock.advance(10)
        self.present["openai-codex"] = {"token": True}
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)])
        row = self.row(self.get(refresh=1), "openai-codex")
        self.assertEqual(row["state"], "ok")
        self.assertEqual(self.usage_calls.count("openai-codex"), 2)

    def test_a_credential_that_was_already_there_at_the_last_read_does_not_reopen_the_floor(self):
        self.present["anthropic"] = {"env": True}  # an env key that stock found unusable: not_connected, and present at that read
        self.usage["anthropic"] = None
        self.polls(refresh=1)
        self.assertEqual(len(self.claude_calls()), 1)

    def test_the_presence_check_never_calls_the_fetcher_or_a_resolver(self):
        self.usage["anthropic"] = None
        self.get()
        before = len(self.usage_calls)
        self.polls(5, refresh=1)
        self.assertEqual(len(self.usage_calls), before)
        self.assertIn("anthropic", self.presence_calls)

    def test_a_presence_check_that_raises_keeps_the_floor(self):
        self.usage["anthropic"] = None
        self.get()
        self.quota._presence = lambda pid: (_ for _ in ()).throw(RuntimeError("boom " + TOKEN))
        self.clock.advance(10)
        response = self.get(refresh=1)
        self.assertEqual(len(self.claude_calls()), 1)
        self.assertNotIn(TOKEN, response.text)

    def test_a_good_read_is_never_presence_checked(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.get()
        self.presence_calls.clear()
        self.get(refresh=1)
        self.assertNotIn("anthropic", self.presence_calls)

    def test_a_teamclaude_route_never_reads_the_anthropic_presence_sources(self):
        self.tc({"accounts": [account()]})
        self.get()
        self.assertNotIn("anthropic", self.pool_calls + self.state_calls + self.presence_calls)


class DefaultPresenceTest(unittest.TestCase):
    """The real presence check on a temp home: booleans only, files and environment only."""
    def setUp(self):
        import tempfile
        from test_quota import load_api
        self.quota = load_api().quota
        self.tmp = tempfile.mkdtemp(prefix="hq-presence-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        keys = ("HERMES_HOME", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
        saved = {k: os.environ.get(k) for k in keys}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        for k in keys:
            os.environ.pop(k, None)
        os.environ["HERMES_HOME"] = self.tmp
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.tmp, "claude")
        for name, stub in (("_pool_entries", lambda pid: []), ("_auth_state", lambda pid: None)):
            old = getattr(self.quota, name)
            setattr(self.quota, name, stub)
            self.addCleanup(setattr, self.quota, name, old)

    def test_nothing_present(self):
        self.assertEqual(self.quota._default_presence("anthropic"), {"pool": False, "env": False})  # 0.8.1 (M3): no Claude Code file entry
        self.assertEqual(self.quota._default_presence("openai-codex"), {"pool": False, "token": False})
        self.assertEqual(self.quota._default_presence("xai-oauth"), {"pool": False})  # A2: a pool row with a token that is not dead, the default profile's included

    def test_owned_env_and_dotenv_keys_count_by_prefix_and_claude_codes_file_changes_nothing_and_only_booleans(self):  # 0.8.1 (M3)
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-api03-" + TOKEN
        self.assertTrue(self.quota._default_presence("anthropic")["env"])
        os.environ["ANTHROPIC_API_KEY"] = TOKEN  # no known prefix: not a Hermes-owned Claude key
        self.assertFalse(self.quota._default_presence("anthropic")["env"])
        del os.environ["ANTHROPIC_API_KEY"]
        with open(os.path.join(self.tmp, ".env"), "w") as handle:
            handle.write("ANTHROPIC_TOKEN=\"\"\nOTHER=1\nexport CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-abc\n")
        self.assertTrue(self.quota._default_presence("anthropic")["env"])
        os.makedirs(os.path.join(self.tmp, "claude"))
        with open(os.path.join(self.tmp, "claude", ".credentials.json"), "w") as handle:
            handle.write("{ not json, never parsed " + TOKEN)
        found = self.quota._default_presence("anthropic")
        self.assertNotIn("claude_file", found)
        self.assertTrue(found["env"], "the file is not read and does not change the answer: the key is passed to stock explicitly (F2)")
        os.unlink(os.path.join(self.tmp, "claude", ".credentials.json"))
        found = self.quota._default_presence("anthropic")
        self.assertTrue(found["env"])
        self.assertTrue(all(isinstance(v, bool) for v in found.values()))

    def test_an_empty_dotenv_value_is_not_a_credential(self):
        with open(os.path.join(self.tmp, ".env"), "w") as handle:
            handle.write("ANTHROPIC_API_KEY=\nANTHROPIC_TOKEN=''\n")
        self.assertFalse(self.quota._default_presence("anthropic")["env"])


class NoWriteAndNoLeakTest(LoginCase):
    def _arm(self):
        """Every stock function that writes, refreshes or picks a credential raises; ``called`` records the attempt."""
        from agent import credential_pool as cp
        from hermes_cli import auth
        called = []

        def trap(name):
            def boom(*args, **kwargs):
                called.append(name)
                raise AssertionError(f"login health called {name}")
            return boom
        targets = [(cp.CredentialPool, "select"), (cp.CredentialPool, "_persist"), (auth, "_save_auth_store")]
        targets += [(auth, n) for n in dir(auth) if n.lstrip("_").startswith(("refresh", "save_")) and callable(getattr(auth, n))]
        targets += [(cp.CredentialPool, n) for n in dir(cp.CredentialPool) if "refresh" in n and callable(getattr(cp.CredentialPool, n))]
        for owner, name in targets:
            if hasattr(owner, name):
                old = getattr(owner, name)
                setattr(owner, name, trap(f"{getattr(owner, '__name__', owner)}.{name}"))
                self.addCleanup(setattr, owner, name, old)
        return called, len(targets)

    def test_a_poll_with_dead_logins_calls_no_select_no_refresh_no_save(self):
        called, armed = self._arm()
        self.assertGreater(armed, 5)
        self.pool.update({"openai-codex": [{"last_status": "dead"}], "xai-oauth": [{"last_status": "dead"}]})
        self.state["xai-oauth"] = {"last_auth_error": {"relogin_required": True, "code": "xai_refresh_failed", "at": "2026-12-14T10:00:00Z"}}
        self.tc({"accounts": [dead()]})
        for refresh in (0, 1):
            response = self.get(refresh=refresh)
            self.assertEqual([self.login(response, p)["state"] for p in ("anthropic", "xai-oauth", "openai-codex")], ["relogin"] * 3)
        self.assertEqual(called, [])

    def test_the_real_stock_readers_read_a_dead_row_and_a_marker_from_a_temp_home_and_write_nothing(self):
        from hermes_cli import auth
        home = os.environ["HERMES_HOME"]
        self.assertNotIn("/.hermes/", home.replace(os.path.expanduser("~/.hermes") + "/", "/.hermes/") if home.startswith(os.path.expanduser("~/.hermes")) else "")
        path = auth.get_hermes_home() / "auth.json" if hasattr(auth, "get_hermes_home") else None
        if path is None or not str(path).startswith(home):
            self.skipTest("this Hermes does not keep auth.json under HERMES_HOME")
        store = {"version": 1, "credential_pool": {"openai-codex": [{"id": "a", "label": "x", "auth_type": "oauth", "priority": 0, "source": "manual",
                                                                      "access_token": CODEX_TOKEN, "last_status": "dead", "last_status_at": NOW - 5,
                                                                      "last_error_reason": "invalid_grant"}]},
                 "providers": {"xai-oauth": {"last_auth_error": {"relogin_required": True, "code": "xai_refresh_failed", "at": "2026-12-14T10:00:00Z"}}}}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(store))
        before = path.read_bytes()
        self.addCleanup(lambda: path.exists() and path.unlink())
        called, _ = self._arm()
        self.quota._pool_entries = type(self.quota)._default_pool_entries if hasattr(type(self.quota), "_default_pool_entries") else self.quota.__dict__["_default_pool_entries"]
        self.quota._auth_state = self.quota.__dict__["_default_auth_state"]
        response = self.get()
        self.assertEqual(self.login(response, "openai-codex")["state"], "relogin")
        self.assertEqual(self.login(response, "xai-oauth")["state"], "relogin")
        self.assertEqual((called, path.read_bytes()), ([], before))
        self.assertNotIn(CODEX_TOKEN, response.text)

    def test_no_token_refresh_token_preview_or_body_reaches_a_login_field(self):
        secret = {"access_token": TOKEN, "refresh_token": "rt-" + TOKEN, "token_preview": TOKEN[:8] + "…", "body": BODY_MARK}
        self.pool["openai-codex"] = [dict(secret, last_status="dead", last_status_at=NOW, last_error_reason=TOKEN, last_error_message=BODY_MARK)]
        self.state["xai-oauth"] = {"last_auth_error": dict(secret, relogin_required=True, code=TOKEN, at=TOKEN, message=BODY_MARK)}
        self.tc({"accounts": [dead(errorReason={"code": TOKEN, "remedy": TOKEN, "message": BODY_MARK}, name=TOKEN, refreshToken=TOKEN, accessToken=TOKEN)]})
        response = self.get()
        for pid in ("anthropic", "xai-oauth", "openai-codex"):
            login = self.login(response, pid)
            blob = json.dumps(login)
            for secret_text in (TOKEN, "rt-" + TOKEN, TOKEN[:8], BODY_MARK):
                self.assertNotIn(secret_text, blob, pid)
            self.assertEqual(login["state"], "relogin", pid)
            self.assertIsNone(login["code"], pid)
        self.assertNotIn(BODY_MARK, response.text)
        self.assertNotIn(TOKEN, response.text)


if __name__ == "__main__":
    unittest.main()
