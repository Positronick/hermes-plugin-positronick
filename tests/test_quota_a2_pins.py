"""Pins for seven behaviours of the A2 quota readers that QA's mutation runs (t_f4260782, rounds 1-3) found unpinned: each of these mutants of ``quota.py``
kept the 268 quota tests green. The behaviour is right today; these tests make it a rule. They reuse the helpers of ``test_quota_xai_codex.py``.

1. SuperGrok: the state token is listed once when a listed row has the same ``sub`` but ANOTHER token (dedupe by ``sub``).
2. SuperGrok: ... when a listed row has the same token and no readable ``sub`` (dedupe by token).
3. SuperGrok: a bot with its own pool rows never gets its state token as a second account (own pool rows win).
4. SuperGrok: the state's id_token email counts only when its ``sub`` is the access token's (D3, state path).
5. SuperGrok presence: a dead row is no presence, so it does not reopen the 300 s floor of a ``not_connected`` row.
6. Codex: ``inherited`` is true for a row read from the default profile and false for the bot's own (real reader).
7. Codex: the email is the ``https://api.openai.com/profile`` claim only, never a top-level ``email`` claim.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_a2_pins.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import unittest

from test_quota import GROK_BILLING, GROK_URL, json_response  # noqa: E402
from test_quota_own_login import HomesCase, write_auth  # noqa: E402
from test_quota_xai_codex import EMAIL, PRINCIPAL, codex_token, jwt, pool_row, xai_token  # noqa: E402


def state_auth(access, id_token=None):
    """An auth.json store whose ONLY xai login is the provider state (no pool row)."""
    tokens = {"access_token": access}
    if id_token is not None:
        tokens["id_token"] = id_token
    return {"version": 1, "providers": {"xai-oauth": {"tokens": tokens}}}


class SuperGrokStateTokenPinsTest(HomesCase):
    """``_default_xai_accounts`` (the real reader over stock's real pool read) on a temp root plus a named profile."""

    def setUp(self):
        super().setUp()
        self.quota._xai_accounts = self.quota._default_xai_accounts
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.roots = [pool_row("r1", xai_token("sub-1"), label="xai-oauth-oauth-1", priority=0), pool_row("r2", xai_token("sub-2"), label="device_code", priority=1)]

    def accounts(self, root_store, profile_store):
        write_auth(self.root, root_store)
        write_auth(self.profile, profile_store)
        self.use(self.profile)
        return self.quota._default_xai_accounts()

    def test_1_the_state_token_with_the_sub_of_a_listed_row_and_another_token_is_listed_once(self):
        other_exp = jwt(sub="sub-1", exp=1_900_000_001)  # the same login, another token: only the ``sub`` can tell
        self.assertNotEqual(other_exp, self.roots[0]["access_token"])
        accounts = self.accounts({"version": 1, "credential_pool": {"xai-oauth": self.roots}}, state_auth(other_exp))
        self.assertEqual([a["key"] for a in accounts], ["r1", "r2"], "no @state account next to the row with the same sub")
        self.assertEqual([a["sub"] for a in accounts], ["sub-1", "sub-2"])

    def test_1b_the_control_a_state_token_with_a_new_sub_is_listed_first_as_an_own_account(self):  # the dedupe is not "never add"
        accounts = self.accounts({"version": 1, "credential_pool": {"xai-oauth": self.roots}}, state_auth(jwt(sub="sub-new", exp=1_900_000_001)))
        self.assertEqual([(a["key"], a["sub"], a["inherited"]) for a in accounts], [("@state", "sub-new", False), ("r1", "sub-1", True), ("r2", "sub-2", True)])

    def test_2_the_state_token_equal_to_a_listed_row_token_with_no_readable_sub_is_listed_once(self):
        opaque = "opaque-shared-token"  # not a JWT: no ``sub`` on either side, only the token can tell
        accounts = self.accounts({"version": 1, "credential_pool": {"xai-oauth": [pool_row("r1", opaque, label="opaque")]}}, state_auth(opaque))
        self.assertEqual([(a["key"], a["sub"]) for a in accounts], [("r1", None)], "one account, not the row and an @state copy of it")

    def test_2b_the_control_two_different_opaque_tokens_are_two_accounts(self):  # a missing sub never merges two logins
        accounts = self.accounts({"version": 1, "credential_pool": {"xai-oauth": [pool_row("r1", "opaque-a", label="a")]}}, state_auth("opaque-b"))
        self.assertEqual([a["key"] for a in accounts], ["@state", "r1"])

    def test_3_a_bot_with_its_own_pool_row_does_not_get_its_state_token_as_a_second_account(self):
        own = pool_row("p1", xai_token("sub-9"), label="mine")
        accounts = self.accounts({"version": 1, "credential_pool": {"xai-oauth": self.roots}}, dict(state_auth(xai_token("sub-state")), credential_pool={"xai-oauth": [own]}))
        self.assertEqual([(a["key"], a["inherited"]) for a in accounts], [("p1", False)], "own pool rows win: the state token (another login) is not added")
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual([a["label"] for a in row["accounts"]], ["mine"])
        self.assertEqual(len(self.net.calls(GROK_URL)), 1, "one billing GET: the state token is never sent")

    def test_4_a_state_id_token_with_another_sub_gives_no_email(self):
        access = xai_token("sub-state")
        accounts = self.accounts({"version": 1}, state_auth(access, id_token=jwt(sub="someone-else", email="stranger@example.test")))
        self.assertEqual([(a["key"], a["sub"], a["email"]) for a in accounts], [("@state", "sub-state", None)])
        self.assertNotIn("stranger@example.test", json.dumps(self.row(self.get(), "xai-oauth")))

    def test_4b_the_control_a_state_id_token_with_the_access_token_sub_gives_its_email(self):
        accounts = self.accounts({"version": 1}, state_auth(xai_token("sub-state"), id_token=jwt(sub="sub-state", email=EMAIL)))
        self.assertEqual([a["email"] for a in accounts], [EMAIL])


class DeadRowIsNoPresencePinTest(HomesCase):
    """5. ``_default_presence("xai-oauth")``: a dead row does not count. Observable: the ``not_connected`` row inside the 300 s floor is served from cache (still no
    accounts; a re-read would list the dead row) when the only login that appeared is a dead one, and is read again when a live one appeared."""

    def setUp(self):
        super().setUp()
        self.quota._xai_accounts = self.quota._default_xai_accounts
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)

    def test_a_dead_row_that_appears_does_not_reopen_the_floor_of_a_not_connected_row(self):
        first = self.row(self.get(), "xai-oauth")
        self.assertEqual((first["state"], first.get("accounts") or []), ("not_connected", []))
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [pool_row("d1", xai_token("sub-d"), label="old", last_status="dead", last_error_reason="refresh_failed")]}})
        self.clock.advance(10)
        second = self.row(self.get(refresh=1), "xai-oauth")
        self.assertEqual((second["state"], second.get("accounts") or []), ("not_connected", []), "served from the floor: a re-read would list the dead row as an account")
        self.assertEqual(self.net.requests, [])
        self.assertEqual(self.quota._default_presence("xai-oauth"), {"pool": False}, "the real presence check: a dead row is no credential")

    def test_the_control_a_live_row_that_appears_does_reopen_the_floor(self):
        first = self.row(self.get(), "xai-oauth")
        self.assertEqual(first["state"], "not_connected")
        write_auth(self.profile, {"version": 1, "credential_pool": {"xai-oauth": [pool_row("p1", xai_token("sub-9"), label="mine")]}})
        self.assertEqual(self.quota._default_presence("xai-oauth"), {"pool": True})
        self.clock.advance(10)
        second = self.row(self.get(refresh=1), "xai-oauth")
        self.assertEqual((second["state"], [a["label"] for a in second["accounts"]]), ("ok", ["mine"]))
        self.assertNotEqual(second["as_of"], first["as_of"])


class CodexReaderPinsTest(HomesCase):
    """6 and 7: the real ``_default_codex_accounts`` on a temp root and a named profile."""

    def setUp(self):
        super().setUp()
        self.quota._codex_accounts = self.quota._default_codex_accounts

    def test_6_a_row_from_the_default_profile_is_inherited_and_the_bots_own_row_is_not(self):
        write_auth(self.root, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c1", codex_token(), label="root-login")]}})
        write_auth(self.profile, {"version": 1})
        self.use(self.profile)
        self.assertEqual([(r["label"], r["inherited"], r["principal"]) for r in self.quota._default_codex_accounts()], [("root-login", True, PRINCIPAL)])
        write_auth(self.profile, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c2", codex_token(user="u-own", email="own@example.test"), label="own-login")]}})
        self.assertEqual([(r["label"], r["inherited"]) for r in self.quota._default_codex_accounts()], [("own-login", False)], "own rows win and are not inherited")

    def test_7_a_top_level_email_claim_is_not_the_email_only_profile_email_is(self):
        # a top-level ``email`` next to no profile claim (the ``email`` argument of codex_token is the profile one, so this token is built by hand)
        top_only = jwt(**{"sub": "auth0|x", "email": "top@example.test", "https://api.openai.com/auth": {"chatgpt_account_id": "acct-3", "chatgpt_user_id": "u3"}})
        write_auth(self.root, {"version": 1, "credential_pool": {"openai-codex": [pool_row("c3", top_only, label="top-only"), pool_row("c4", codex_token(user="u4", email=EMAIL), label="profile")]}})
        self.use(self.root)
        rows = {r["label"]: r for r in self.quota._default_codex_accounts()}
        self.assertEqual((rows["top-only"]["email"], rows["profile"]["email"]), (None, EMAIL))
        self.assertNotIn("top@example.test", json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
