"""Quota 0.8.1 safety fixes (review t_75f04fc8, M1-M3): only a HERMES-OWNED login is ever read through a stock resolver that can refresh.

* M1: a SuperGrok ``not_connected`` row obeys the 300 s floor (stock's ``resolve_xai_http_credentials`` runs ``select()``, which refreshes and saves).
* M2: a named profile never borrows the root's xAI grant: no resolver call unless THIS home's own ``auth.json`` holds an xAI login.
* M3: Claude on a non-TeamClaude route calls stock's fetcher only with a Hermes-owned credential; Claude Code's own login file alone is not one.

Nothing here reaches the network or a real login: every upstream is a stub, every home is a temp dir outside ``~/.hermes``, ``auth.json`` files are fixtures.

Run: HERMES_HOME=<temp> PYTHONPATH=~/.hermes/hermes-agent <hermes python> -m unittest discover -s tests -p 'test_quota*.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import pathlib
import shutil
import tempfile
import unittest

from test_quota import GROK_BILLING, GROK_URL, TOKEN, QuotaCase, json_response, snapshot, window  # noqa: E402

NO_XAI = {"provider": "xai", "api_key": "", "base_url": "https://api.x.ai/v1"}  # what stock answers with no xAI OAuth login


def xai_row():
    return {"id": "x1", "label": "x", "auth_type": "oauth", "priority": 0, "source": "manual", "access_token": TOKEN, "refresh_token": "rt-" + TOKEN}


def write_auth(home, store):
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "auth.json"), "w") as handle:
        json.dump(store, handle)


class HomesCase(QuotaCase):
    """A temp Hermes root plus a named-profile home under it, the real ``_default_xai_own`` / ``_default_claude_owned`` and no stub of the pool reads."""

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp(prefix="hb-own-login-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.profile = os.path.join(self.root, "profiles", "bot")
        os.makedirs(self.profile)
        keys = ("HERMES_HOME", "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
        saved = {k: os.environ.get(k) for k in keys}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        for k in keys[2:]:
            os.environ.pop(k, None)
        os.environ["HERMES_HOME"] = self.root  # never unset: a later mkdtemp with no HERMES_HOME would be judged against the live home by the guard
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.root, "claude")  # never the real ~/.claude
        # the real checks (QuotaCase's own cleanup puts the originals back)
        self.quota._xai_own, self.quota._claude_owned, self.quota._presence = (self.quota._default_xai_own, self.quota._default_claude_owned,
                                                                              self.quota._default_presence)

    def use(self, home):
        os.environ["HERMES_HOME"] = home

    def claude_code_file(self):
        os.makedirs(os.environ["CLAUDE_CONFIG_DIR"], exist_ok=True)
        with open(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json"), "w") as handle:
            handle.write(json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat-FIXTURE", "refreshToken": "rt-FIXTURE", "expiresAt": 1}}))

    def put_pool(self, home, rows):
        """A real auth.json under ``home`` that stock's ``read_credential_pool`` reads (the pool rows of anthropic)."""
        write_auth(home, {"version": 1, "credential_pool": {"anthropic": rows}})


class XaiFloorTest(QuotaCase):
    """M1: no bypass for SuperGrok."""

    def test_xai_not_connected_polled_10_times_in_60_s_with_refresh_calls_the_resolver_once(self):
        self.creds = dict(NO_XAI)  # the stub answers {"provider": "xai"}: stock found no xAI OAuth login
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual(self.creds_calls.count(1), 1)
        self.assertEqual(self.net.requests, [])

    def test_the_resolver_runs_again_after_the_floor(self):
        self.creds = dict(NO_XAI)
        self.get()
        self.clock.advance(299)
        self.get(refresh=1)
        self.assertEqual(self.creds_calls.count(1), 1)
        self.clock.advance(2)
        self.get(refresh=1)
        self.assertEqual(self.creds_calls.count(1), 2)

    def test_a_login_that_appears_in_the_own_auth_json_is_read_at_once(self):
        self.xai_own = {"pool": False, "state": False, "token": False}
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.assertEqual(self.creds_calls, [], "no own login: no resolver call at all (M2)")
        self.clock.advance(10)
        self.xai_own = {"pool": True, "state": True, "token": True}
        self.present["xai-oauth"] = {"pool": True, "token": True}  # the presence stub: absent -> present
        self.login_xai()
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.assertEqual(self.row(self.get(refresh=1), "xai-oauth")["state"], "ok")
        self.assertEqual((self.creds_calls.count(1), len(self.net.calls(GROK_URL))), (1, 1))

    def test_a_presence_that_was_already_there_does_not_reopen_the_floor(self):
        self.creds = dict(NO_XAI)
        self.present["xai-oauth"] = {"pool": True}  # an own row that stock could not use (a failed refresh): not_connected, present at that read
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual(self.creds_calls.count(1), 1)


class XaiOwnHomeTest(HomesCase):
    """M2: the grant must be in THIS home's own auth.json."""

    def setUp(self):
        super().setUp()
        self.creds = dict(NO_XAI)
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [xai_row()]},
                               "providers": {"xai-oauth": {"tokens": {"access_token": TOKEN, "refresh_token": "rt-" + TOKEN}}}})  # the ROOT holds a grant

    def test_a_named_profile_with_an_empty_auth_json_makes_no_resolver_call_and_is_not_connected(self):
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)
        self.login_xai()  # even a resolver that WOULD answer (stock's would, with the root's grant) is never asked
        for _ in range(3):
            row = self.row(self.get(refresh=1), "xai-oauth")
            self.clock.advance(400)
        self.assertEqual((row["state"], row["connected"], row["windows"]), ("not_connected", False, []))
        self.assertEqual(self.creds_calls, [])
        self.assertEqual(self.net.requests, [])

    def test_a_named_profile_with_no_auth_json_at_all_is_the_same(self):
        self.use(self.profile)
        self.login_xai()
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.assertEqual((self.creds_calls, self.net.requests), ([], []))

    def test_stock_would_have_lent_the_root_grant_to_the_profile(self):  # pins the premise: read_credential_pool falls back to the root, our own read does not
        from hermes_cli.auth import read_credential_pool
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)
        self.assertTrue(read_credential_pool("xai-oauth"), "stock's read borrows the root's rows")
        self.assertEqual(self.quota._default_xai_own(), {"pool": False, "state": False, "token": False})
        self.assertEqual(self.quota._default_presence("xai-oauth"), {"pool": False, "token": False})

    def test_a_profile_with_its_own_xai_row_still_reads(self):
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [xai_row()]}})
        self.use(self.profile)
        self.login_xai()
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual((row["state"], row["connected"]), ("ok", True))
        self.assertEqual((self.creds_calls.count(1), len(self.net.calls(GROK_URL))), (1, 1))

    def test_a_profile_with_its_own_provider_state_still_reads(self):
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": TOKEN}}}})
        self.use(self.profile)
        self.login_xai()
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "ok")

    def test_the_root_itself_with_its_own_grant_reads(self):
        self.use(self.root)
        self.login_xai()
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "ok")

    def test_a_broken_or_odd_auth_json_is_no_login_and_no_resolver_call(self):
        self.use(self.profile)
        self.login_xai()
        for text in ("{ not json", "[]", "null", json.dumps({"credential_pool": {"xai-oauth": "x"}, "providers": {"xai-oauth": []}}),
                     json.dumps({"credential_pool": {"xai-oauth": []}, "providers": {"xai-oauth": {}}})):
            with open(os.path.join(self.profile, "auth.json"), "w") as handle:
                handle.write(text)
            self.quota.reset()
            self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected", text)
        self.assertEqual(self.creds_calls, [])

    def test_an_own_xai_check_that_raises_is_no_resolver_call(self):
        self.login_xai()
        self.quota._xai_own = lambda: (_ for _ in ()).throw(RuntimeError("boom " + TOKEN))
        response = self.get()
        self.assertEqual(self.row(response, "xai-oauth")["state"], "not_connected")
        self.assertEqual(self.creds_calls, [])
        self.assertNotIn(TOKEN, response.text)

    def test_the_own_read_leaves_auth_json_untouched_and_keeps_no_token(self):
        path = os.path.join(self.profile, "auth.json")
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [xai_row()]}})
        before = pathlib.Path(path).read_bytes()
        self.use(self.profile)
        found = self.quota._default_xai_own()
        self.assertEqual(pathlib.Path(path).read_bytes(), before)
        self.assertTrue(all(isinstance(v, bool) for v in found.values()))
        self.assertNotIn(TOKEN, json.dumps(found))


class ClaudeOwnedLoginTest(QuotaCase):
    """M3 with stubs: the fetcher is called only when a Hermes-owned credential exists; the route decides first."""

    def test_nothing_owned_makes_no_fetcher_call_and_is_not_connected(self):
        self.claude_owned = {"pool": False, "env": False}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])  # stock WOULD answer (from Claude Code's file)
        for _ in range(3):
            row = self.row(self.get(refresh=1), "anthropic")
            self.clock.advance(400)
        self.assertEqual((row["state"], row["connected"], row["windows"], row["login"]["state"]), ("not_connected", False, [], "unknown"))
        self.assertEqual(self.claude_calls(), [])

    def test_something_owned_calls_the_fetcher_once(self):
        self.claude_owned = {"pool": False, "env": True}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.assertEqual(self.row(self.get(), "anthropic")["state"], "ok")
        self.assertEqual(len(self.claude_calls()), 1)

    def test_an_owned_check_that_raises_fails_closed(self):
        self.quota._claude_owned = lambda: (_ for _ in ()).throw(RuntimeError("boom " + TOKEN))
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        response = self.get()
        self.assertEqual(self.row(response, "anthropic")["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])
        self.assertNotIn(TOKEN, response.text)

    def test_an_owned_credential_that_appears_is_read_at_once(self):
        self.claude_owned = {"pool": False, "env": False}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.assertEqual(self.row(self.get(), "anthropic")["state"], "not_connected")
        self.clock.advance(10)
        self.claude_owned = {"pool": True, "env": False}
        self.present["anthropic"] = {"pool": True, "env": False}
        self.assertEqual(self.row(self.get(refresh=1), "anthropic")["state"], "ok")
        self.assertEqual(len(self.claude_calls()), 1)

    def test_the_teamclaude_route_is_unchanged_and_never_asks_what_is_owned(self):
        asked = []
        self.quota._claude_owned = lambda: asked.append(1) or {}
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes["http://127.0.0.1:3456/teamclaude/quota"] = json_response({"aggregate": {"weeklyShared": {"utilization": 0.24, "nextResetAt": 1797498000160}}})
        self.net.routes["http://127.0.0.1:3456/teamclaude/status"] = json_response({"accounts": []})
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], asked, self.claude_calls()), ("ok", [], []))


class ClaudeRealOwnedTest(HomesCase):
    """M3 on a temp home: the real owned-credential check, stock's pool read, a counting fetcher stub."""

    def setUp(self):
        super().setUp()
        self.use(self.root)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])

    def anthropic(self):
        return self.row(self.get(refresh=1), "anthropic")

    def test_only_a_claude_code_credentials_file_is_0_calls_and_not_connected(self):
        self.claude_code_file()
        row = self.anthropic()
        self.assertEqual((row["state"], row["connected"]), ("not_connected", False))
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.quota._default_presence("anthropic"), {"pool": False, "env": False}, "Q2's fingerprint: the file does not count")

    def test_a_hermes_owned_oat_env_key_is_1_call(self):
        os.environ["ANTHROPIC_TOKEN"] = "sk-ant-oat01-FIXTURE"
        row = self.anthropic()
        self.assertEqual((row["state"], len(self.claude_calls())), ("ok", 1))

    def test_a_hermes_owned_api_env_key_is_1_call(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-api03-FIXTURE"
        self.assertEqual((self.anthropic()["state"], len(self.claude_calls())), ("ok", 1))

    def test_an_oat_key_in_the_dotenv_of_the_home_is_1_call(self):
        with open(os.path.join(self.root, ".env"), "w") as handle:
            handle.write("OTHER=1\nexport CLAUDE_CODE_OAUTH_TOKEN='sk-ant-oat01-FIXTURE'\n")
        self.assertEqual(len(self.claude_calls()), 0)
        self.anthropic()
        self.assertEqual(len(self.claude_calls()), 1)

    def test_an_oat_key_next_to_claude_codes_file_is_not_owned_stock_prefers_the_file_and_refreshes_it(self):
        self.claude_code_file()
        os.environ["ANTHROPIC_TOKEN"] = "sk-ant-oat01-FIXTURE"
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_an_api_key_next_to_claude_codes_file_is_owned(self):
        self.claude_code_file()
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-api03-FIXTURE"
        self.assertEqual((self.anthropic()["state"], len(self.claude_calls())), ("ok", 1))

    def test_a_key_with_no_known_prefix_is_not_owned(self):  # TeamClaude's cc- proxy key, any other proxy key
        os.environ["ANTHROPIC_API_KEY"] = "cc-FIXTURE"
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_an_empty_env_value_is_nothing(self):
        os.environ["ANTHROPIC_API_KEY"] = "  "
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_a_pool_row_that_hermes_owns_is_1_call(self):
        self.put_pool(self.root, [{"id": "a", "label": "x", "auth_type": "oauth", "priority": 0, "source": "manual:hermes_pkce", "access_token": "sk-ant-oat01-FIXTURE"}])
        self.claude_code_file()
        self.assertEqual((self.anthropic()["state"], len(self.claude_calls())), ("ok", 1))

    def test_pool_rows_from_claude_code_or_an_env_key_are_not_owned(self):
        self.put_pool(self.root, [{"id": "a", "source": "claude_code", "auth_type": "oauth"}, {"id": "b", "source": "env:ANTHROPIC_API_KEY", "auth_type": "api_key"},
                                  {"id": "c", "source": " Claude_Code ", "auth_type": "oauth"}])
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.quota._default_presence("anthropic"), {"pool": False, "env": False})

    def test_polled_10_times_in_60_s_with_only_the_claude_code_file_is_still_0_calls(self):
        self.claude_code_file()
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual(self.claude_calls(), [])

    def test_the_presence_check_keeps_no_value(self):
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-api03-" + TOKEN
        found = self.quota._default_presence("anthropic")
        self.assertTrue(all(isinstance(v, bool) for v in found.values()))
        self.assertNotIn(TOKEN, json.dumps(found))


if __name__ == "__main__":
    unittest.main()
