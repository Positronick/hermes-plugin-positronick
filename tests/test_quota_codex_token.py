"""Quota 0.9.0, Codex numbers (t_8025e9d2): ``/quota`` reads Codex with THIS home's own token, passed to stock explicitly, ``read_only=True``. Never a resolver,
a refresh, a pool ``select()`` or a write (spec D12: "Never: load_pool, select, a refresh, or a write to either auth.json").

Before this card ``read_codex`` called stock's ``fetch_account_usage("openai-codex")`` with NO key, so stock's ``_resolve_codex_usage_credentials`` ran
``resolve_codex_runtime_credentials(refresh_if_expiring=True)`` (tier 2), a forced refresh on a 401, and ``load_pool().select()`` (tier 3).

* ``CodexFetcherArgsTest``: what ``read_codex`` hands the fetcher (stubbed fetcher), the 401 rule, no stock call when there is nothing to read.
* ``DefaultFetcherArgsTest``: ``_default_usage_fetcher`` passes ``api_key`` / ``base_url`` / ``read_only`` and never calls a stock that cannot take them.
* ``CodexCredentialTest``: the real ``_default_codex_credential`` on temp homes (which login, which host).
* ``test_quota_xai_codex.NoRefreshNoWriteSpyTest.test_real_stock_codex_fetcher_*``: the REAL stock fetcher, httpx stubbed at the transport.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_codex_token.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import sys
import types
import unittest

import httpx

from test_quota import CODEX_TOKEN, QuotaCase, load_api, snapshot, window  # noqa: E402
from test_quota_own_login import HomesCase, write_auth  # noqa: E402
from test_quota_xai_codex import ACCT, IDENTITY, OTHER, PRINCIPAL, codex_account, codex_token, pool_row  # noqa: E402

RENEWS = "Not read: its sign-in renews when Hermes next uses it."
GATEWAY = "https://gw.example.test/v1"


def http_error(code):
    return httpx.HTTPStatusError(str(code), request=httpx.Request("GET", "https://x"), response=httpx.Response(code))


class CodexFetcherArgsTest(QuotaCase):
    def read(self, rows=()):
        self.codex_rows = list(rows)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Session", 10.0), window("Weekly", 44.0)], plan="Prolite", identity=IDENTITY)
        return self.row(self.get(), "openai-codex")

    def test_the_fetcher_gets_the_row_token_and_read_only(self):
        row = self.read([codex_account("c1", PRINCIPAL)])
        self.assertEqual(row["state"], "ok")
        self.assertEqual(self.codex_calls, [{"api_key": CODEX_TOKEN, "base_url": None, "read_only": True}], "one call: the explicit key, no refresh path")

    def test_the_hosts_of_a_gateway_row_goes_with_the_key(self):
        self.codex_credential = {"token": CODEX_TOKEN, "base_url": GATEWAY, "principal": PRINCIPAL}
        self.read()
        self.assertEqual(self.codex_calls, [{"api_key": CODEX_TOKEN, "base_url": GATEWAY, "read_only": True}])

    def test_no_codex_login_is_not_connected_and_stock_is_not_called(self):
        self.codex_credential = None
        row = self.read()
        self.assertEqual((row["state"], row["connected"], row["accounts"]), ("not_connected", False, []))
        self.assertEqual(self.codex_calls, [], "no credential, no fetcher call: stock would resolve one of its own")

    def test_only_dead_or_cooling_rows_is_a_failed_read_and_stock_is_not_called(self):
        self.codex_credential = {"token": None, "why": "no sign-in can be read now"}
        row = self.read([codex_account("c1", PRINCIPAL, dead=True, status="dead")])
        self.assertEqual((row["state"], self.codex_calls), ("unknown", []))

    def test_a_credential_reader_that_raises_is_a_failed_read_with_no_stock_call_and_no_leak(self):
        def boom():
            raise RuntimeError("auth broke " + CODEX_TOKEN)
        self.quota._codex_credential = boom
        response = self.get()
        self.assertEqual((self.row(response, "openai-codex")["state"], self.codex_calls), ("unknown", []))
        self.assertNotIn(CODEX_TOKEN, response.text)

    def test_a_hermes_that_cannot_take_the_keyword_is_not_called(self):
        def refuse(provider, on_error, **kw):
            self.codex_calls.append(kw)
            raise ImportError("this Hermes cannot fetch usage with an explicit key")
        self.quota._usage_fetcher = refuse
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], row["connected"], row["reason"]), ("unknown", False, "this Hermes cannot read ChatGPT / Codex usage"))

    def test_a_401_is_an_old_token_unknown_and_never_relogin(self):
        self.usage["openai-codex"] = http_error(401)
        self.codex_rows = [codex_account("c1", PRINCIPAL, email="kai@example.test")]
        row = self.row(self.get(), "openai-codex")
        (account,) = row["accounts"]
        self.assertEqual((account["state"], account["reason"], account["windows"], account["login"]["state"]), ("unknown", RENEWS, [], "unknown"))
        self.assertEqual((row["state"], row["login"]["state"], row["login"]["code"]), ("unknown", "unknown", None), "an old token is not a revoked login")
        self.assertEqual(self.codex_calls, [{"api_key": CODEX_TOKEN, "base_url": None, "read_only": True}], "ONE call: a 401 is not retried through a refresh")

    def test_a_401_after_a_good_read_keeps_that_accounts_numbers_stale(self):
        self.codex_credential = {"token": CODEX_TOKEN, "base_url": None, "principal": PRINCIPAL}
        self.codex_rows = [codex_account("c1", PRINCIPAL)]
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 44.0)], identity=IDENTITY)
        self.assertEqual(self.row(self.get(), "openai-codex")["state"], "ok")
        self.clock.advance(400)
        self.usage["openai-codex"] = http_error(401)
        row = self.row(self.get(), "openai-codex")
        (account,) = row["accounts"]
        self.assertEqual((account["state"], account["reason"], account["windows"][0]["used_percent"], account["login"]["state"]), ("stale", RENEWS, 44.0, "ok"))
        self.assertEqual(row["state"], "stale")

    def test_a_403_is_still_a_denied_login(self):
        self.usage["openai-codex"] = http_error(403)
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], row["login"]["state"], row["login"]["code"]), ("unknown", "relogin", "http_403"))

    def test_the_reason_is_one_sentence_with_one_full_stop(self):
        self.usage["openai-codex"] = http_error(401)
        self.codex_rows = [codex_account("c1", PRINCIPAL), codex_account("c2", OTHER)]
        for account in self.row(self.get(), "openai-codex")["accounts"]:
            self.assertEqual(account["reason"].count("."), 1, account["reason"])


class DefaultFetcherArgsTest(unittest.TestCase):
    def setUp(self):
        self.quota = load_api().quota
        self.saved = {name: sys.modules.get(name) for name in ("agent", "agent.account_usage")}

        def restore():
            for name, module in self.saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.addCleanup(restore)
        package, self.module = types.ModuleType("agent"), types.ModuleType("agent.account_usage")
        package.__path__ = []
        sys.modules["agent"], sys.modules["agent.account_usage"] = package, self.module

    def test_key_host_and_read_only_go_to_stock_as_keywords(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, *, base_url=None, api_key=None, read_only=False, on_error=None: seen.append((provider, base_url, api_key, read_only)) or "snap"
        self.assertEqual(self.quota._default_usage_fetcher("openai-codex", lambda exc: None, api_key="K", base_url=GATEWAY, read_only=True), "snap")
        self.assertEqual(seen, [("openai-codex", GATEWAY, "K", True)])

    def test_nothing_asked_nothing_sent(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, *, api_key=None, base_url=None, read_only=False, on_error=None: seen.append(
            {k: v for k, v in (("api_key", api_key), ("base_url", base_url), ("read_only", read_only or None)) if v is not None}) or None
        self.quota._default_usage_fetcher("anthropic", lambda exc: None, api_key="K")
        self.assertEqual(set(seen[0]), {"api_key"}, "Claude's read is unchanged: no base_url, no read_only")

    def test_a_stock_without_read_only_is_not_called(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, *, api_key=None, base_url=None: seen.append(provider)
        with self.assertRaises(ImportError):
            self.quota._default_usage_fetcher("openai-codex", lambda exc: None, api_key="K", read_only=True)
        self.assertEqual(seen, [], "it would refresh on a 401")

    def test_a_stock_without_base_url_is_not_called_when_a_host_is_asked(self):
        seen = []
        self.module.fetch_account_usage = lambda provider, *, api_key=None, read_only=False: seen.append(provider)
        with self.assertRaises(ImportError):
            self.quota._default_usage_fetcher("openai-codex", lambda exc: None, api_key="K", base_url=GATEWAY, read_only=True)
        self.assertEqual(seen, [], "it would send a gateway key to chatgpt.com")


class CodexCredentialTest(HomesCase):
    """The real ``_default_codex_credential`` on a temp root plus a named profile ``bot``."""

    def setUp(self):
        super().setUp()
        self.quota._pool_entries, self.quota._auth_state = self.quota._default_pool_entries, self.quota._default_auth_state
        self.tokens = {"access_token": codex_token(user="u-single"), "refresh_token": "rt-single"}

    def credential(self, root, profile=None, home=None):
        write_auth(self.root, root)
        write_auth(self.profile, profile if profile is not None else {"version": 1})
        self.use(home or self.profile)
        return self.quota._default_codex_credential()

    def test_this_homes_own_singleton_wins_over_the_default_profiles(self):
        root_tokens = {"access_token": codex_token(user="u-root"), "refresh_token": "rt-root"}
        own = self.credential({"version": 1, "providers": {"openai-codex": {"tokens": root_tokens}}},
                              {"version": 1, "providers": {"openai-codex": {"tokens": self.tokens}}})
        self.assertEqual(own["token"], self.tokens["access_token"], "never the default profile's token when this home has its own")

    def test_a_home_with_no_login_of_its_own_reads_the_default_profiles_as_stock_does(self):
        got = self.credential({"version": 1, "providers": {"openai-codex": {"tokens": self.tokens}}})
        self.assertEqual(got["token"], self.tokens["access_token"])

    def test_pool_rows_are_read_by_priority_and_a_dead_or_cooling_row_is_skipped(self):
        rows = [pool_row("c0", codex_token(user="u0"), priority=0, last_status="dead"), pool_row("c1", codex_token(user="u1"), priority=1, last_error_reset_at=4_102_444_800),
                pool_row("c3", codex_token(user="u3"), priority=3), pool_row("c2", codex_token(user="u2"), priority=2)]
        got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": rows}})
        self.assertEqual(got["token"], rows[3]["access_token"], "priority 2: the first that is neither dead nor cooling")

    def test_a_gateway_row_keeps_its_own_host(self):
        row = pool_row("g1", codex_token(user="u-gw"), base_url=GATEWAY)
        got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [row]}})
        self.assertEqual(got["base_url"], GATEWAY, "a gateway key belongs to its own host: never chatgpt.com (upstream #121486)")

    def test_a_row_with_the_canonical_host_goes_to_stocks_route(self):
        row = pool_row("c1", codex_token(), base_url="https://chatgpt.com/backend-api/codex")
        got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [row]}})
        self.assertEqual(got["base_url"], "https://chatgpt.com/backend-api/codex")

    def test_the_singleton_wins_over_a_usable_pool_row_of_another_account(self):
        other = pool_row("c9", codex_token(account="acct-other", user="u-other"), priority=0)
        got = self.credential({"version": 1}, {"version": 1, "providers": {"openai-codex": {"tokens": self.tokens}}, "credential_pool": {"openai-codex": [other]}})
        self.assertEqual(got["token"], self.tokens["access_token"], "stock's tier 2 uses the singleton; the pool is only the fallback (v1.0.6 auth_codex.py:665-672, :716-717)")
        self.assertEqual(got["principal"], self.quota._codex_principal(self.tokens["access_token"]))
        self.assertNotEqual(got["principal"], self.quota._codex_principal(other["access_token"]))

    def test_a_cooldown_stored_in_milliseconds_is_read_like_stock(self):
        now = self.quota._clock()
        ended = pool_row("c1", codex_token(user="u-ended"), priority=0, last_error_reset_at=int((now - 60) * 1000))
        cooling = pool_row("c2", codex_token(user="u-cool"), priority=0, last_error_reset_at=int((now + 3600) * 1000))
        got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [ended]}})
        self.assertEqual(got["token"], ended["access_token"], "ended 60 s ago, in ms: stock reads it (_parse_absolute_timestamp, #103349)")
        got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [cooling]}})
        self.assertIsNone(got["token"], "still cooling, in ms: skipped")

    def test_a_cooldown_in_seconds_and_in_iso_reads_as_before(self):
        now = self.quota._clock()
        iso = lambda t: self.quota._iso(t)
        for stamp, usable in ((now - 60, True), (now + 3600, False), (iso(now - 60), True), (iso(now + 3600), False)):
            row = pool_row("c1", codex_token(user="u-x"), last_error_reset_at=stamp)
            got = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [row]}})
            self.assertEqual(got["token"] is not None, usable, stamp)

    def test_only_dead_rows_say_so_and_no_login_is_none(self):
        dead = self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c1", codex_token(), last_status="dead")]}})
        self.assertEqual((dead["token"], bool(dead["why"])), (None, True))
        self.assertIsNone(self.credential({"version": 1}, {"version": 1}))

    def test_an_api_key_row_and_a_singleton_without_a_refresh_token_are_no_login(self):
        rows = [pool_row("k1", "sk-key", auth_type="api_key")]
        half = {"access_token": codex_token()}
        self.assertIsNone(self.credential({"version": 1}, {"version": 1, "credential_pool": {"openai-codex": rows}, "providers": {"openai-codex": {"tokens": half}}}),
                          "stock's ``_read_codex_tokens`` refuses it too (:146-165)")

    def test_the_credential_carries_the_principal_for_the_401_account(self):
        got = self.credential({"version": 1, "providers": {"openai-codex": {"tokens": {"access_token": codex_token(), "refresh_token": "rt"}}}})
        self.assertEqual(got["principal"], PRINCIPAL)
        self.assertNotIn(ACCT, repr({k: v for k, v in got.items() if k not in ("token", "principal")}))


if __name__ == "__main__":
    unittest.main()
