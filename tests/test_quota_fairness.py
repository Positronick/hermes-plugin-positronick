"""Quota 0.9.0 (A5c): no starved logins. The one /quota deadline (``QUOTA_TOTAL_SECONDS``) is spent by the first slow logins of a provider; read in a fixed order,
the logins behind them were never asked on any poll and stayed ``stale`` or ``unknown`` for good while their account was fine (QA's note on A5b, t_62cdbe96).

Rule: within each provider a poll reads the logins in the order of WHEN EACH WAS LAST ATTEMPTED, oldest first. A login the deadline skipped (or cut before
it had its own full cap) keeps its old stamp, so it goes first next poll; a login never read goes before all that were. Ties keep the source's order. Order only:
the floor, the deadline, the explicit-token rules and D2 are untouched, and the answer lists the logins in the source's order as before.

Codex has nothing to reorder: it reads ONE login (the singleton, else the first pool row) and lists the others "Not read". Its singleton-first pin is
``test_quota_codex_token.py::test_the_singleton_wins_over_a_usable_pool_row_of_another_account``; the last test here ties it to this rule.

Timing is scaled (cap 0.3 s, budget 0.7 s) so the suite stays short; the polls are 301 s apart on the fake clock.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_quota_fairness.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import threading
import time
import unittest

import httpx

from test_quota import GROK_BILLING, GROK_URL, claude_row, json_response, snapshot, window, xai_account  # noqa: E402
from test_quota_total_cap import CapCase, drip  # noqa: E402


class FairnessCase(CapCase):
    def setUp(self):
        super().setUp()
        self.cap(0.3)
        self.total(0.7)
        self.fresh = {}  # login key -> the polls (0-based) that read it fresh
        self.polls = 0

    def poll(self):
        """One /quota poll, 301 s after the last; returns the answer's provider rows by id."""
        if self.polls:
            self.clock.advance(301)
        at = self.quota._iso(self.clock())
        body = self.get().json()
        index = self.polls
        self.polls += 1
        rows = {r["id"]: r for r in body["providers"]}
        for provider in ("xai-oauth", "anthropic"):
            for account in rows[provider].get("accounts") or []:
                if account["state"] == "ok" and account["as_of"] == at:
                    self.fresh.setdefault(account["label"] or account["id"], []).append(index)
        return rows

    # SuperGrok: the upstream answers per bearer token
    def grok(self, speeds):
        """``speeds``: one of ``drip`` (cut at the cap), ``slow`` (answers after 0.2 s) or ``fast`` per login, in the source's order; labels L0, L1 ..."""
        self.xai_rows = [xai_account(f"k{i}", f"tok-{i}", label=f"L{i}") for i in range(len(speeds))]
        by_token = {f"Bearer tok-{i}": speed for i, speed in enumerate(speeds)}
        self.asked = []
        dripping = drip(pause=0.1, beats=8)

        def answer(request):
            speed = by_token[request.headers["authorization"]]
            self.asked.append(request.headers["authorization"])
            if speed == "drip":
                return dripping(request)
            if speed == "slow":
                time.sleep(0.2)
            return json_response(GROK_BILLING)
        self.net.routes[GROK_URL] = answer


class SuperGrokFairnessTest(FairnessCase):
    def test_two_dripping_logins_first_do_not_starve_three_fast_ones(self):
        self.total(0.5)
        self.grok(["drip", "drip", "fast", "fast", "fast"])
        for _ in range(3):
            self.poll()
        for label in ("L2", "L3", "L4"):
            self.assertTrue(self.fresh.get(label), f"{label} was never read fresh in 3 polls: starved by the two slow logins in front of it")

    def test_16_logins_with_15_slow_are_each_read_fresh_within_16_polls(self):
        self.grok(["fast"] + ["slow"] * 15)
        self.total(0.5)
        self.cap(0.5)
        for _ in range(16):
            self.poll()
        self.assertEqual(sorted(self.fresh), sorted(f"L{i}" for i in range(16)), "every login read fresh at least once")

    def test_nothing_starved_keeps_the_sources_order_on_every_poll(self):
        self.grok(["fast"] * 4)
        for _ in range(3):
            before = len(self.asked)
            self.poll()
            self.assertEqual(self.asked[before:], [f"Bearer tok-{i}" for i in range(4)], "ties and an even rotation keep today's order")

    def test_a_login_the_deadline_skipped_is_read_first_next_poll(self):
        self.total(0.5)  # L0 drips the whole cap (0.3 s); L1 has 0.2 s left and is cut by the DEADLINE; L2 is not asked
        self.grok(["drip", "drip", "fast"])
        self.poll()
        self.assertEqual(self.asked, ["Bearer tok-0", "Bearer tok-1"], "the third login is not asked: the deadline is spent")
        self.assertEqual({k[2] for k in self.quota._attempted if k[1] == "xai-oauth"}, {"k0"}, "L1 was cut by the deadline before its own cap, L2 never started: neither has a stamp")
        before = len(self.asked)
        self.poll()
        self.assertEqual(self.asked[before:before + 2], ["Bearer tok-1", "Bearer tok-2"], "the starved ones first, the one that dripped its whole cap last")
        self.assertEqual(self.fresh.get("L2"), [1], "L2 is read fresh on the 2nd poll")

    def test_steady_state_rotation_after_every_login_was_read(self):
        """Six slow logins, a deadline that fits ~3 of them: once every login has a stamp, the longest-unread one must go first again (oldest first among the read ones).
        Newest-first among the read logins would keep re-reading the same few and leave the rest stale for good."""
        self.grok(["slow"] * 6)
        self.total(0.5)
        self.cap(0.5)
        for _ in range(12):
            self.poll()
        late = {label: [p for p in polls if p >= 6] for label, polls in self.fresh.items()}
        self.assertEqual(sorted(label for label, polls in late.items() if polls), [f"L{i}" for i in range(6)], f"every login fresh again in polls 6-11: {self.fresh}")

    def test_the_answer_lists_the_logins_in_the_sources_order_whatever_the_read_order(self):
        self.grok(["drip", "drip", "fast"])
        for _ in range(3):
            rows = self.poll()
            self.assertEqual([a["label"] for a in rows["xai-oauth"]["accounts"]], ["L0", "L1", "L2"])

    def test_a_dead_login_is_no_attempt_and_a_login_that_left_is_forgotten(self):
        self.xai_rows = [xai_account("k0", "tok-0", label="L0"), xai_account("k1", "tok-1", label="L1", dead=True, status="dead")]
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.poll()
        self.assertEqual({k[2] for k in self.quota._attempted if k[1] == "xai-oauth"}, {"k0"}, "a dead login is never read, so never stamped")
        self.xai_rows = [xai_account("k9", "tok-9", label="L9")]
        self.poll()
        self.assertEqual({k[2] for k in self.quota._attempted if k[1] == "xai-oauth"}, {"k9"}, "a login that is no longer listed is forgotten")


class ClaudePoolFairnessTest(FairnessCase):
    def setUp(self):
        super().setUp()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def claude(self, speeds):
        self.claude_rows = [claude_row(f"c{i}", f"tok-C{i}", label=f"L{i}") for i in range(len(speeds))]
        by_token = {f"tok-C{i}": speed for i, speed in enumerate(speeds)}
        self.keys_asked = []

        def fetch(provider, on_error, api_key=None, **kw):
            if provider != "anthropic":
                return None
            self.keys_asked.append(api_key)
            speed = by_token[api_key]
            if speed == "drip":
                self.release.wait(0.8)  # not back in time: cut at the cap
                return None
            if speed == "slow":
                time.sleep(0.2)
            return snapshot("anthropic", [window("Current week", 10.0)])
        self.quota._usage_fetcher = fetch

    def test_two_slow_claude_logins_first_do_not_starve_three_fast_ones(self):
        self.total(0.5)
        self.claude(["drip", "drip", "fast", "fast", "fast"])
        for _ in range(3):
            self.poll()
        for label in ("L2", "L3", "L4"):
            self.assertTrue(self.fresh.get(label), f"{label} was never read fresh in 3 polls")

    def test_steady_state_rotation_after_every_login_was_read(self):
        """Same shape as SuperGrok's: six slow Claude logins, a deadline that fits ~3; after every login was read, the longest-unread goes first again."""
        self.claude(["slow"] * 6)
        self.total(0.5)
        self.cap(0.5)
        for _ in range(12):
            self.poll()
        late = {label: [p for p in polls if p >= 6] for label, polls in self.fresh.items()}
        self.assertEqual(sorted(label for label, polls in late.items() if polls), [f"L{i}" for i in range(6)], f"every login fresh again in polls 6-11: {self.fresh}")

    def test_the_claude_rows_are_listed_in_the_sources_order(self):
        self.claude(["drip", "drip", "fast"])
        for _ in range(2):
            rows = self.poll()
            self.assertEqual([a["label"] for a in rows["anthropic"]["accounts"]], ["L0", "L1", "L2"])

    def test_nothing_starved_keeps_the_pool_order(self):
        self.claude(["fast"] * 3)
        for _ in range(3):
            before = len(self.keys_asked)
            self.poll()
            self.assertEqual(self.keys_asked[before:], ["tok-C0", "tok-C1", "tok-C2"])


class CodexOrderTest(FairnessCase):
    def test_codex_reads_one_login_the_singleton_first_and_the_order_rule_does_not_touch_it(self):
        """Codex has no per-login loop: ``read_codex`` asks the ONE credential ``_default_codex_credential`` picked, whatever the polls before were."""
        self.codex_credential = {"token": "tok-single", "base_url": None, "principal": None}
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)], identity="codex:a:u")
        for _ in range(3):
            self.get()
            self.clock.advance(301)
        self.assertEqual([c["api_key"] for c in self.codex_calls], ["tok-single"] * 3)
        self.assertTrue(all(c["read_only"] for c in self.codex_calls))


if __name__ == "__main__":
    unittest.main()
