"""Quota 0.8.1 safety fixes (review t_75f04fc8, M1-M3): only a HERMES-OWNED login is ever read through a stock resolver that can refresh.

* M1 / M2 (SuperGrok: no resolver, own home only) are replaced in 0.9.0 (A2): see ``test_quota_xai_codex.py``; no resolver is called at all any more.
* M3: Claude on a non-TeamClaude route calls stock's fetcher only with a Hermes-owned credential; Claude Code's own login file alone is not one.

Nothing here reaches the network or a real login: every upstream is a stub, every home is a temp dir outside ``~/.hermes``, ``auth.json`` files are fixtures.

Run: HERMES_HOME=<temp> PYTHONPATH=~/.hermes/hermes-agent <hermes python> -m unittest discover -s tests -p 'test_quota*.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import shutil
import tempfile
import unittest

from test_quota import CLAUDE_OWNED_TOKEN, TOKEN, QuotaCase, json_response, load_api, snapshot, window  # noqa: E402


def write_auth(home, store):
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, "auth.json"), "w") as handle:
        json.dump(store, handle)


class HomesCase(QuotaCase):
    """A temp Hermes root plus a named-profile home under it, the real ``_default_claude_owned`` and no stub of the pool reads."""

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
        self.quota._claude_owned, self.quota._presence = self.quota._default_claude_owned, self.quota._default_presence
        self.quota._claude_accounts = self.quota._default_claude_accounts

    def use(self, home):
        os.environ["HERMES_HOME"] = home

    def claude_code_file(self):
        os.makedirs(os.environ["CLAUDE_CONFIG_DIR"], exist_ok=True)
        with open(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json"), "w") as handle:
            handle.write(json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat-FIXTURE", "refreshToken": "rt-FIXTURE", "expiresAt": 1}}))

    def put_pool(self, home, rows):
        """A real auth.json under ``home`` that stock's ``read_credential_pool`` reads (the pool rows of anthropic)."""
        write_auth(home, {"version": 1, "credential_pool": {"anthropic": rows}})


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
        self.quota._claude_accounts = lambda: (_ for _ in ()).throw(RuntimeError("boom " + TOKEN))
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

    def test_a_row_with_no_token_is_not_owned_but_an_exhausted_one_is_read_with_its_own_key(self):  # 0.9.0 (D4): exhausted is cooling down, not dead
        self.put_pool(self.root, [self.oauth_row(id="b", access_token=""), self.oauth_row(id="c", access_token=None)])
        self.assertEqual(self.anthropic()["state"], "not_connected")
        self.assertEqual(self.claude_calls(), [])
        self.quota.reset()
        self.put_pool(self.root, [self.oauth_row(last_status="exhausted")])
        self.assertEqual((self.anthropic()["state"], self.fetch_keys), ("ok", [self.oauth_row()["access_token"]]))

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


if __name__ == "__main__":
    unittest.main()
