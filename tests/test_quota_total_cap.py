"""Quota 0.9.0 (A5b): the Grok billing GET and the two TeamClaude GETs of ``GET /quota`` have an OVERALL 5 s cap, like LiteLLM's ``/key/info``.

httpx's timeout is per phase: an upstream that sends a byte every 3 s never trips it, and held ``/quota`` past the app's 15 s read limit. ``quota._get_json`` now runs
the request in a worker thread that the caller waits for at most ``GET_TOTAL_SECONDS``, and the body loop checks the same monotonic deadline per chunk. A timeout is the
existing failure path (stale keeps the old numbers, the reason is fixed text), and a thread left behind writes into its own local box only.

Round 2: the 5 s is per request; the whole answer also has ONE deadline (``QUOTA_TOTAL_SECONDS``, 10 s) that ``build_answer`` passes to every reader (Claude pool rows and
stock's usage calls, TeamClaude, Codex, every SuperGrok login, LiteLLM), so many slow logins or providers never add up past the app's 15 s read limit.

Nothing here reaches the network: every upstream is an httpx mock transport that fails the test on an URL nobody registered.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_total_cap.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import threading
import time
import unittest

import httpx

from test_quota import CODEX_TOKEN, GROK_BILLING, GROK_URL, TC_GOOD, TC_STATUS_URL, TC_URL, QuotaCase, claude_row, codex_account, json_response, snapshot, window, xai_account  # noqa: E402

TOO_SLOW_TC = "Claude usage not readable: did not answer in time"
TOO_SLOW_GROK = "SuperGrok usage not readable: did not answer in time."


def drip(pause=0.25, beats=40):
    """A 200 whose body is one byte per ``pause`` seconds: httpx's per-phase timeout never trips on it."""
    def body():
        yield b"{"
        for _ in range(beats):
            time.sleep(pause)
            yield b" "
    return lambda request: httpx.Response(200, content=body())


def silent(seconds=2.0):
    """No byte at all for ``seconds`` (the answer would be good, late)."""
    return lambda request: time.sleep(seconds) or json_response(TC_GOOD)


def left_behind():
    return [t for t in threading.enumerate() if t.name in ("positronick-quota-get", "positronick-quota-usage", "positronick-litellm-get") and t.is_alive()]


class CapCase(QuotaCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self._wait_for_threads)

    def _wait_for_threads(self):
        end = time.monotonic() + 8
        while left_behind() and time.monotonic() < end:
            time.sleep(0.05)

    def cap(self, seconds):
        old = getattr(self.quota, "GET_TOTAL_SECONDS", None)  # a quota.py without the cap: the tests then fail on their own assertions, not on a setup error
        self.quota.GET_TOTAL_SECONDS = seconds
        self.addCleanup(setattr if old is not None else delattr, *((self.quota, "GET_TOTAL_SECONDS", old) if old is not None else (self.quota, "GET_TOTAL_SECONDS")))

    def total(self, seconds):
        """The whole /quota answer's budget (``QUOTA_TOTAL_SECONDS``)."""
        old = getattr(self.quota, "QUOTA_TOTAL_SECONDS", None)  # a quota.py without it: the tests then fail on their own assertions
        self.quota.QUOTA_TOTAL_SECONDS = seconds
        self.addCleanup(setattr if old is not None else delattr, *((self.quota, "QUOTA_TOTAL_SECONDS", old) if old is not None else (self.quota, "QUOTA_TOTAL_SECONDS")))

    def timed(self, **params):
        began = time.monotonic()
        response = self.get(**params)
        return response, time.monotonic() - began

    def tc(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": []})

    def grok(self):
        self.xai_rows = [xai_account("a", "tok-A", label="one"), xai_account("b", "tok-B", label="two")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)

    def state(self):
        """Everything ``/quota`` caches, as text: a thread left behind must not change it."""
        entries = sorted((key, repr([getattr(entry, name, None) for name in type(entry).__slots__])) for key, entry in self.quota._entries.items())
        return repr((entries, sorted(self.quota._row_cache.items()), sorted(self.quota._tc_attempts.items())))


class TeamClaudeCapTest(CapCase):
    def good_then(self, down):
        self.tc()
        self.grok()
        first = self.get().json()
        self.assertEqual(self.row_of(first, "anthropic")["state"], "ok")
        self.clock.advance(301)
        self.net.routes[TC_URL] = down
        return first

    @staticmethod
    def row_of(body, pid):
        return {row["id"]: row for row in body["providers"]}[pid]

    def check_stale(self, first, response, elapsed, limit):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(elapsed, limit, "an overall cap, not a per-phase one")
        body = response.json()
        tc = self.row_of(body, "anthropic")
        self.assertEqual((tc["state"], tc["connected"], tc["source"]), ("stale", True, "teamclaude"))
        self.assertEqual((tc["windows"], tc["as_of"]), (self.row_of(first, "anthropic")["windows"], self.row_of(first, "anthropic")["as_of"]), "the old numbers stay")
        self.assertEqual(tc["reason"], TOO_SLOW_TC, "fixed text")
        grok = self.row_of(body, "xai-oauth")
        self.assertEqual([a["state"] for a in grok["accounts"]], ["ok", "ok"], "the other rows are intact")

    def test_a_dripping_teamclaude_quota_is_cut_at_5_s_with_the_real_cap(self):
        first = self.good_then(drip(pause=3.0, beats=20))  # one byte every 3 s: the app's own example
        response, elapsed = self.timed()
        self.check_stale(first, response, elapsed, 5.5)
        self.assertGreater(elapsed, 4.5, "it waited the cap, not less")

    def test_a_dripping_teamclaude_quota_is_cut_at_the_cap(self):
        self.cap(0.6)
        first = self.good_then(drip(pause=0.25))
        response, elapsed = self.timed()
        self.check_stale(first, response, elapsed, 1.3)

    def test_a_silent_teamclaude_quota_is_cut_at_the_cap_even_with_no_byte_at_all(self):
        self.cap(0.5)
        first = self.good_then(silent(2.0))
        response, elapsed = self.timed()
        self.check_stale(first, response, elapsed, 1.3)

    def test_a_dripping_teamclaude_status_read_is_cut_too_and_login_health_is_unknown(self):  # the same _get_json: /teamclaude/status
        self.cap(0.5)
        self.tc()
        self.net.routes[TC_STATUS_URL] = drip(pause=0.25)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 1.3)
        row = self.row_of(response.json(), "anthropic")
        self.assertEqual((row["state"], row["login"]["state"]), ("ok", "unknown"), "the numbers are read; the status read that failed leaves login health unknown")

    def test_a_cold_first_read_that_is_cut_is_unknown_with_fixed_text(self):
        self.cap(0.5)
        self.tc()
        self.net.routes[TC_URL] = drip(pause=0.25)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 1.3)
        row = self.row_of(response.json(), "anthropic")
        self.assertEqual((row["state"], row["reason"], row["windows"]), ("unknown", TOO_SLOW_TC, []))


class GrokCapTest(CapCase):
    def good_then(self, down):
        self.grok()
        first = self.get().json()
        self.assertEqual([a["state"] for a in {r["id"]: r for r in first["providers"]}["xai-oauth"]["accounts"]], ["ok", "ok"])
        self.clock.advance(301)
        self.net.routes[GROK_URL] = down
        return first

    def check_stale(self, first, response, elapsed, limit):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertLess(elapsed, limit, "an overall cap, not a per-phase one")
        old = {r["id"]: r for r in first["providers"]}["xai-oauth"]["accounts"]
        new = {r["id"]: r for r in response.json()["providers"]}["xai-oauth"]["accounts"]
        self.assertEqual(len(new), 2)
        for before, after in zip(old, new):
            self.assertEqual((after["state"], after["reason"]), ("stale", TOO_SLOW_GROK))
            self.assertEqual((after["windows"], after["as_of"], after["id"]), (before["windows"], before["as_of"], before["id"]), "the old numbers stay")

    def test_a_dripping_grok_billing_get_is_cut_at_the_cap(self):
        self.cap(0.6)
        self.total(0.6)
        first = self.good_then(drip(pause=0.25))
        response, elapsed = self.timed()
        # two rows, one GET each, one after another, ONE budget for both: the whole read is 1 x cap, not 2 x
        self.check_stale(first, response, elapsed, 0.6 + 0.7)

    def test_a_dripping_grok_billing_get_is_cut_at_5_s_a_request_with_the_real_cap(self):
        self.xai_rows = [xai_account("a", "tok-A", label="one")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.get()
        self.clock.advance(301)
        self.net.routes[GROK_URL] = drip(pause=3.0, beats=20)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 5.5)
        self.assertGreater(elapsed, 4.5)
        account = {r["id"]: r for r in response.json()["providers"]}["xai-oauth"]["accounts"][0]
        self.assertEqual((account["state"], account["reason"]), ("stale", TOO_SLOW_GROK))

    def test_a_silent_grok_billing_get_is_cut_at_the_cap_even_with_no_byte_at_all(self):
        self.cap(0.5)
        self.total(0.5)
        first = self.good_then(lambda request: time.sleep(2.0) or json_response(GROK_BILLING))
        response, elapsed = self.timed()
        self.check_stale(first, response, elapsed, 0.5 + 0.7)

    def test_three_slow_logins_share_one_budget_and_the_unreached_ones_are_never_asked(self):
        self.total(0.5)
        self.xai_rows = [xai_account("a", "tok-A", label="one"), xai_account("b", "tok-B", label="two"), xai_account("c", "tok-C", label="three")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        first = self.get().json()
        self.clock.advance(301)
        asked = []
        slow = drip(pause=0.25)
        self.net.routes[GROK_URL] = lambda request: asked.append(1) or slow(request)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 0.5 + 0.7, "one budget for every login of the provider")
        old = {r["id"]: r for r in first["providers"]}["xai-oauth"]["accounts"]
        new = {r["id"]: r for r in response.json()["providers"]}["xai-oauth"]["accounts"]
        self.assertEqual(len(new), 3)
        for before, after in zip(old, new):
            self.assertEqual((after["state"], after["reason"]), ("stale", TOO_SLOW_GROK))
            self.assertEqual(after["windows"], before["windows"], "the old numbers stay")
        self.assertEqual(len(asked), 1, "the logins reached after the budget is spent are not asked")

    def test_a_deadline_already_passed_raises_too_slow_without_any_request(self):
        asked = []
        self.net.routes[GROK_URL] = lambda request: asked.append(1) or json_response(GROK_BILLING)
        with self.assertRaises(self.quota._Unreadable) as ctx:
            self.quota._get_json(GROK_URL, {}, 8.0, 65536, time.monotonic() - 1)
        self.assertEqual(str(ctx.exception), self.quota.TOO_SLOW)
        self.assertEqual(asked, [])

    def test_a_cold_first_grok_read_that_is_cut_is_unknown_with_fixed_text(self):
        self.cap(0.5)
        self.xai_rows = [xai_account("a", "tok-A")]
        self.net.routes[GROK_URL] = drip(pause=0.25)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 1.3)
        account = {r["id"]: r for r in response.json()["providers"]}["xai-oauth"]["accounts"][0]
        self.assertEqual((account["state"], account["reason"], account["windows"]), ("unknown", TOO_SLOW_GROK, []))


class WholeAnswerBudgetTest(CapCase):
    """ONE deadline for the whole /quota answer (``QUOTA_TOTAL_SECONDS``): every reader shares it, so many slow logins or many slow providers never add up."""

    def grok_logins(self, n):
        self.xai_rows = [xai_account(f"k{i}", f"tok-{i}", label=f"login {i}") for i in range(n)]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)

    def grok_accounts(self, response):
        return {r["id"]: r for r in response.json()["providers"]}["xai-oauth"]["accounts"]

    def test_the_budget_is_one_constant_and_stays_under_the_apps_15_s_read_limit(self):
        self.assertEqual(self.quota.QUOTA_TOTAL_SECONDS, 10.0)
        self.assertLess(self.quota.QUOTA_TOTAL_SECONDS, 15.0, "the app gives up at 15 s")
        self.assertGreaterEqual(self.quota.QUOTA_TOTAL_SECONDS, self.quota.GET_TOTAL_SECONDS)

    def test_16_slow_logins_are_cut_at_the_budget_and_the_ones_past_it_are_not_asked(self):
        self.cap(5.0)
        self.total(1.0)
        self.grok_logins(16)
        first = self.get().json()
        old = {r["id"]: r for r in first["providers"]}["xai-oauth"]["accounts"][:3]
        self.clock.advance(301)
        asked = []
        slow = drip(pause=0.25)
        self.net.routes[GROK_URL] = lambda request: asked.append(1) or slow(request)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 1.0 + 0.7, "one budget, not one per login")
        accounts = self.grok_accounts(response)
        self.assertEqual(len(accounts), 16)
        self.assertEqual({(a["state"], a["reason"]) for a in accounts}, {("stale", TOO_SLOW_GROK)}, "past the deadline: stale, with the old numbers, fixed text")
        for before, after in zip(old, accounts):
            self.assertEqual((after["windows"], after["as_of"]), (before["windows"], before["as_of"]))
        self.assertEqual(len(asked), 1, "the first login used the whole budget; the other 15 were not asked")

    def test_a_login_past_the_deadline_that_was_never_read_is_unknown_with_fixed_text(self):
        self.cap(5.0)
        self.total(0.6)
        self.grok_logins(3)
        self.net.routes[GROK_URL] = drip(pause=0.25)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 0.6 + 0.7)
        accounts = self.grok_accounts(response)
        self.assertEqual([(a["state"], a["reason"], a["windows"]) for a in accounts], [("unknown", TOO_SLOW_GROK, [])] * 3)

    def test_a_row_skipped_by_the_deadline_counts_as_attempted_so_the_next_poll_does_not_pile_on(self):
        self.cap(5.0)
        self.total(0.6)
        self.grok_logins(3)
        self.net.routes[GROK_URL] = drip(pause=0.25)
        self.get()
        asked = len(self.net.calls(GROK_URL))
        self.clock.advance(60)  # inside the 300 s floor
        response, elapsed = self.timed()
        self.assertLess(elapsed, 0.3, "served from the cache: no request, no wait")
        self.assertEqual(len(self.net.calls(GROK_URL)), asked)

    def test_3_dripping_supergrok_logins_return_within_10_5_s_with_the_real_budget(self):
        self.grok_logins(3)
        self.get()
        self.clock.advance(301)
        self.net.routes[GROK_URL] = drip(pause=3.0, beats=20)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 10.5)
        self.assertGreater(elapsed, 4.5)
        self.assertEqual({a["state"] for a in self.grok_accounts(response)}, {"stale"})

    def test_every_provider_slow_at_once_is_still_within_the_budget_and_none_of_them_lose_their_old_numbers(self):
        from test_litellm import BASE as LLM_BASE, INFO_URL, llm_ok, providers
        release = threading.Event()
        self.addCleanup(release.set)
        self.cap(5.0)
        self.total(1.2)
        self.litellm_env = {"LITELLM_API_KEY": "sk-LIT...leak"}
        old_env = self.quota._env_value
        self.quota._env_value = lambda name: self.litellm_env.get(name, "")
        self.addCleanup(setattr, self.quota, "_env_value", old_env)
        self.model_cfg = providers(**{"litellm-gateway": LLM_BASE})
        self.net.routes[INFO_URL] = llm_ok(key_alias="hermes-key")
        self.claude_rows = [claude_row("c1", "tok-C1"), claude_row("c2", "tok-C2")]
        self.slow = False
        good = {"anthropic": snapshot("anthropic", [window("Current week", 40.0)]), "openai-codex": snapshot("openai-codex", [window("Weekly", 10.0)], identity="codex:acct:user")}

        def fetch(provider, on_error, api_key=None, **kw):
            if self.slow:
                release.wait(8)
                return None
            return good[provider]
        self.quota._usage_fetcher = fetch
        self.codex_rows = [codex_account("x1", "acct:user")]
        self.grok_logins(2)
        first = self.get().json()
        self.assertEqual({r["id"]: r["state"] for r in first["providers"]}, {"anthropic": "ok", "xai-oauth": "ok", "openai-codex": "ok", "litellm": "ok"})
        self.clock.advance(301)
        self.slow = True
        self.net.routes[GROK_URL] = drip(pause=0.25)
        self.net.routes[INFO_URL] = drip(pause=0.25)
        response, elapsed = self.timed()
        self.assertLess(elapsed, 1.2 + 0.7, "Claude, Codex, SuperGrok and LiteLLM all slow: one budget")
        rows = {r["id"]: r for r in response.json()["providers"]}
        old = {r["id"]: r for r in first["providers"]}
        for pid in ("anthropic", "xai-oauth", "openai-codex"):
            self.assertEqual(rows[pid]["state"], "stale", pid)
            self.assertEqual(rows[pid]["windows"], old[pid]["windows"], pid + ": the old numbers stay")
        self.assertEqual(rows["litellm"]["state"], "stale")
        self.assertEqual(rows["litellm"]["accounts"][0]["spend_usd"], old["litellm"]["accounts"][0]["spend_usd"])
        for pid in ("anthropic", "xai-oauth", "openai-codex", "litellm"):
            self.assertIn("did not answer in time", json.dumps(rows[pid]), pid)

    def test_a_slow_stock_usage_call_is_cut_and_its_late_answer_changes_nothing(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.total(0.5)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)], identity="codex:acct:user")
        self.get()
        before_state = None
        self.clock.advance(301)

        def fetch(provider, on_error, api_key=None, **kw):
            release.wait(6)
            return snapshot("openai-codex", [window("Weekly", 99.0)], identity="codex:acct:user")
        self.quota._usage_fetcher = fetch
        response, elapsed = self.timed()
        self.assertLess(elapsed, 0.5 + 0.7)
        row = {r["id"]: r for r in response.json()["providers"]}["openai-codex"]
        self.assertEqual((row["state"], row["windows"][0]["used_percent"]), ("stale", 10.0))
        before_state = self.state()
        release.set()
        end = time.monotonic() + 5
        while left_behind() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(left_behind(), [])
        self.assertEqual(self.state(), before_state, "the late thread wrote nothing")
        self.assertEqual({r["id"]: r for r in self.get().json()["providers"]}["openai-codex"], row)

    def test_a_dripping_codex_call_with_its_own_token_and_read_only_is_cut_by_the_deadline_and_the_late_thread_writes_nothing(self):
        """The fold of the Codex own-token read (``read_only=True``, explicit key, its host) with the one deadline: stock's slow call is cut, never refreshes, writes nothing late."""
        release = threading.Event()
        self.addCleanup(release.set)
        self.total(0.5)
        self.codex_rows = [codex_account("x1", "acct:user")]
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)], identity="codex:acct:user")
        first = self.get().json()
        self.assertEqual({r["id"]: r for r in first["providers"]}["openai-codex"]["state"], "ok")
        self.clock.advance(301)
        seen, late = [], []

        def fetch(provider, on_error, api_key=None, base_url=None, read_only=False):
            if provider == "openai-codex":
                seen.append((provider, api_key, base_url, read_only))
            release.wait(6)  # a stock call that drips: no answer before the deadline
            late.append(provider)
            return snapshot("openai-codex", [window("Weekly", 99.0)], identity="codex:acct:user")
        self.quota._usage_fetcher = fetch
        response, elapsed = self.timed()
        self.assertLess(elapsed, 0.5 + 0.7)
        row = {r["id"]: r for r in response.json()["providers"]}["openai-codex"]
        self.assertEqual((row["state"], row["windows"][0]["used_percent"]), ("stale", 10.0))
        self.assertIn("did not answer in time", json.dumps(row))
        self.assertEqual(seen, [("openai-codex", CODEX_TOKEN, None, True)], "its own token, no host change, read_only: nothing for stock to refresh or save")
        before = self.state()
        release.set()
        end = time.monotonic() + 5
        while left_behind() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(left_behind(), [])
        self.assertIn("openai-codex", late, "the late thread did finish")
        self.assertEqual(self.state(), before, "and wrote nothing")
        self.assertEqual({r["id"]: r for r in self.get().json()["providers"]}["openai-codex"], row)


class LateThreadTest(CapCase):
    """A request cut at the deadline is dropped: the thread it left behind may finish with GOOD, different numbers and changes neither the cache nor the next answer."""

    def release_after_cap(self, route_url, good):
        release = threading.Event()

        def late(request):
            release.wait(6)
            return json_response(good)
        self.net.routes[route_url] = late
        self.addCleanup(release.set)
        return release

    def settle(self, release):
        release.set()
        end = time.monotonic() + 5
        while left_behind() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(left_behind(), [], "the late thread finished")

    def test_a_late_teamclaude_answer_changes_neither_the_next_answer_nor_the_cache(self):
        self.cap(0.4)
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": []})
        self.get()
        self.clock.advance(301)
        release = self.release_after_cap(TC_URL, {"aggregate": {"weeklyShared": {"utilization": 0.99, "nextResetAt": 1797498000160}}})
        cut = self.get().json()
        row = {r["id"]: r for r in cut["providers"]}["anthropic"]
        self.assertEqual((row["state"], row["windows"][0]["used_percent"]), ("stale", 24.0))
        before = self.state()
        self.settle(release)
        self.assertEqual(self.state(), before, "the late thread wrote nothing")
        again = self.get().json()  # inside the 300 s floor: served from the cache
        self.assertEqual({r["id"]: r for r in again["providers"]}["anthropic"], row)
        self.assertEqual(len(self.net.calls(TC_URL)), 2, "and it asked nobody again")

    def test_a_late_grok_answer_changes_neither_the_next_answer_nor_the_cache(self):
        self.cap(0.4)
        self.xai_rows = [xai_account("a", "tok-A", label="one")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.get()
        self.clock.advance(301)
        release = self.release_after_cap(GROK_URL, {"config": {"creditUsagePercent": 99.0}})
        cut = self.get().json()
        account = {r["id"]: r for r in cut["providers"]}["xai-oauth"]["accounts"][0]
        self.assertEqual((account["state"], account["windows"][0]["used_percent"]), ("stale", 1.0))
        before = self.state()
        self.settle(release)
        self.assertEqual(self.state(), before, "the late thread wrote nothing")
        again = self.get().json()
        self.assertEqual({r["id"]: r for r in again["providers"]}["xai-oauth"]["accounts"][0], account)
        self.assertEqual(len(self.net.calls(GROK_URL)), 2)


class DeadlinePerChunkTest(unittest.TestCase):
    """The body loop checks the monotonic deadline per chunk, so a thread left behind stops at its next chunk and does not read a long body to its end."""

    def test_a_passed_deadline_stops_the_body_loop_after_the_first_chunk(self):
        from test_quota import load_api
        quota = load_api().quota
        fetch_body = getattr(quota, "_fetch_body", None)
        self.assertIsNotNone(fetch_body, "quota.py has the per-chunk deadline loop")
        read = []

        def body():
            for chunk in (b"{", b" ", b" "):
                read.append(chunk)
                yield chunk

        def factory():
            return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body())), follow_redirects=False)
        with self.assertRaises(quota._Unreadable) as caught:
            fetch_body(factory, "https://cli-chat-proxy.grok.com/v1/billing", {}, 5.0, 1024, time.monotonic() - 1)
        self.assertEqual(caught.exception.detail, "did not answer in time")
        self.assertEqual(read, [b"{"], "the second chunk was never read")


if __name__ == "__main__":
    unittest.main()
