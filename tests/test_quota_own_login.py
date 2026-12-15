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

from test_quota import CLAUDE_OWNED_TOKEN, GROK_BILLING, GROK_URL, TOKEN, QuotaCase, json_response, load_api, snapshot, window  # noqa: E402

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
        self.quota._claude_token = self.quota._default_claude_token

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
        self.claude_owned, self.claude_token = {"pool": False, "env": False}, None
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
        self.assertEqual((len(self.claude_calls()), self.fetch_keys), (1, [CLAUDE_OWNED_TOKEN]), "the owned key is passed explicitly: stock never resolves one")

    def test_the_fetcher_is_never_called_without_an_explicit_key(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        for _ in range(3):
            self.get(refresh=1)
            self.clock.advance(400)
        self.assertEqual(self.claude_calls(), ["anthropic"] * 3)
        self.assertNotIn(None, self.fetch_keys)

    def test_the_owned_key_is_in_no_answer_no_cache_and_no_fingerprint(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        response = self.get()
        self.assertNotIn(CLAUDE_OWNED_TOKEN, response.text)
        self.get()
        self.assertTrue(self.quota._entries)
        for entry in self.quota._entries.values():
            self.assertNotIn(CLAUDE_OWNED_TOKEN, repr([getattr(entry, name, None) for name in type(entry).__slots__]))

    def test_an_owned_check_that_raises_fails_closed(self):
        self.quota._claude_token = lambda: (_ for _ in ()).throw(RuntimeError("boom " + TOKEN))
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        response = self.get()
        self.assertEqual(self.row(response, "anthropic")["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])
        self.assertNotIn(TOKEN, response.text)

    def test_an_owned_credential_that_appears_is_read_at_once(self):
        self.claude_owned, self.claude_token = {"pool": False, "env": False}, None
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])
        self.assertEqual(self.row(self.get(), "anthropic")["state"], "not_connected")
        self.clock.advance(10)
        self.claude_owned, self.claude_token = {"pool": True, "env": False}, CLAUDE_OWNED_TOKEN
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
    """M3 on a temp home: the real owned-token lookup, the real pool read, a counting fetcher stub that records the explicit key it was given."""

    OAT = "sk-ant-oat-FIXTURE-ENV"
    API = "sk-ant-api-FIXTURE-ENV"

    def setUp(self):
        super().setUp()
        self.use(self.root)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 20.0)])

    def anthropic(self):
        return self.row(self.get(refresh=1), "anthropic")

    def oauth_row(self, **fields):
        return {"id": "a", "label": "x", "auth_type": "oauth", "priority": 0, "source": "manual:hermes_pkce", "access_token": "sk-ant-oat-FIXTURE-POOL", **fields}

    def test_only_a_claude_code_credentials_file_is_0_calls_and_not_connected(self):
        self.claude_code_file()
        row = self.anthropic()
        self.assertEqual((row["state"], row["connected"]), ("not_connected", False))
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.quota._default_presence("anthropic"), {"pool": False, "env": False}, "Q2's fingerprint: the file does not count")

    def test_a_hermes_owned_oat_env_key_is_1_call_with_exactly_that_key(self):
        os.environ["ANTHROPIC_TOKEN"] = self.OAT
        row = self.anthropic()
        self.assertEqual((row["state"], len(self.claude_calls()), self.fetch_keys), ("ok", 1, [self.OAT]))

    def test_a_hermes_owned_api_env_key_is_1_call_with_exactly_that_key(self):
        os.environ["ANTHROPIC_API_KEY"] = self.API
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", [self.API]))

    def test_an_oat_key_in_the_dotenv_of_the_home_is_1_call_with_exactly_that_key(self):
        with open(os.path.join(self.root, ".env"), "w") as handle:
            handle.write("OTHER=1\nexport CLAUDE_CODE_OAUTH_TOKEN='%s'\n" % self.OAT)
        self.assertEqual(len(self.claude_calls()), 0)
        self.anthropic()
        self.assertEqual(self.fetch_keys, [self.OAT])

    def test_an_oat_key_next_to_claude_codes_file_is_passed_explicitly_so_the_file_is_never_read(self):  # F2: stock's explicit path skips the file and the Keychain
        self.claude_code_file()
        os.environ["ANTHROPIC_TOKEN"] = self.OAT
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", [self.OAT]))

    def test_an_api_key_next_to_claude_codes_file_is_passed_explicitly(self):
        self.claude_code_file()
        os.environ["ANTHROPIC_API_KEY"] = self.API
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", [self.API]))

    def test_a_key_with_no_known_prefix_is_not_owned(self):  # TeamClaude's cc- proxy key, any other proxy key
        os.environ["ANTHROPIC_API_KEY"] = "cc-FIXTURE"
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_an_empty_env_value_is_nothing(self):
        os.environ["ANTHROPIC_API_KEY"] = "  "
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_an_owned_oauth_pool_row_is_1_call_with_that_rows_token(self):
        self.put_pool(self.root, [self.oauth_row()])
        self.claude_code_file()
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", ["sk-ant-oat-FIXTURE-POOL"]))

    def test_an_owned_oauth_row_with_last_status_ok_counts(self):
        self.put_pool(self.root, [self.oauth_row(last_status="ok")])
        self.assertEqual(self.anthropic()["state"], "ok")

    def test_a_manual_api_key_pool_row_beside_claude_codes_file_is_0_calls(self):  # QA F2 case 1: stock skips an api_key row and refreshes Claude Code's file
        self.put_pool(self.root, [self.oauth_row(auth_type="api_key", access_token="sk-ant-api-FIXTURE-POOL")])
        self.claude_code_file()
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.quota._default_presence("anthropic"), {"pool": False, "env": False})

    def test_a_dead_oauth_pool_row_beside_claude_codes_file_is_0_calls(self):  # QA F2 case 2
        self.put_pool(self.root, [self.oauth_row(last_status="dead")])
        self.claude_code_file()
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_an_exhausted_row_and_a_row_with_no_token_are_not_owned_either(self):
        self.put_pool(self.root, [self.oauth_row(last_status="exhausted"), self.oauth_row(id="b", access_token=""), self.oauth_row(id="c", access_token=None)])
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])

    def test_a_dead_row_is_skipped_and_the_next_usable_row_is_the_one_passed(self):
        self.put_pool(self.root, [self.oauth_row(last_status="dead"), self.oauth_row(id="b", access_token="sk-ant-oat-FIXTURE-SECOND")])
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", ["sk-ant-oat-FIXTURE-SECOND"]))

    def test_an_oat_env_key_with_no_file_but_a_keychain_login_is_0_refreshes_because_stock_never_resolves(self):  # QA F2 case 3: the key is passed explicitly
        os.environ["ANTHROPIC_TOKEN"] = self.OAT
        self.assertEqual(self.anthropic()["state"], "ok")
        self.assertEqual(self.fetch_keys, [self.OAT], "an explicit key: stock's resolver (file, Keychain) is not reached")

    def test_pool_rows_from_claude_code_or_an_env_key_are_not_owned(self):
        self.put_pool(self.root, [self.oauth_row(id="a", source="claude_code"), self.oauth_row(id="b", source="env:ANTHROPIC_API_KEY"),
                                  self.oauth_row(id="c", source=" Claude_Code ")])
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
        os.environ["ANTHROPIC_API_KEY"] = self.API + TOKEN
        self.put_pool(self.root, [self.oauth_row(access_token="sk-ant-oat-" + TOKEN)])
        found = self.quota._default_presence("anthropic")
        self.assertEqual(found, {"pool": True, "env": True})
        self.assertTrue(all(isinstance(v, bool) for v in found.values()))
        self.assertNotIn(TOKEN, json.dumps(found))

    def test_the_owned_key_is_in_no_answer_and_no_cache_entry(self):
        os.environ["ANTHROPIC_TOKEN"] = self.OAT + TOKEN
        response = self.get(refresh=1)
        self.assertNotIn(TOKEN, response.text)
        for entry in self.quota._entries.values():
            self.assertNotIn(TOKEN, repr([getattr(entry, name, None) for name in type(entry).__slots__]))


class DefaultFetcherExplicitKeyTest(unittest.TestCase):
    """``_default_usage_fetcher`` hands the key to stock as ``api_key=`` and never calls a stock that cannot take one."""

    def setUp(self):
        import sys
        import types
        self.quota = load_api().quota
        self.saved = {name: sys.modules.get(name) for name in ("agent", "agent.account_usage")}

        def restore():
            for name, module in self.saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.addCleanup(restore)
        self.package, self.module, self.types = types.ModuleType("agent"), types.ModuleType("agent.account_usage"), types
        self.package.__path__ = []
        sys.modules["agent"], sys.modules["agent.account_usage"] = self.package, self.module

    def test_the_key_goes_to_stock_as_api_key(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, *, base_url=None, api_key=None, on_error=None: seen.append((provider, api_key)) or "snap"
        self.assertEqual(self.quota._default_usage_fetcher("anthropic", lambda exc: None, api_key="sk-ant-oat-K"), "snap")
        self.assertEqual(seen, [("anthropic", "sk-ant-oat-K")])

    def test_no_key_means_no_api_key_argument(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, **kw: seen.append(kw) or None
        self.quota._default_usage_fetcher("openai-codex", lambda exc: None)
        self.assertNotIn("api_key", seen[0])

    def test_a_stock_that_cannot_take_a_key_is_not_called(self):
        seen = []
        self.module.fetch_account_usage = lambda provider: seen.append(provider)
        with self.assertRaises(ImportError):
            self.quota._default_usage_fetcher("anthropic", lambda exc: None, api_key="sk-ant-oat-K")
        self.assertEqual(seen, [])


class XaiTokenlessBlockTest(HomesCase):
    """F1: stock's own quarantine leaves ``providers.xai-oauth = {tokens: {}, last_auth_error}`` in a profile; that is no login."""

    QUARANTINED = {"version": 1, "providers": {"xai-oauth": {"tokens": {}, "last_auth_error": {"code": "invalid_grant", "relogin_required": True,
                                                                                            "at": "2026-12-14T10:00:00Z"}}}}

    def setUp(self):
        super().setUp()
        self.creds = dict(NO_XAI)
        self.login_xai()
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [xai_row()]}})  # the ROOT holds a grant
        write_auth(self.profile, self.QUARANTINED)
        self.use(self.profile)

    def test_a_tokenless_own_block_makes_no_resolver_call_and_is_not_connected(self):
        for _ in range(3):
            row = self.row(self.get(refresh=1), "xai-oauth")
            self.clock.advance(400)
        self.assertEqual((row["state"], row["connected"], row["windows"]), ("not_connected", False, []))
        self.assertEqual((self.creds_calls, self.net.requests), ([], []))

    def test_own_state_is_true_but_it_is_no_login(self):
        self.assertEqual(self.quota._default_xai_own(), {"pool": False, "state": True, "token": False})
        self.assertEqual(self.quota._default_presence("xai-oauth"), {"pool": False, "token": False})

    def test_an_empty_own_pool_list_next_to_the_block_is_the_same(self):
        write_auth(self.profile, {**self.QUARANTINED, "credential_pool": {"xai-oauth": []}})
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.assertEqual(self.creds_calls, [])

    def test_the_block_with_a_token_put_back_by_a_new_login_reads(self):
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": TOKEN}, "last_auth_error": {"relogin_required": True}}}})
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "ok")
        self.assertEqual(self.creds_calls.count(1), 1)


class OwnHomeLoginHealthTest(HomesCase):
    """F1's blue note: ``_hermes_login`` reads xAI pool rows and state from THIS home's own ``auth.json``, never the root's."""

    def setUp(self):
        super().setUp()
        self.creds = dict(NO_XAI)
        self.root_marker = {"tokens": {}, "last_auth_error": {"code": "invalid_grant", "relogin_required": True, "at": "2026-12-11T14:39:00Z"}}
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": self.root_marker},
                               "credential_pool": {"xai-oauth": [dict(xai_row(), last_status="dead", last_status_at=1.0e9, last_error_reason="refresh_failed")]}})
        write_auth(self.profile, {"version": 1})

    def login(self, home):
        self.use(home)
        self.quota.reset()
        return self.row(self.get(), "xai-oauth")["login"]

    def test_a_bot_with_no_xai_login_does_not_show_the_roots_relogin_alert(self):
        self.assertEqual(self.login(self.profile)["state"], "unknown")

    def test_the_root_itself_shows_its_own_dead_row(self):
        self.assertEqual(self.login(self.root)["state"], "relogin")

    def test_the_default_readers_for_xai_are_own_home_and_the_others_stay_stock(self):
        self.use(self.profile)
        self.assertEqual((self.quota._default_pool_entries("xai-oauth"), self.quota._default_auth_state("xai-oauth")), ([], None))
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [xai_row(), "junk"]}, "providers": {"xai-oauth": {"tokens": {}}}})
        self.assertEqual((len(self.quota._default_pool_entries("xai-oauth")), self.quota._default_auth_state("xai-oauth")), (1, {"tokens": {}}))


if __name__ == "__main__":
    unittest.main()
