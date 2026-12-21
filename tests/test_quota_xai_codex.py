"""Quota 0.9.0 (A2 of the accounts spec): ``accounts[]`` on the SuperGrok and Codex rows of GET /quota, inherited logins included.

* Codex: one account from the snapshot's ``identity`` (id = ``codex:`` + a hash, never the principal and never ``account_key``), its email from the
  ``https://api.openai.com/profile`` claim of its own token (D3); the other pool rows listed ``unknown`` "Not read" with their label and ``last_status``.
* SuperGrok: the rows of stock ``read_credential_pool("xai-oauth")`` (this profile's, else the DEFAULT profile's: a profile with 0 own rows and 2 root rows), one billing
  GET per row with THAT row's own token. No resolver, no ``load_pool``, no ``select()``, no refresh, no save: a spy that raises on every one of them runs across
  every ``/quota`` path.

Nothing here reaches the network or a real login: every upstream is a stub, every home is a temp dir outside ``~/.hermes``.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_xai_codex.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import base64
import hashlib
import json
import os
import pathlib
import shutil
import tempfile
import unittest

import httpx

from test_quota import (GROK_BILLING, GROK_URL, TC_STATUS_URL, TC_URL, TOKEN, QuotaCase, codex_account, json_response, snapshot, window,  # noqa: E402
                        xai_account)
from test_quota_own_login import HomesCase, write_auth  # noqa: E402


def jwt(**claims):
    """An unsigned three-part token: the plugin decodes the payload for display only."""
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def sha16(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


ACCT, USER = "5f0c1d52-aaaa-bbbb-cccc-0123456789ab", "user-ZZZ999"
PRINCIPAL = f"{ACCT}:{USER}"
IDENTITY = f"codex:{PRINCIPAL}"
EMAIL = "kai@example.test"
OTHER = "5f0c1d52-1111-2222-3333-0123456789ab:user-AAA111"
CODEX_USAGE = {"plan_type": "prolite", "rate_limit": {"primary_window": {"used_percent": 10.0, "limit_window_seconds": 18000, "reset_at": 1_900_000_000},
                                                      "secondary_window": {"used_percent": 44.0, "limit_window_seconds": 604800, "reset_at": 1_900_100_000}}}


def codex_token(account=ACCT, user=USER, email=EMAIL, **extra):
    claims = {"sub": "auth0|should-not-win", "https://api.openai.com/auth": {"chatgpt_account_id": account, "chatgpt_user_id": user}, **extra}
    if email is not None:
        claims["https://api.openai.com/profile"] = {"email": email}
    return jwt(**claims)


def xai_token(sub="sub-1"):
    return jwt(sub=sub, exp=1_900_000_000)


def pool_row(rid, token, label="x", **over):
    row = {"id": rid, "label": label, "auth_type": "oauth", "priority": 0, "source": "manual:device_code", "access_token": token, "refresh_token": "rt-" + token}
    row.update(over)
    return row


class CodexAccountsTest(QuotaCase):
    def read(self, rows=(), identity=IDENTITY, plan="Prolite"):
        self.codex_rows = list(rows)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Session", 10.0), window("Weekly", 44.0)], plan=plan, identity=identity)
        return self.row(self.get(), "openai-codex")

    def test_codex_account_email_from_profile_claim(self):
        # the real decoder over a real-shaped token: the claim of the row whose own principal is the one Hermes read
        row = self.read([codex_account("c1", PRINCIPAL, email=EMAIL), codex_account("c2", OTHER, email="other@example.test")])
        first = row["accounts"][0]
        self.assertEqual((first["email"], first["active"], first["state"], first["plan"]), (EMAIL, True, "ok", "Prolite"))
        self.assertEqual([(w["id"], w["used_percent"]) for w in first["windows"]], [("session", 10.0), ("week", 44.0)])

    def test_codex_id_is_hash_not_principal(self):
        row = self.read([codex_account("c1", PRINCIPAL, email=EMAIL)])
        aid = row["accounts"][0]["id"]
        self.assertEqual(aid, "codex:" + sha16(PRINCIPAL))
        self.assertRegex(aid, r"^codex:[0-9a-f]{16}$")
        text = json.dumps(row["accounts"])
        for secret in (ACCT, USER, PRINCIPAL):
            self.assertNotIn(secret, text, "the OpenAI account and user ids never reach an account entry")
        self.assertNotEqual(aid, row["account_key"], "never account_key")

    def test_other_pool_rows_are_listed_unknown_not_read_with_label_and_last_status_login(self):
        row = self.read([codex_account("c1", PRINCIPAL, email=EMAIL, label="work"),
                         codex_account("c2", OTHER, label="device_code", inherited=True),
                         codex_account("c3", None, label="old", dead=True, status="dead", status_at=1_796_000_000.0, status_reason="invalid_grant")])
        read, second, dead = row["accounts"]
        self.assertEqual((read["label"], read["active"], read["state"]), ("work", True, "ok"))
        self.assertEqual((second["label"], second["email"], second["state"], second["windows"], second["inherited"], second["active"]), ("device_code", None, "unknown", [], True, False))
        self.assertEqual(second["reason"], "Not read: Hermes reads the numbers of the account in use only.")
        self.assertEqual((dead["state"], dead["login"]["state"], dead["login"]["code"], dead["login"]["command"]), ("unknown", "relogin", "invalid_grant", "hermes auth add openai-codex"))
        self.assertEqual(row["login"]["state"], "expiring", "D2: one of three logins is dead: never LOG IN")
        self.assertEqual(row["login"]["why"], "1 of 3 Codex accounts needs a new login")
        self.assertEqual(len({a["id"] for a in row["accounts"]}), 3)
        self.assertEqual(self.usage_calls.count("openai-codex"), 1, "one fetcher call: numbers for the account in use only")

    def test_a_label_that_is_the_email_goes_out_as_email_only(self):
        row = self.read([codex_account("c1", PRINCIPAL, email=EMAIL, label=EMAIL)])
        self.assertEqual((row["accounts"][0]["email"], row["accounts"][0]["label"]), (EMAIL, None))

    def test_no_pool_row_still_gives_the_read_account_with_a_hashed_id(self):
        row = self.read([])
        self.assertEqual(len(row["accounts"]), 1)
        self.assertEqual((row["accounts"][0]["id"], row["accounts"][0]["email"]), ("codex:" + sha16(PRINCIPAL), None))

    def test_a_row_list_that_raises_keeps_the_numbers_and_leaks_nothing(self):
        def boom():
            raise RuntimeError("auth broke " + TOKEN)
        self.quota._codex_accounts = boom
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        response = self.get()
        row = self.row(response, "openai-codex")
        self.assertEqual((row["state"], row["windows"][0]["used_percent"], len(row["accounts"])), ("ok", 5.0, 1))
        self.assertNotIn(TOKEN, response.text)

    def test_not_connected_has_no_accounts_and_a_failed_read_keeps_the_rows_off_the_answer(self):
        self.codex_rows = [codex_account("c1", PRINCIPAL)]
        self.usage["openai-codex"] = None
        self.assertEqual(self.row(self.get(), "openai-codex")["accounts"], [])

    def test_a_reason_is_one_sentence_with_one_full_stop(self):
        row = self.read([codex_account("c1", PRINCIPAL), codex_account("c2", OTHER)])
        for account in row["accounts"]:
            if account["reason"]:
                self.assertTrue(account["reason"].endswith(".") and not account["reason"].endswith(".."), account["reason"])
                self.assertEqual(account["reason"].count("."), 1)


class CodexDefaultReaderTest(HomesCase):
    """``_default_codex_accounts`` on a temp home: the real decoder and the real stock pool read."""

    def setUp(self):
        super().setUp()
        self.quota._codex_accounts = self.quota._default_codex_accounts

    def test_the_default_reader_decodes_the_principal_and_email_and_keeps_no_token(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c1", codex_token(), label="device_code", last_status="ok")]}})
        self.use(self.root)
        rows = self.quota._default_codex_accounts()
        self.assertEqual([(r["principal"], r["email"], r["label"], r["inherited"]) for r in rows], [(PRINCIPAL, EMAIL, "device_code", False)])
        self.assertNotIn("token", json.dumps(rows))
        self.assertNotIn(ACCT, json.dumps([{k: v for k, v in r.items() if k != "principal"} for r in rows]))

    def test_a_token_with_no_profile_claim_has_no_email_and_a_non_email_claim_is_dropped(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c1", codex_token(email=None)), pool_row("c2", codex_token(user="u2", email="not an email"))]}})
        self.use(self.root)
        self.assertEqual([r["email"] for r in self.quota._default_codex_accounts()], [None, None])

    def test_an_opaque_or_malformed_token_is_a_row_with_no_principal(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c1", "opaque"), pool_row("c2", "a.b.c"), pool_row("c3", "x" * 20000)]}})
        self.use(self.root)
        self.assertEqual([(r["principal"], r["email"]) for r in self.quota._default_codex_accounts()], [(None, None)] * 3)


class SuperGrokAccountsTest(QuotaCase):
    def billing(self, answer=None):
        self.net.routes[GROK_URL] = answer if answer is not None else json_response(GROK_BILLING)

    def test_supergrok_reads_each_row_with_its_token_no_resolver(self):
        seen = []

        def answer(request):
            seen.append(request.headers["authorization"])
            return json_response({"config": {"creditUsagePercent": 10.0 * len(seen), "billingPeriodEnd": "2026-12-24T00:00:00Z"}})
        self.billing(answer)
        self.xai_rows = [xai_account("a", "tok-A", label="xai-oauth-oauth-1"), xai_account("b", "tok-B", label="device_code")]
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual(seen, ["Bearer tok-A", "Bearer tok-B"])
        self.assertEqual([(a["state"], a["windows"][0]["used_percent"], a["label"], a["email"], a["active"]) for a in row["accounts"]],
                         [("ok", 10.0, "xai-oauth-oauth-1", None, True), ("ok", 20.0, "device_code", None, False)])
        self.assertEqual((row["state"], row["windows"][0]["used_percent"], row["source"]), ("ok", 10.0, "grok-billing"), "the row is the active account (D2)")

    def test_a_label_that_is_not_an_email_goes_out_as_label_with_email_null(self):
        self.billing()
        self.xai_rows = [xai_account("a", TOKEN, label="device_code")]
        (account,) = self.row(self.get(), "xai-oauth")["accounts"]
        self.assertEqual((account["label"], account["email"]), ("device_code", None))

    def test_supergrok_email_only_when_sub_matches(self):
        self.billing()
        self.xai_rows = [xai_account("a", TOKEN, sub="sub-1", email=EMAIL), xai_account("b", "tok-B", sub="sub-2", email=None)]
        first, second = self.row(self.get(), "xai-oauth")["accounts"]
        self.assertEqual((first["email"], second["email"]), (EMAIL, None))
        self.assertEqual((first["id"], second["id"]), ("xai:" + sha16("sub-1"), "xai:" + sha16("sub-2")), "D1: the sub, hashed")


class SuperGrokDefaultReaderTest(HomesCase):
    """The real ``_default_xai_accounts`` over stock's real ``read_credential_pool``: the sub-match rule and the inherited rows (0 own, 2 root)."""

    def setUp(self):
        super().setUp()
        self.quota._xai_accounts = self.quota._default_xai_accounts
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.roots = [pool_row("r1", xai_token("sub-1"), label="xai-oauth-oauth-1", priority=0), pool_row("r2", xai_token("sub-2"), label="device_code", priority=1)]

    def test_supergrok_inherited_two_rows_listed_on_named_profile(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}})
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)
        before = pathlib.Path(self.root, "auth.json").read_bytes(), pathlib.Path(self.profile, "auth.json").read_bytes()
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual([(a["label"], a["inherited"], a["state"], a["email"]) for a in row["accounts"]],
                         [("xai-oauth-oauth-1", True, "ok", None), ("device_code", True, "ok", None)])
        self.assertEqual([r.headers["authorization"] for r in self.net.calls(GROK_URL)], [f"Bearer {xai_token('sub-1')}", f"Bearer {xai_token('sub-2')}"],
                         "one billing GET per row, each with its own token")
        self.assertEqual(before, (pathlib.Path(self.root, "auth.json").read_bytes(), pathlib.Path(self.profile, "auth.json").read_bytes()), "no auth.json was written")
        self.assertEqual((row["state"], row["connected"]), ("ok", True), "0.8.2 said not_connected here")

    def test_a_profile_with_its_own_rows_does_not_mark_them_inherited(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}})
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [pool_row("p1", xai_token("sub-9"), label="mine")]}})
        self.use(self.profile)
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual([(a["label"], a["inherited"]) for a in row["accounts"]], [("mine", False)])
        self.assertEqual(len(self.net.calls(GROK_URL)), 1)

    def test_an_api_key_row_and_a_blank_token_are_not_a_subscription_login(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [pool_row("k", "xai-key", auth_type="api_key"), pool_row("e", "")]}})
        self.use(self.root)
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.assertEqual(self.net.requests, [])

    def test_email_comes_from_the_id_token_of_the_state_only_when_its_sub_is_the_rows(self):
        id_ok, id_other = jwt(sub="sub-1", email=EMAIL), jwt(sub="someone-else", email="stranger@example.test")
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [dict(self.roots[0], id_token=id_other), self.roots[1]]},
                               "providers": {"xai-oauth": {"tokens": {"id_token": id_ok}}}})
        self.use(self.root)
        first, second = self.quota._default_xai_accounts()
        self.assertEqual((first["email"], second["email"]), (EMAIL, None), "the row's own id_token has another sub: the state's matching one is used; row 2's sub matches none")

    def test_a_sub_mismatch_everywhere_is_no_email(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [dict(self.roots[0], id_token=jwt(sub="x", email=EMAIL))]}})
        self.use(self.root)
        self.assertEqual([r["email"] for r in self.quota._default_xai_accounts()], [None])

    def test_a_dead_row_is_listed_unread_and_the_other_is_read(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [dict(self.roots[0], last_status="dead", last_status_at=1_796_000_000.0, last_error_reason="refresh_failed"), self.roots[1]]}})
        self.use(self.root)
        row = self.row(self.get(), "xai-oauth")
        dead, live = row["accounts"][1], row["accounts"][0]
        self.assertEqual((live["state"], live["label"], dead["state"], dead["login"]["state"], dead["login"]["code"]), ("ok", "device_code", "unknown", "relogin", "refresh_failed"))
        self.assertEqual((row["login"]["state"], row["login"]["why"]), ("expiring", "1 of 2 SuperGrok accounts needs a new login"))
        self.assertEqual(len(self.net.calls(GROK_URL)), 1, "no request for the dead row")

    def test_every_row_dead_is_relogin_and_not_connected_with_the_rows_listed(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [dict(r, last_status="dead") for r in self.roots]}})
        self.use(self.root)
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual((row["state"], row["login"]["state"], len(row["accounts"])), ("not_connected", "relogin", 2))
        self.assertEqual(self.net.requests, [])


class SuperGrokFailureTest(QuotaCase):
    def setUp(self):
        super().setUp()
        self.xai_rows = [xai_account("a", "tok-A", label="one"), xai_account("b", "tok-B", label="two")]

    def route(self, per_token):
        def answer(request):
            result = per_token[request.headers["authorization"].split()[1]]
            return result if not callable(result) else result(request)
        self.net.routes[GROK_URL] = answer

    def test_a_401_on_one_row_is_not_read_for_that_account_only(self):
        self.route({"tok-A": httpx.Response(401, text="UPSTREAM-BODY-SECRET-TEXT"), "tok-B": json_response(GROK_BILLING)})
        response = self.get()
        row = self.row(response, "xai-oauth")
        first, second = row["accounts"]
        self.assertEqual((first["state"], first["reason"], first["login"]["state"]), ("unknown", self.quota.WHY_RENEWS + ".", "unknown"))
        self.assertEqual((second["state"], second["login"]["state"]), ("ok", "ok"))
        self.assertEqual((row["state"], row["login"]["state"]), ("ok", "ok"))
        self.assertNotIn("UPSTREAM-BODY-SECRET-TEXT", response.text)

    def test_a_failed_row_after_a_good_read_is_stale_with_its_own_numbers(self):
        self.route({"tok-A": json_response({"config": {"creditUsagePercent": 40.0}}), "tok-B": json_response({"config": {"creditUsagePercent": 7.0}})})
        self.get()
        self.clock.advance(301)
        self.route({"tok-A": httpx.Response(500, text=""), "tok-B": json_response({"config": {"creditUsagePercent": 8.0}})})
        first, second = self.row(self.get(), "xai-oauth")["accounts"]
        self.assertEqual((first["state"], first["windows"][0]["used_percent"], first["reason"]), ("stale", 40.0, "SuperGrok usage not readable: HTTP 500 Internal Server Error."))
        self.assertEqual((second["state"], second["windows"][0]["used_percent"]), ("ok", 8.0))

    def test_stale_keeps_numbers_and_never_the_old_login_verdict(self):  # A1's rule: a 403 now is not an "ok" from before
        self.route({"tok-A": json_response({"config": {"creditUsagePercent": 40.0}}), "tok-B": json_response({"config": {"creditUsagePercent": 7.0}})})
        self.get()
        self.clock.advance(301)
        self.route({"tok-A": httpx.Response(403, text=""), "tok-B": httpx.Response(403, text="")})
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual([(a["state"], a["login"]["state"]) for a in row["accounts"]], [("stale", "unknown")] * 2)
        self.assertEqual(row["state"], "stale")

    def test_error_text_is_fixed_text(self):
        def boom(request):
            raise httpx.ConnectError("refused " + TOKEN)
        self.route({"tok-A": boom, "tok-B": boom})
        response = self.get()
        self.assertIn("ConnectError", self.row(response, "xai-oauth")["accounts"][0]["reason"])
        self.assertNotIn(TOKEN, response.text)
        self.assertNotIn("tok-A", response.text)

    def test_the_token_is_in_no_answer_cache_entry_or_account(self):
        self.route({"tok-A": json_response(GROK_BILLING), "tok-B": json_response(GROK_BILLING)})
        response = self.get()
        self.assertNotIn("tok-A", response.text)
        for entry in self.quota._entries.values():
            self.assertNotIn("tok-A", repr([getattr(entry, name, None) for name in type(entry).__slots__]))
        self.assertNotIn("tok-A", repr(self.quota._row_cache))

    def test_more_than_16_rows_are_cut_at_16(self):
        self.xai_rows = [xai_account(f"r{i:02d}", f"tok-{i}", sub=f"s{i}") for i in range(20)]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.assertEqual(len(self.row(self.get(), "xai-oauth")["accounts"]), 16)
        self.assertEqual(len(self.net.calls(GROK_URL)), 16)

    def test_a_cooling_row_is_not_the_active_one(self):
        self.xai_rows = [xai_account("a", "tok-A", status="exhausted", reset_at=self.clock.now + 600), xai_account("b", "tok-B")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        first, second = self.row(self.get(), "xai-oauth")["accounts"]
        self.assertEqual([a["active"] for a in (first, second)], [True, False])
        self.assertEqual(first["id"], "xai:" + sha16("row\nb"), "the active account is listed first")


class NoRefreshNoWriteSpyTest(QuotaCase):
    """Hard rule: no resolver, no ``load_pool``, no ``select``, no refresh, no save on any /quota path that is read through the files and the fetcher: every one of
    them raises if it is reached. Codex (0.9.0, t_8025e9d2) is read through stock's REAL ``fetch_account_usage`` in ``test_real_stock_codex_fetcher_*`` (with
    the module that CALLS the resolver trapped as well: stock binds the name at import); the other tests stub the fetcher, which proves nothing about stock's own
    resolver. Claude's per-login read passes its key explicitly (A1) and is covered by the stubbed tests only."""

    TRAPPED = (("hermes_cli.auth_xai", ("resolve_xai_http_credentials", "refresh_xai_oauth_pure", "refresh_xai_oauth", "_save_xai_oauth_tokens")),
               ("agent.credential_pool", ("load_pool",)),
               # stock binds these names at import (agent/account_usage.py :15), so the module that CALLS them is trapped too, not only the one that defines them
               ("agent.account_usage", ("resolve_codex_runtime_credentials", "load_pool")),
               ("hermes_cli.auth_codex", ("resolve_codex_runtime_credentials", "_refresh_codex_auth_tokens", "refresh_codex_oauth_pure")),
               ("hermes_cli.auth", ("load_pool", "save_auth_store", "_save_auth_store", "_save_provider_state", "resolve_codex_runtime_credentials", "refresh_codex_oauth_pure",
                                    "_refresh_codex_auth_tokens", "resolve_anthropic_token")))

    def arm(self):
        called, armed = [], 0

        def trap(name):
            def hit(*args, **kwargs):
                called.append(name)
                raise AssertionError(f"{name} must never be called by /quota")
            return hit
        for module_name, names in self.TRAPPED:
            try:
                module = __import__(module_name, fromlist=["x"])
            except Exception:  # noqa: BLE001 - this Hermes has no such module
                continue
            for name in names:
                if hasattr(module, name):
                    old = getattr(module, name)
                    setattr(module, name, trap(f"{module_name}.{name}"))
                    self.addCleanup(setattr, module, name, old)
                    armed += 1
        try:
            from agent.credential_pool import CredentialPool
            for name in [n for n in dir(CredentialPool) if n == "select" or n.startswith("refresh") or n.startswith("try_refresh") or n in ("_persist", "mark_exhausted_and_rotate")]:
                old = getattr(CredentialPool, name)
                setattr(CredentialPool, name, trap(f"CredentialPool.{name}"))
                self.addCleanup(setattr, CredentialPool, name, old)
                armed += 1
        except Exception:  # noqa: BLE001
            pass
        return called, armed

    def test_the_spy_has_something_to_catch(self):
        called, armed = self.arm()
        self.assertGreater(armed, 3, "the stock resolvers must be present in the tree under test, or the spy proves nothing")
        from hermes_cli.auth_xai import resolve_xai_http_credentials
        with self.assertRaises(AssertionError):
            resolve_xai_http_credentials()
        self.assertEqual(called, ["hermes_cli.auth_xai.resolve_xai_http_credentials"])

    def test_every_quota_path_with_the_real_default_readers_calls_none_of_them(self):
        called, _armed = self.arm()
        home = tempfile.mkdtemp(prefix="hb-spy-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, home, True)
        root, profile = home, os.path.join(home, "profiles", "bot")
        write_auth(root, {"version": 1, "credential_pool": {"xai-oauth": [pool_row("r1", xai_token("s1")), pool_row("r2", xai_token("s2"), last_status="dead")],
                                                            "openai-codex": [pool_row("c1", codex_token()), pool_row("c2", codex_token(user="u2"), last_status="dead")],
                                                            "anthropic": [pool_row("a1", "sk-ant-x")]},
                          "providers": {"xai-oauth": {"tokens": {"access_token": "t", "id_token": jwt(sub="s1", email=EMAIL)}}, "openai-codex": {"tokens": {"access_token": codex_token()}}}})
        write_auth(profile, {"version": 1})
        saved = os.environ.get("HERMES_HOME")
        self.addCleanup(lambda: os.environ.__setitem__("HERMES_HOME", saved) if saved is not None else os.environ.pop("HERMES_HOME", None))
        os.environ["HERMES_HOME"] = profile
        for name in ("_xai_accounts", "_codex_accounts", "_claude_accounts", "_claude_owned", "_presence", "_pool_entries", "_auth_state"):
            setattr(self.quota, name, getattr(self.quota, "_default_" + {"_xai_accounts": "xai_accounts", "_codex_accounts": "codex_accounts", "_claude_accounts": "claude_accounts",
                                                                          "_claude_owned": "claude_owned", "_presence": "presence", "_pool_entries": "pool_entries",
                                                                          "_auth_state": "auth_state"}[name]))
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 5.0)])
        for refresh in (0, 1):
            self.clock.advance(400)
            response = self.get(refresh=refresh)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(called, [])
        self.assertEqual(len(self.net.calls(GROK_URL)), 2, "one GET for the live row per poll")

    def real_stock_codex(self, auth, answers):
        """A home with ``auth`` as its auth.json, every default reader, stock's REAL ``fetch_account_usage`` (no stub of the fetcher), httpx stubbed at the transport.
        Returns ``(called, requests, auth_path)``; ``answers`` maps a token to ``(status, body)``."""
        called, _armed = self.arm()
        home = tempfile.mkdtemp(prefix="hb-real-codex-", dir=os.environ.get("TMPDIR") or None)
        self.addCleanup(shutil.rmtree, home, True)
        write_auth(home, auth)
        saved = os.environ.get("HERMES_HOME")
        self.addCleanup(lambda: os.environ.__setitem__("HERMES_HOME", saved) if saved is not None else os.environ.pop("HERMES_HOME", None))
        os.environ["HERMES_HOME"] = home
        for name in ("codex_accounts", "codex_credential", "usage_fetcher", "pool_entries", "auth_state", "presence", "xai_accounts", "claude_accounts", "claude_owned"):
            setattr(self.quota, "_" + name, getattr(self.quota, "_default_" + name, getattr(self.quota, "_" + name, None)))  # an older quota.py has no ``_default_codex_credential``: it runs as it is
        requests = []

        def handler(request):
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            requests.append((str(request.url), token, request.method))
            status, body = answers.get(token, (401, {}))
            return httpx.Response(status, json=body, request=request)
        old_init = httpx.Client.__init__
        httpx.Client.__init__ = lambda client, *a, **k: old_init(client, *a, **{**k, "transport": httpx.MockTransport(handler)})
        self.addCleanup(setattr, httpx.Client, "__init__", old_init)
        return called, requests, os.path.join(home, "auth.json")

    def test_real_stock_codex_fetcher_gets_the_rows_own_token_and_calls_no_resolver(self):
        token = codex_token()
        auth = {"version": 1, "providers": {"openai-codex": {"tokens": {"access_token": token, "refresh_token": "rt-secret"}}}}
        called, requests, path = self.real_stock_codex(auth, {token: (200, CODEX_USAGE)})
        before = pathlib.Path(path).read_bytes()
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], [(w["id"], w["used_percent"]) for w in row["windows"]]), ("ok", [("session", 10.0), ("week", 44.0)]))
        self.assertEqual(called, [], "stock's resolver, load_pool, select and every refresh were never reached")
        self.assertEqual(pathlib.Path(path).read_bytes(), before, "auth.json byte-identical")
        self.assertEqual(requests, [("https://chatgpt.com/backend-api/wham/usage", token, "GET")], "exactly one GET, carrying that row's token")

    def test_real_stock_codex_fetcher_on_a_401_makes_no_second_call_and_no_refresh(self):
        token = codex_token()
        auth = {"version": 1, "providers": {"openai-codex": {"tokens": {"access_token": token, "refresh_token": "rt-secret"}}}}
        called, requests, path = self.real_stock_codex(auth, {token: (401, {})})
        before = pathlib.Path(path).read_bytes()
        response = self.get()
        row = self.row(response, "openai-codex")
        self.assertEqual(called, [], "stock's forced refresh on a 401 is never reached (read_only)")
        self.assertEqual(len(requests), 1, "no retry with a refreshed token")
        self.assertEqual((row["state"], row["login"]["state"], row["accounts"][0]["reason"]), ("unknown", "unknown", "Not read: its sign-in renews when Hermes next uses it."))
        self.assertEqual(pathlib.Path(path).read_bytes(), before)
        self.assertNotIn(token, response.text)
        self.assertNotIn("rt-secret", response.text)

    def test_real_stock_codex_fetcher_reads_a_pool_only_login_with_its_own_host(self):
        token = codex_token()
        auth = {"version": 1, "credential_pool": {"openai-codex": [pool_row("g1", token, base_url="https://gw.example.test/v1")]}}
        called, requests, path = self.real_stock_codex(auth, {token: (200, CODEX_USAGE)})
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], called), ("ok", []))
        self.assertEqual([(url, tok) for url, tok, _m in requests], [("https://gw.example.test/v1/api/codex/usage", token)], "a gateway key goes to its own host, never chatgpt.com")

    def test_every_quota_path_with_stubbed_lists_calls_none_of_them(self):
        called, _armed = self.arm()
        self.xai_rows = [xai_account("a", "tok-A"), xai_account("b", "tok-B", dead=True, status="dead")]
        self.codex_rows = [codex_account("c1", PRINCIPAL, email=EMAIL), codex_account("c2", OTHER)]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        for step in (0, 400, 400):  # a good read, a stale one (500), a recovery
            self.clock.advance(step)
            self.net.routes[GROK_URL] = httpx.Response(500, text="") if step == 400 and self.clock.now % 2 else json_response(GROK_BILLING)
            self.assertEqual(self.get(refresh=1).status_code, 200)
        self.assertEqual(called, [])
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}  # a TeamClaude route
        self.net.routes[TC_URL] = json_response({"accounts": [], "aggregate": {"weeklyShared": {"utilization": 0.1, "nextResetAt": 1797498000160}}})
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": []})
        self.clock.advance(400)
        self.assertEqual(self.get(refresh=1).status_code, 200)
        self.assertEqual(called, [])


class FloorTest(QuotaCase):
    def test_refresh_x10_in_60_s_is_one_upstream_call_per_origin(self):
        """2 SuperGrok rows, 2 Codex rows: ``refresh=1`` x10 in 60 s makes 1 billing GET per SuperGrok row and 1 Codex fetch (one upstream read per origin)."""
        self.xai_rows = [xai_account("a", "tok-A"), xai_account("b", "tok-B")]
        self.codex_rows = [codex_account("c1", PRINCIPAL), codex_account("c2", OTHER)]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual([r.headers["authorization"] for r in self.net.calls(GROK_URL)], ["Bearer tok-A", "Bearer tok-B"], "one GET per SuperGrok row for the whole minute")
        self.assertEqual(self.usage_calls.count("openai-codex"), 1)
        self.clock.advance(301)
        self.get(refresh=1)
        self.assertEqual((len(self.net.calls(GROK_URL)), self.usage_calls.count("openai-codex")), (4, 2), "after the floor, one more of each")

    def test_litellm_is_in_the_same_floor_one_request_per_origin_across_every_provider_in_one_quota(self):  # A5: the floor of A2, with the LiteLLM key added
        key, info_url = "sk-LITELLM-FLOOR-KEY", "https://llm.example.com/key/info"
        self.addCleanup(setattr, self.quota, "_env_value", self.quota._env_value)
        self.quota._env_value = lambda name: key if name == "LITELLM_API_KEY" else ""
        self.model_cfg = {"providers": {"gw": {"base_url": "https://llm.example.com/v1", "api_key": "${LITELLM_API_KEY}"}}}
        self.net.routes[info_url] = json_response({"key": key, "info": {"spend": 1.0, "status": "active"}})
        self.xai_rows = [xai_account("a", "tok-A"), xai_account("b", "tok-B")]
        self.codex_rows = [codex_account("c1", PRINCIPAL), codex_account("c2", OTHER)]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        for _ in range(10):
            body = self.get(refresh=1).json()
            self.clock.advance(6)
        self.assertEqual([p["id"] for p in body["providers"]], ["anthropic", "xai-oauth", "openai-codex", "litellm"])
        self.assertEqual((len(self.net.calls(GROK_URL)), self.usage_calls.count("openai-codex"), len(self.net.calls(info_url))), (2, 1, 1),
                         "one read per SuperGrok row, one Codex fetch, one LiteLLM key/info for the whole minute")
        self.clock.advance(301)
        self.get(refresh=1)
        self.assertEqual((len(self.net.calls(GROK_URL)), self.usage_calls.count("openai-codex"), len(self.net.calls(info_url))), (4, 2, 2), "after the floor, one more of each")

    def test_a_not_connected_row_with_a_login_that_appears_is_read_inside_the_floor(self):
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.clock.advance(10)
        self.xai_rows = [xai_account("a", "tok-A")]
        self.present["xai-oauth"] = {"pool": True}
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.assertEqual(self.row(self.get(refresh=1), "xai-oauth")["state"], "ok")


class D2Test(QuotaCase):
    def test_d2_counts_fresh_verdicts_only_for_supergrok(self):
        self.xai_rows = [xai_account("a", "tok-A", dead=True, status="dead"), xai_account("b", "tok-B")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.get()
        self.clock.advance(301)
        self.net.routes[GROK_URL] = httpx.Response(500, text="")  # the live one now fails: stale / unknown, neither dead nor alive
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual([(a["state"], a["login"]["state"]) for a in row["accounts"]], [("stale", "ok"), ("unknown", "relogin")])  # a 500 is no login verdict: A1's rule keeps "ok" of the read that answered
        self.assertEqual(row["login"]["state"], "expiring", "one of two is dead: expiring, not LOG IN")


MARKER = {"tokens": {}, "last_auth_error": {"code": "invalid_grant", "relogin_required": True, "at": "2026-12-14T10:00:00Z"}}  # what stock leaves when a refresh was refused


class MarkerNextToLiveRowsTest(HomesCase):
    """A2 round 2 (QA NO-GO @ e2da0c7, D2): stock's quarantine marker is a hint, never a verdict that beats a fresh ``ok`` read. These also restore 0.8.1's F1 / OwnHome
    guards (their ``test_quota_own_login.py`` classes ``XaiTokenlessBlockTest`` and ``OwnHomeLoginHealthTest`` went with the resolver) against the new code."""

    def setUp(self):
        super().setUp()
        self.quota._xai_accounts = self.quota._default_xai_accounts
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.roots = [pool_row("r1", xai_token("sub-1"), label="xai-oauth-oauth-1", priority=0), pool_row("r2", xai_token("sub-2"), label="device_code", priority=1)]

    def login(self, home, **params):
        self.use(home)
        self.quota.reset()
        return self.row(self.get(**params), "xai-oauth")

    def test_the_marker_next_to_two_live_inherited_rows_is_ok_and_the_accounts_are_ok(self):  # red on e2da0c7: login relogin "Refresh was refused"
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}, "providers": {"xai-oauth": MARKER}})
        write_auth(self.profile, {"version": 1})
        row = self.login(self.profile)
        self.assertEqual([(a["state"], a["login"]["state"], a["inherited"]) for a in row["accounts"]], [("ok", "ok", True)] * 2)
        self.assertEqual((row["state"], row["login"]["state"]), ("ok", "ok"))

    def test_the_marker_in_the_bots_own_auth_json_next_to_two_live_rows_is_ok(self):  # red on e2da0c7
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": MARKER}})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"], [a["state"] for a in row["accounts"]]), ("ok", "ok", ["ok", "ok"]))

    def test_the_marker_with_one_dead_row_and_one_ok_is_expiring(self):
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": MARKER},
                               "credential_pool": {"xai-oauth": [dict(self.roots[0], last_status="dead", last_error_reason="refresh_failed"), self.roots[1]]}})
        row = self.login(self.root)
        self.assertEqual((row["login"]["state"], row["login"]["why"]), ("expiring", "1 of 2 SuperGrok accounts needs a new login"))
        self.assertEqual(sorted(a["state"] for a in row["accounts"]), ["ok", "unknown"])

    def test_the_marker_with_no_row_at_all_is_a_relogin_hint_and_not_connected(self):  # F1: the 0.8.1 own-home block; the login is the marker's, the numbers are none
        write_auth(self.root, {"version": 1})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": MARKER}})
        row = self.login(self.profile, refresh=1)
        self.assertEqual((row["state"], row["connected"], row["windows"], row.get("accounts") or []), ("not_connected", False, [], []))
        self.assertEqual((row["login"]["state"], row["login"]["code"]), ("relogin", "invalid_grant"))
        self.assertEqual(self.net.requests, [])

    def test_the_marker_with_an_empty_pool_list_is_the_same(self):  # F1: an empty own list next to the block
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": MARKER}, "credential_pool": {"xai-oauth": []}})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"], self.net.requests), ("not_connected", "relogin", []))

    def test_the_marker_with_a_token_put_back_by_a_new_login_reads(self):  # F1: a marker next to a token is stale
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": TOKEN}, "last_auth_error": MARKER["last_auth_error"]}},
                                  "credential_pool": {"xai-oauth": [pool_row("p1", xai_token("sub-9"), label="mine")]}})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"]), ("ok", "ok"))

    def test_the_marker_with_every_row_failing_is_not_ok(self):  # the override needs a FRESH ok: a failing read keeps the marker's relogin
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}, "providers": {"xai-oauth": MARKER}})
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        row = self.login(self.root)
        self.assertEqual([a["state"] for a in row["accounts"]], ["unknown", "unknown"])
        self.assertNotEqual(row["login"]["state"], "ok", "no account answered: the marker's hint stands")

    def test_a_provider_state_token_with_no_pool_row_is_read_as_one_own_account(self):  # 0.8.1 "own provider state still reads" (QA r2 L2): red on dce5203 (not_connected, no GET)
        state_jwt = xai_token("sub-state")
        write_auth(self.root, {"version": 1})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": state_jwt, "id_token": jwt(sub="sub-state", email=EMAIL)}}}})
        before = pathlib.Path(self.profile, "auth.json").read_bytes()
        row = self.login(self.profile)
        (account,) = row["accounts"]
        self.assertEqual((row["state"], row["connected"], row["windows"][0]["used_percent"], row["login"]["state"]), ("ok", True, GROK_BILLING["config"]["creditUsagePercent"], "ok"))
        self.assertEqual((account["state"], account["inherited"], account["active"], account["email"], account["id"]), ("ok", False, True, EMAIL, "xai:" + sha16("sub-state")))
        self.assertEqual([r.headers["authorization"] for r in self.net.calls(GROK_URL)], [f"Bearer {state_jwt}"], "exactly one billing GET, with the state's own token")
        self.assertNotIn(state_jwt, json.dumps(row))
        self.assertEqual(pathlib.Path(self.profile, "auth.json").read_bytes(), before, "no write")
        self.clock.advance(6)
        self.assertEqual(self.row(self.get(refresh=1), "xai-oauth")["accounts"][0]["id"], account["id"], "the id is stable across polls")
        self.assertEqual(len(self.net.calls(GROK_URL)), 1, "the floor holds for it too")

    def test_a_state_token_without_a_jwt_sub_gets_a_stable_hashed_id_never_the_token(self):
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": "opaque-state-token"}}}})
        row = self.login(self.profile)
        (account,) = row["accounts"]
        self.assertEqual((account["state"], account["email"]), ("ok", None))
        self.assertRegex(account["id"], r"^xai:[0-9a-f]{16}$")
        self.assertNotIn("opaque-state-token", json.dumps(row))

    def test_the_state_token_equal_to_a_pool_row_is_listed_once(self):  # round 3: the same login in state and pool is one account
        shared = self.roots[0]["access_token"]
        write_auth(self.root, {"version": 1})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": shared}}}, "credential_pool": {"xai-oauth": [self.roots[0]]}})
        row = self.login(self.profile)
        self.assertEqual(len(row["accounts"]), 1)
        self.assertEqual(len(self.net.calls(GROK_URL)), 1)

    def test_the_state_token_next_to_inherited_rows_with_the_same_login_is_listed_once(self):  # the same sub as a root row: not twice
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": xai_token("sub-1")}}}})
        self.assertEqual(len(self.login(self.profile)["accounts"]), 2)
        self.assertEqual(len(self.net.calls(GROK_URL)), 2)

    def test_the_state_token_next_to_a_different_inherited_row_is_a_second_account(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": [self.roots[0]]}})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": xai_token("sub-state")}}}})
        accounts = self.login(self.profile)["accounts"]
        self.assertEqual(sorted(a["inherited"] for a in accounts), [False, True])
        self.assertEqual(len(self.net.calls(GROK_URL)), 2)

    def test_a_state_token_in_the_root_is_not_borrowed_by_a_bot_without_one(self):  # own state only: the root's token is the root's login
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": xai_token("sub-root")}}}})
        write_auth(self.profile, {"version": 1})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row.get("accounts") or [], self.net.requests), ("not_connected", [], []))

    def test_a_state_token_beats_the_roots_marker(self):  # round 3: the state token's fresh ok wins over the root's quarantine marker
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": MARKER}})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": xai_token("sub-state")}}}})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"], [a["state"] for a in row["accounts"]]), ("ok", "ok", ["ok"]))

    def test_a_state_token_that_fails_next_to_the_marker_keeps_the_marker(self):  # the override needs a fresh ok
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": MARKER}})
        write_auth(self.profile, {"version": 1, "providers": {"xai-oauth": {"tokens": {"access_token": xai_token("sub-state")}}}})
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        row = self.login(self.profile)
        self.assertEqual([a["state"] for a in row["accounts"]], ["unknown"])
        self.assertNotEqual(row["login"]["state"], "ok")

    def test_a_not_connected_row_whose_presence_was_already_there_does_not_reopen_the_floor(self):  # 0.8.1 M1: 10 polls in 60 s read the login list once
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)
        calls = []
        self.quota._presence = lambda pid: {"pool": True}  # present at every read, never absent -> present
        self.quota._xai_accounts = lambda: calls.append(1) or []
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual(len(calls), 1)

    def test_the_root_itself_shows_its_own_dead_row(self):  # OwnHome: the root's dead row is the root's alert
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": MARKER},
                               "credential_pool": {"xai-oauth": [dict(r, last_status="dead", last_status_at=1.0e9, last_error_reason="refresh_failed") for r in self.roots]}})
        self.assertEqual(self.login(self.root)["login"]["state"], "relogin")

    def test_the_roots_marker_with_no_row_anywhere_is_what_the_bot_inherits(self):  # D12 changes OwnHome: stock falls back to the root's state, so the root's alert is the bot's (0.8.1: unknown)
        write_auth(self.root, {"version": 1, "providers": {"xai-oauth": MARKER}})
        write_auth(self.profile, {"version": 1})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"], row.get("accounts") or []), ("not_connected", "relogin", []))

    def test_a_bot_with_no_xai_login_anywhere_does_not_show_the_roots_alert(self):  # OwnHome: nothing inherited, no marker of its own: unknown
        write_auth(self.root, {"version": 1})
        write_auth(self.profile, {"version": 1})
        row = self.login(self.profile)
        self.assertEqual((row["state"], row["login"]["state"]), ("not_connected", "unknown"))

    def test_a_broken_or_odd_auth_json_is_no_login_and_no_request(self):  # M2: odd files are no login, no call
        for text in ("{ not json", "[]", "null", json.dumps({"credential_pool": {"xai-oauth": "x"}, "providers": {"xai-oauth": []}}),
                     json.dumps({"credential_pool": {"xai-oauth": []}, "providers": {"xai-oauth": {}}})):
            for home in (self.root, self.profile):
                with open(os.path.join(home, "auth.json"), "w") as handle:
                    handle.write(text)
            self.assertEqual(self.login(self.profile)["state"], "not_connected", text)
        self.assertEqual(self.net.requests, [])

    def test_the_root_with_its_own_grant_reads_and_auth_json_stays_byte_identical(self):  # M2: the own read writes nothing
        write_auth(self.root, {"version": 1, "credential_pool": {"xai-oauth": self.roots}})
        before = pathlib.Path(self.root, "auth.json").read_bytes()
        self.assertEqual(self.login(self.root)["state"], "ok")
        self.assertEqual(pathlib.Path(self.root, "auth.json").read_bytes(), before)


class MarkerNextToLiveCodexTest(QuotaCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, self.quota, "_auth_state", self.quota._auth_state)  # QuotaCase does not restore this seam
        self.quota._auth_state = lambda pid: dict(MARKER) if pid == "openai-codex" else None

    def read(self, rows):
        self.codex_rows = rows
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 5.0)], identity=IDENTITY)
        return self.row(self.get(refresh=1), "openai-codex")

    def test_the_marker_next_to_a_live_read_codex_account_is_ok(self):  # red on e2da0c7
        row = self.read([codex_account("c1", PRINCIPAL), codex_account("c2", OTHER)])
        self.assertEqual((row["accounts"][0]["state"], row["accounts"][0]["login"]["state"], row["login"]["state"]), ("ok", "ok", "ok"))

    def test_the_marker_with_no_codex_account_is_a_relogin_hint(self):
        self.usage["openai-codex"] = None
        self.codex_rows = []
        row = self.row(self.get(refresh=1), "openai-codex")
        self.assertEqual((row["state"], row["login"]["state"]), ("not_connected", "relogin"))


if __name__ == "__main__":
    unittest.main()
