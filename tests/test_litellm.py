"""Quota 0.9.0 (A5 of the accounts spec): LiteLLM key spend and budget in ``GET /quota``, and ``litellm_key`` on ``GET /usage`` ``by_route`` rows.

Nothing here reaches the network: every upstream is an httpx mock transport that fails the test on an URL nobody registered, and a socket guard
fails the test if anything else tries to connect. The key is a made-up string; no real LiteLLM is called.

Run: HERMES_HOME=<temp outside ~/.hermes> PYTHONPATH=<stock tree> <hermes python> -m unittest discover -s tests -p 'test_litellm.py' -v
"""

import os as _os, sys as _sys  # noqa: E402,E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import contextlib
import hashlib
import io
import json
import logging
import socket
import sys
import unittest
from unittest import mock
from urllib.parse import urlsplit

import httpx

from test_quota import BODY_MARK, QuotaCase, json_response  # noqa: E402
from test_usage import UsageCase  # noqa: E402

KEY = "sk-LITELLM-STUB-KEY-0123456789-do-not-leak"
ALIAS = "hermes-key"
ORIGIN = "https://llm.example.com"
BASE = ORIGIN + "/v1"
INFO_URL = ORIGIN + "/key/info"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def account_id(origin=ORIGIN, key=KEY):
    return "llm:" + sha(origin + "\n" + sha(key))[:16]


def key_info(spend=41.8, status="active", **info):
    """LiteLLM's ``GET /key/info`` answer: ``{"key": <the key in the request>, "info": {...}}`` (key_management_endpoints.py:6190-6214)."""
    return {"key": KEY, "info": {"spend": spend, "status": status, **info}}


def llm_ok(**info):
    return json_response(key_info(**info))


def drip_response(pause=0.3, beats=200):
    """A 200 whose body is one byte per ``pause`` seconds: httpx's per-phase timeout never trips on it."""
    import time

    def body():
        yield b"{"
        for _ in range(beats):
            time.sleep(pause)
            yield b" "
    return lambda request: httpx.Response(200, content=body())


def providers(**routes):
    return {"providers": {name: {"base_url": url, "api_key": "${LITELLM_API_KEY}"} for name, url in routes.items()}}


class LitellmCase(QuotaCase):
    def setUp(self):
        super().setUp()
        self.env = {"LITELLM_API_KEY": KEY}
        self.env_asked = []
        self.model_cfg = providers(**{"litellm-gateway": BASE})
        self.net.routes[INFO_URL] = llm_ok(key_alias=ALIAS)
        old = self.quota._env_value
        self.quota._env_value = self._env_value
        self.addCleanup(setattr, self.quota, "_env_value", old)
        self.litellm = sys.modules.get("positronick_litellm")  # None on a plugin without litellm.py: the tests then fail on their own assertions

    def _env_value(self, name):
        self.env_asked.append(name)
        return self.env.get(name, "")

    def llm(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["providers"]}
        return rows.get("litellm")

    def only(self, response):
        row = self.llm(response)
        self.assertIsNotNone(row, "no litellm row")
        self.assertEqual(len(row["accounts"]), 1)
        return row["accounts"][0]

    def info_calls(self, url=INFO_URL):
        return self.net.calls(url)


class DetectionTest(LitellmCase):
    def test_detects_by_key_info_shape_without_version_header(self):  # a gateway behind Cloudflare shows no x-litellm-version
        self.net.routes[INFO_URL] = llm_ok(key_alias=ALIAS, max_budget=100, budget_duration="30d", budget_reset_at="2026-12-31T00:00:00Z")
        response = self.get()
        self.assertEqual(len(self.info_calls()), 1, "the route's own key is tried on /key/info")
        self.assertNotIn("x-litellm-version", self.info_calls()[0].headers)
        body = response.json()
        self.assertEqual([p["id"] for p in body["providers"]], ["anthropic", "xai-oauth", "openai-codex", "litellm"], "after the three subscription rows")
        row = self.llm(response)
        self.assertIsNotNone(row)
        self.assertEqual((row["id"], row["label"], row["connected"], row["state"], row["source"], row["windows"]), ("litellm", "LiteLLM", True, "ok", "litellm", []))
        account = self.only(response)
        self.assertEqual(account["id"], account_id())
        self.assertRegex(account["id"], r"^llm:[0-9a-f]{16}$")
        self.assertEqual((account["email"], account["label"], account["state"], account["active"], account["inherited"]), (None, ALIAS, "ok", False, False))
        self.assertEqual((account["spend_usd"], account["budget_usd"], account["resets_at"], account["version"]), (41.8, 100.0, "2026-12-31T00:00:00Z", None))
        self.assertEqual((account["routes"], account["base_url"]), (["litellm-gateway"], BASE))
        self.assertEqual((account["reason"], account["plan"]), (None, None))
        call = self.info_calls()[0]
        self.assertEqual((call.method, call.headers["authorization"], call.url.query), ("GET", "Bearer " + KEY, b""))

    def test_the_version_header_is_shown_when_it_comes_and_never_makes_a_detection(self):
        self.net.routes[INFO_URL] = httpx.Response(200, json=key_info(), headers={"x-litellm-version": "1.80.5"})
        self.assertEqual(self.only(self.get())["version"], "1.80.5")
        self.quota.reset()
        for answer in (httpx.Response(200, json={"status": "healthy"}, headers={"x-litellm-version": "1.80.5"}),
                       httpx.Response(404, json={"detail": "Key not found"}, headers={"x-litellm-version": "1.80.5"})):
            self.quota.reset()
            self.net.routes[INFO_URL] = answer
            self.assertIsNone(self.llm(self.get()), "the header alone is not LiteLLM")

    def test_url_with_litellm_and_wrong_shape_is_not_litellm(self):
        self.model_cfg = providers(litellm="https://litellm.example.test/v1")
        url = "https://litellm.example.test/key/info"
        wrong = {
            "no key": {"info": {"spend": 1.0, "status": "active"}},
            "key not a string": {"key": 7, "info": {"spend": 1.0, "status": "active"}},
            "no info": {"key": KEY},
            "spend a string": {"key": KEY, "info": {"spend": "12", "status": "active"}},
            "spend a bool": {"key": KEY, "info": {"spend": True, "status": "active"}},
            "no status": {"key": KEY, "info": {"spend": 1.0}},
            "status a number": {"key": KEY, "info": {"spend": 1.0, "status": 3}},
            "readiness body": {"status": "healthy", "db": "connected"},
            "a list": [1, 2],
        }
        for name, payload in wrong.items():
            with self.subTest(name):
                self.quota.reset()
                self.net.routes[url] = json_response(payload)
                response = self.get()
                self.assertIsNone(self.llm(response))
                self.assertEqual(len(response.json()["providers"]), 3)
        self.quota.reset()
        self.net.routes[url] = httpx.Response(200, text="<html>litellm</html>")
        self.assertIsNone(self.llm(self.get()))
        self.assertEqual({str(r.url) for r in self.net.requests}, {url}, "only /key/info is ever asked: never /health/readiness")

    def test_404_and_401_mean_no_row_and_no_retry_for_six_hours(self):
        for code in (404, 401):
            with self.subTest(code=code):
                self.quota.reset()
                self.net.requests.clear()
                self.net.routes[INFO_URL] = httpx.Response(code, json={"detail": "Key not found"})
                self.assertIsNone(self.llm(self.get()))
                self.clock.advance(6 * 3600 - 60)
                self.assertIsNone(self.llm(self.get(refresh=1)))
                self.assertEqual(len(self.info_calls()), 1, "no retry inside six hours, refresh or not")
                self.clock.advance(120)
                self.net.routes[INFO_URL] = llm_ok()
                self.assertIsNotNone(self.llm(self.get()))
                self.assertEqual(len(self.info_calls()), 2, "after six hours it asks again")

    def test_a_key_that_stops_being_known_drops_its_row(self):
        self.assertIsNotNone(self.llm(self.get()))
        self.clock.advance(301)
        self.net.routes[INFO_URL] = httpx.Response(401, json={})
        self.assertIsNone(self.llm(self.get()), "a revoked key is no account, not a stale one")

    def test_no_candidate_no_row_and_no_request(self):
        for cfg in ({}, {"model": {"provider": "anthropic"}}, {"providers": {"a": {"base_url": BASE}}},  # no key
                    {"providers": {"a": {"base_url": "ftp://x.test/v1", "api_key": "k"}}},  # not http(s)
                    {"providers": {"a": {"base_url": "https://u:p@x.test/v1", "api_key": "k"}}},  # userinfo
                    {"providers": {"a": {"base_url": BASE, "api_key": "${MISSING_VAR}"}}},  # unresolved
                    {"providers": {"a": {"base_url": BASE, "key_env": "MISSING_VAR"}}}, "not a dict"):
            with self.subTest(cfg=cfg):
                self.model_cfg = cfg
                self.assertIsNone(self.llm(self.get()))
        self.assertEqual(self.net.requests, [])

    def test_a_config_that_cannot_be_read_is_no_row_and_no_error(self):
        def boom():
            raise RuntimeError("config unreadable " + KEY)
        self.quota._read_config = boom
        response = self.get()
        self.assertIsNone(self.llm(response))
        self.assertNotIn(KEY, response.text)


class KeyResolutionTest(LitellmCase):
    def test_key_resolved_in_process_never_reveal(self):
        self.model_cfg = {"model": {"provider": "custom", "base_url": BASE, "api_key": "${LITELLM_API_KEY}"}}
        spy = []
        real = httpx.Client.send

        def watch(client, request, **kw):
            spy.append((request.method, str(request.url)))
            return real(client, request, **kw)

        def no_socket(*a, **k):
            raise AssertionError("a connection outside the stub client")
        with mock.patch.object(httpx.Client, "send", watch), mock.patch.object(socket.socket, "connect", no_socket):
            account = self.only(self.get())
        self.assertEqual(account["id"], account_id())
        self.assertIn("LITELLM_API_KEY", self.env_asked, "the key came through quota._env_value of this process")
        self.assertEqual(spy, [("GET", INFO_URL)], "no dashboard route, no /api/env/reveal, nothing else")
        self.assertFalse([r for r in self.net.requests if "/api/" in r.url.path or "reveal" in r.url.path])

    def test_every_config_form_resolves_to_its_key(self):
        self.env.update({"OTHER_KEY": "sk-other", "NAMED": "sk-named"})
        forms = {
            "literal": {"providers": {"p": {"base_url": BASE, "api_key": KEY}}},
            "dollar": {"providers": {"p": {"base_url": BASE, "api_key": "${LITELLM_API_KEY}"}}},
            "key_env": {"providers": {"p": {"base_url": BASE, "key_env": "LITELLM_API_KEY"}}},
            "api_key_env": {"model": {"provider": "p", "base_url": BASE, "api_key_env": "LITELLM_API_KEY"}},
            "custom_providers": {"custom_providers": [{"name": "p", "base_url": BASE, "key_env": "LITELLM_API_KEY"}]},
        }
        for name, cfg in forms.items():
            with self.subTest(name):
                self.quota.reset()
                self.net.requests.clear()
                self.model_cfg = cfg
                self.assertEqual(self.only(self.get())["id"], account_id())
                self.assertEqual(self.info_calls()[0].headers["authorization"], "Bearer " + KEY)

    def test_a_key_with_a_space_or_a_newline_is_not_sent(self):
        for bad in ("sk bad", "sk-bad\r\nX-Evil: 1", "", "   "):
            with self.subTest(bad=bad):
                self.env["LITELLM_API_KEY"] = bad
                self.assertIsNone(self.llm(self.get()))
        self.assertEqual(self.net.requests, [])


class AccountsTest(LitellmCase):
    def test_two_routes_one_key_is_one_account(self):
        self.env["B_KEY"] = KEY
        self.model_cfg = {
            "model": {"provider": "custom:acme", "base_url": BASE, "api_key": "${LITELLM_API_KEY}"},
            "providers": {"acme": {"base_url": BASE, "key_env": "LITELLM_API_KEY"}, "beta": {"base_url": BASE + "/", "api_key": KEY}},
            "custom_providers": [{"name": "gamma", "base_url": BASE, "key_env": "B_KEY"}],
        }
        response = self.get()
        account = self.only(response)
        self.assertEqual(len(self.info_calls()), 1, "one candidate: one request")
        self.assertEqual(account["routes"], ["custom:acme", "acme", "beta", "gamma"])
        self.assertEqual(account["id"], account_id())

    def test_other_key_or_other_origin_is_another_account(self):
        self.env["SECOND"] = "sk-second-key"
        other = "https://other.example.test"
        self.model_cfg = {"providers": {"a": {"base_url": BASE, "key_env": "LITELLM_API_KEY"}, "b": {"base_url": BASE, "key_env": "SECOND"},
                                        "c": {"base_url": other + "/v1", "key_env": "LITELLM_API_KEY"}}}
        self.net.routes[other + "/key/info"] = json_response({"key": KEY, "info": {"spend": 2.0, "status": "active"}})
        self.net.routes[INFO_URL] = llm_ok()
        row = self.llm(self.get())
        self.assertIsNotNone(row, "no litellm row")
        self.assertEqual(len(row["accounts"]), 3)
        self.assertEqual(len({a["id"] for a in row["accounts"]}), 3)
        self.assertEqual([a["label"] for a in row["accounts"]], ["LiteLLM key"] * 3, "no alias: the fixed label")

    def test_at_most_eight_candidates(self):
        self.model_cfg = {"providers": {f"p{i}": {"base_url": f"https://h{i}.example.test/v1", "api_key": f"sk-key-{i}"} for i in range(10)}}
        for i in range(10):
            self.net.routes[f"https://h{i}.example.test/key/info"] = llm_ok()
        row = self.llm(self.get())
        self.assertIsNotNone(row, "no litellm row")
        self.assertEqual(len(row["accounts"]), 8)
        self.assertEqual(len(self.net.requests), 8)

    def test_budget_window_and_length(self):
        self.net.routes[INFO_URL] = llm_ok(max_budget=200.0, spend=50.0, budget_duration="30d", budget_reset_at="2026-12-31T06:00:00+00:00")
        account = self.only(self.get())
        self.assertEqual((account["spend_usd"], account["budget_usd"], account["resets_at"]), (50.0, 200.0, "2026-12-31T06:00:00Z"))
        self.assertEqual(account["windows"], [{"id": "budget", "label": "Budget", "used_percent": 25.0, "resets_at": "2026-12-31T06:00:00Z", "length_seconds": 2592000,
                                               "scope": "account"}])
        for duration, seconds in (("7d", 604800), ("12h", 43200), ("1mo", 2592000), ("2w", 1209600), ("90m", 5400), ("45s", 45)):
            with self.subTest(duration=duration):
                self.quota.reset()
                self.net.routes[INFO_URL] = llm_ok(max_budget=10, spend=1, budget_duration=duration)
                self.assertEqual(self.only(self.get())["windows"][0]["length_seconds"], seconds)
        for duration in (None, "", "soon", "30", "-5d", 7, "99999999999d"):
            with self.subTest(duration=duration):
                self.quota.reset()
                self.net.routes[INFO_URL] = llm_ok(max_budget=10, spend=1, budget_duration=duration)
                self.assertNotIn("length_seconds", self.only(self.get())["windows"][0], "an unknown length is not sent, never invented")

    def test_over_budget_is_a_full_bar_and_a_bad_budget_is_no_window(self):
        self.net.routes[INFO_URL] = llm_ok(max_budget=10, spend=25)
        account = self.only(self.get())
        self.assertEqual((account["windows"][0]["used_percent"], account["spend_usd"]), (100.0, 25.0))
        for budget in (0, -5, "100", True, None):
            with self.subTest(budget=budget):
                self.quota.reset()
                self.net.routes[INFO_URL] = llm_ok(max_budget=budget, spend=3)
                account = self.only(self.get())
                self.assertEqual((account["windows"], account["budget_usd"]), ([], None))

    def test_no_budget_gives_spend_only(self):
        self.net.routes[INFO_URL] = llm_ok(spend=3.12, max_budget=None, budget_duration=None, budget_reset_at=None)
        account = self.only(self.get())
        self.assertEqual((account["spend_usd"], account["budget_usd"], account["resets_at"], account["windows"]), (3.12, None, None, []))

    def test_an_alias_that_is_the_key_or_holds_it_is_not_sent(self):
        for alias in (KEY, "mine-" + KEY, KEY[:12], KEY[-10:], "   ", 5, None):
            with self.subTest(alias=alias):
                self.quota.reset()
                self.net.routes[INFO_URL] = llm_ok(key_alias=alias)
                response = self.get()
                self.assertEqual(self.only(response)["label"], "LiteLLM key")
                self.assertNotIn(KEY, response.text)
        self.quota.reset()
        self.net.routes[INFO_URL] = llm_ok(key_alias="sk")
        self.assertEqual(self.only(self.get())["label"], "sk", "a short alias that happens to be in the key is only a word")
        self.quota.reset()
        self.net.routes[INFO_URL] = llm_ok(key_alias="x" * 100)
        self.assertEqual(self.only(self.get())["label"], "x" * 60)

    def test_an_alias_with_a_piece_of_the_key_in_the_middle_or_at_the_end_is_not_sent(self):
        for alias in ("team-" + KEY[3:15], "team-" + KEY[-9:], KEY[2:11] + "-prod", "a" + KEY[4:12] + "z", "x" * 30 + KEY[5:14]):
            with self.subTest(alias=alias):
                self.quota.reset()
                self.net.routes[INFO_URL] = llm_ok(key_alias=alias)
                response = self.get()
                self.assertEqual(self.only(response)["label"], "LiteLLM key")
                for i in range(len(KEY) - 7):
                    self.assertNotIn(KEY[i:i + 8], response.text)

    def test_an_alias_with_a_seven_character_piece_of_the_key_is_kept(self):  # the boundary: 8 characters is a leak, 7 is a word
        alias = "team_" + KEY[3:10]
        self.net.routes[INFO_URL] = llm_ok(key_alias=alias)
        self.assertEqual(self.only(self.get())["label"], alias)

    def test_a_route_name_with_a_piece_of_the_key_is_dropped_and_a_short_piece_is_kept(self):
        self.model_cfg = {"providers": {"fine": {"base_url": BASE, "api_key": KEY}, "gw-" + KEY[3:12]: {"base_url": BASE, "api_key": KEY},
                                        "gw_" + KEY[3:10]: {"base_url": BASE, "api_key": KEY}}}
        response = self.get()
        self.assertEqual(self.only(response)["routes"], ["fine", "gw_" + KEY[3:10]])
        for i in range(len(KEY) - 8):
            self.assertNotIn(KEY[i:i + 9], response.text)

    def test_a_teamclaude_route_is_not_a_candidate_and_its_key_goes_nowhere_near_key_info(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456", "api_key": KEY}}
        self.net.routes["http://127.0.0.1:3456/teamclaude/quota"] = httpx.Response(404)
        self.net.routes["http://127.0.0.1:3456/teamclaude/status"] = httpx.Response(404)
        response = self.get()
        self.assertEqual(self.info_calls(), [], "no /key/info call for a TeamClaude route")
        self.assertIsNone(self.llm(response))
        self.assertEqual([r for r in self.net.requests if KEY in r.headers.get("authorization", "") and r.url.path == "/key/info"], [])

    def test_a_route_name_that_holds_the_key_is_dropped(self):
        self.model_cfg = {"providers": {"fine": {"base_url": BASE, "api_key": KEY}, "leak-" + KEY: {"base_url": BASE, "api_key": KEY}}}
        response = self.get()
        self.assertEqual(self.only(response)["routes"], ["fine"])
        self.assertNotIn(KEY, response.text)


class StockUrlKeysTest(LitellmCase):
    """A provider entry's URL is read the way stock reads it: ``api or url or base_url`` (the route resolver: hermes_cli/runtime_provider_custom.py:188, agent/agent_init.py:1437).
    The ``model`` section keeps ``base_url`` only: there stock reads ``api`` as an API KEY (runtime_provider_backends.py:240)."""

    API_KEY_IN_MODEL = "sk-MODELAPI-key-9876"

    def candidates(self):
        return self.litellm._candidates(self.model_cfg)

    def test_a_providers_entry_with_api_is_a_candidate(self):
        self.model_cfg = {"providers": {"gw": {"api": BASE, "api_key": "${LITELLM_API_KEY}"}}}
        self.assertEqual(self.only(self.get())["id"], account_id())
        self.assertEqual(len(self.info_calls()), 1)

    def test_a_providers_entry_with_url_is_a_candidate(self):
        self.model_cfg = {"providers": {"gw": {"url": BASE, "key_env": "LITELLM_API_KEY"}}}
        self.assertEqual(self.only(self.get())["id"], account_id())

    def test_a_custom_providers_entry_with_api_or_url_is_a_candidate(self):
        for field in ("api", "url"):
            with self.subTest(field):
                self.quota.reset()
                self.net.requests.clear()
                self.model_cfg = {"custom_providers": [{"name": "gw", field: BASE, "key_env": "LITELLM_API_KEY"}]}
                self.assertEqual(self.only(self.get())["id"], account_id())

    def test_api_wins_over_url_and_base_url_when_all_are_set(self):  # the route the bot really sends to: api or url or base_url
        self.model_cfg = {"providers": {"gw": {"api": BASE, "base_url": "https://other-base.example.test/v1", "url": "https://other-url.example.test/v1", "api_key": "${LITELLM_API_KEY}"}}}
        row = self.only(self.get())
        self.assertEqual(row["id"], account_id())
        self.assertEqual({r.url.host for r in self.net.requests}, {urlsplit(ORIGIN).hostname})
        self.assertEqual([c["base_urls"] for c in self.candidates()], [[BASE]])

    def test_api_wins_over_url_when_base_url_is_missing(self):
        self.model_cfg = {"providers": {"gw": {"api": BASE, "url": "https://other-url.example.test/v1", "api_key": "${LITELLM_API_KEY}"}}}
        self.only(self.get())
        self.assertEqual({r.url.host for r in self.net.requests}, {urlsplit(ORIGIN).hostname})

    def test_url_wins_over_base_url_when_api_is_missing(self):
        self.model_cfg = {"providers": {"gw": {"url": BASE, "base_url": "https://other-base.example.test/v1", "api_key": "${LITELLM_API_KEY}"}}}
        self.only(self.get())
        self.assertEqual({r.url.host for r in self.net.requests}, {urlsplit(ORIGIN).hostname})

    def test_base_url_is_read_when_api_and_url_are_missing(self):
        self.model_cfg = {"providers": {"gw": {"base_url": BASE, "api_key": "${LITELLM_API_KEY}"}}}
        self.only(self.get())

    def test_a_first_value_that_is_refused_is_not_replaced_by_the_next(self):  # stock takes the first set value; so do we, and a refused one is no candidate
        self.model_cfg = {"providers": {"gw": {"api": "https://u:pw@gw.example.test/v1", "url": BASE, "base_url": BASE, "api_key": "${LITELLM_API_KEY}"}}}
        self.assertIsNone(self.llm(self.get()))
        self.assertEqual(self.net.requests, [])

    def test_the_model_section_never_reads_api_as_a_url(self):
        for name, model in {
            "api holds a key": {"provider": "custom", "api": self.API_KEY_IN_MODEL},
            "api holds a url-shaped value and a key is set": {"provider": "custom", "api": BASE, "api_key": "${LITELLM_API_KEY}"},
            "url is not read either": {"provider": "custom", "url": BASE, "api_key": "${LITELLM_API_KEY}"},
        }.items():
            with self.subTest(name):
                self.quota.reset()
                self.net.requests.clear()
                self.model_cfg = {"model": model}
                self.assertEqual(self.candidates(), [])
                response = self.get()
                self.assertIsNone(self.llm(response))
                self.assertEqual(self.net.requests, [])
                self.assertNotIn(self.API_KEY_IN_MODEL, response.text)
                self.assertNotIn(BASE, response.text)

    def test_the_model_apis_value_is_in_no_answer_label_or_base_urls(self):
        # the model section's `api` is a key; a providers route on the same host with its own key must not carry it anywhere
        self.model_cfg = {"model": {"provider": "custom", "api": self.API_KEY_IN_MODEL},
                          "providers": {"gw": {"api": BASE, "api_key": "${LITELLM_API_KEY}"}}}
        response = self.get()
        self.only(response)
        self.assertNotIn(self.API_KEY_IN_MODEL, response.text)
        for cand in self.candidates():
            self.assertNotIn(self.API_KEY_IN_MODEL, json.dumps({k: v for k, v in cand.items() if k != "key"}))
        self.assertEqual({r.headers["authorization"] for r in self.net.requests}, {"Bearer " + KEY})

    def test_an_api_holding_userinfo_is_refused(self):
        for field in ("api", "url"):
            with self.subTest(field):
                self.quota.reset()
                self.net.requests.clear()
                self.model_cfg = {"providers": {"gw": {field: "https://user:secret@gw.example.test/v1", "api_key": "${LITELLM_API_KEY}"},
                                                "clean": {field: "https://other.example.test/v1", "api_key": "${LITELLM_API_KEY}"}}}
                self.assertEqual([c["base_urls"] for c in self.candidates()], [["https://other.example.test/v1"]], "the clean sibling is a candidate (red before the fix), the userinfo one is not")
                self.net.routes["https://other.example.test/key/info"] = llm_ok()
                self.get()
                self.assertEqual({r.url.host for r in self.net.requests}, {"other.example.test"}, "nothing goes to the host that had userinfo")
                self.assertNotIn("secret", " ".join(str(r.url) for r in self.net.requests))

    def test_an_api_that_is_not_http_or_has_a_query_is_handled_like_a_base_url(self):
        self.model_cfg = {"providers": {"ftp": {"api": "ftp://gw.example.test/v1", "api_key": "${LITELLM_API_KEY}"},
                                        "unset": {"api": "${ACME_GATEWAY_BASE_URL}", "api_key": "${LITELLM_API_KEY}"},
                                        "q": {"api": BASE + "?token=abc#frag", "api_key": "${LITELLM_API_KEY}"}}}
        found = self.candidates()
        self.assertEqual([c["base_urls"] for c in found], [[BASE]], "only the http(s) one, query and fragment dropped, the unexpanded placeholder refused")

    def test_a_nick_shaped_config_gives_exactly_one_candidate(self):
        # providers.acme-gateway: {api: <expanded base url>, key_env: ...}, fake values; a model section beside it that is a plain native route
        self.env["ACME_GATEWAY_API_KEY"] = KEY
        self.model_cfg = {"model": {"provider": "openai-codex", "default": "gpt-5"},
                          "providers": {"acme-gateway": {"name": "Acme", "api": BASE, "key_env": "ACME_GATEWAY_API_KEY", "default_model": "x"}}}
        found = self.candidates()
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["origin"], found[0]["routes"], found[0]["base_urls"]), (ORIGIN, ["acme-gateway"], [BASE]))
        row = self.only(self.get())
        self.assertEqual(row["id"], account_id())
        self.assertEqual(len(self.info_calls()), 1)
        self.assertEqual(len(self.net.requests), 1)


class FloorAndStaleTest(LitellmCase):
    def test_refresh_x10_in_60_s_is_one_request_per_candidate_and_300_s_floor(self):
        for _ in range(10):
            self.get(refresh=1)
            self.clock.advance(6)
        self.assertEqual(len(self.info_calls()), 1)
        self.clock.advance(250)  # 310 s after the read
        self.get(refresh=1)
        self.assertEqual(len(self.info_calls()), 2)
        self.clock.advance(299)
        self.get()
        self.assertEqual(len(self.info_calls()), 2, "299 s after the read: still the floor")

    def test_the_floor_holds_after_a_failure_too(self):
        self.net.routes[INFO_URL] = httpx.Response(503, text=BODY_MARK)
        for _ in range(5):
            self.get(refresh=1)
            self.clock.advance(10)
        self.assertEqual(len(self.info_calls()), 1)

    def test_a_failed_read_after_a_good_one_is_stale_with_fixed_text_and_six_hours_later_gone(self):
        self.get()
        self.clock.advance(301)
        self.net.routes[INFO_URL] = httpx.Response(500, text=BODY_MARK + KEY)
        response = self.get()
        account = self.only(response)
        self.assertEqual((account["state"], account["spend_usd"]), ("stale", 41.8), "the last numbers stay")
        self.assertEqual(account["reason"], "LiteLLM key usage not readable: HTTP 500 Internal Server Error.")
        self.assertEqual(account["reason"].count("."), 1)
        self.assertNotIn(BODY_MARK, response.text)
        self.assertEqual(self.llm(response)["state"], "stale")
        self.clock.advance(6 * 3600)
        self.assertIsNone(self.llm(self.get()), "after six hours the old numbers are dropped")

    def test_a_dripping_upstream_is_cut_at_the_total_limit_and_holds_quota_no_longer(self):
        import time
        self.litellm.TIMEOUT_SECONDS = 0.6
        self.addCleanup(setattr, self.litellm, "TIMEOUT_SECONDS", 5.0)
        self.net.routes[INFO_URL] = drip_response(pause=0.25)
        began = time.monotonic()
        response = self.get()
        self.assertLess(time.monotonic() - began, 1.2, "5 s in total, not 5 s per read")
        self.assertIsNone(self.llm(response), "a first read that fails is no row")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(KEY, response.text)

    def test_a_silent_upstream_is_cut_at_the_total_limit_even_with_no_byte_at_all(self):
        import time
        self.litellm.TIMEOUT_SECONDS = 0.5
        self.addCleanup(setattr, self.litellm, "TIMEOUT_SECONDS", 5.0)
        self.net.routes[INFO_URL] = lambda request: time.sleep(2) or llm_ok()
        began = time.monotonic()
        response = self.get()
        self.assertLess(time.monotonic() - began, 1.2)
        self.assertIsNone(self.llm(response))

    def test_the_body_loop_checks_the_deadline_per_chunk_and_never_reads_the_next_chunk(self):  # pins litellm.py's `if time.monotonic() > deadline`
        import time
        read = []

        def body():
            for chunk in (b"{", b" ", b" "):
                read.append(chunk)
                yield chunk
        self.net.routes[INFO_URL] = lambda request: httpx.Response(200, content=body())
        with self.assertRaises(self.quota._Unreadable) as caught:
            self.litellm._fetch(ORIGIN, KEY, time.monotonic() - 1)  # a deadline that has already passed
        self.assertEqual(caught.exception.detail, self.litellm.TOO_SLOW)
        self.assertEqual(read, [b"{"], "the second chunk was never read")

    def test_a_dripping_upstream_after_a_good_read_is_stale_with_fixed_text(self):
        self.get()
        self.clock.advance(301)
        self.litellm.TIMEOUT_SECONDS = 0.6
        self.addCleanup(setattr, self.litellm, "TIMEOUT_SECONDS", 5.0)
        self.net.routes[INFO_URL] = drip_response(pause=0.25)
        account = self.only(self.get())
        self.assertEqual((account["state"], account["reason"]), ("stale", "LiteLLM key usage not readable: LiteLLM did not answer in time."))

    def test_a_first_failed_read_is_no_row(self):
        for answer in (httpx.Response(500, text=BODY_MARK), httpx.Response(429), httpx.Response(302, headers={"location": "http://evil.test/"}),
                       httpx.Response(200, content=b"x" * (70 * 1024)), httpx.Response(200, text="NaN")):
            with self.subTest(status=answer.status_code):
                self.quota.reset()
                self.net.routes[INFO_URL] = answer
                self.assertIsNone(self.llm(self.get()))
        self.assertNotIn("evil.test", {r.url.host for r in self.net.requests})

    def test_a_response_over_64_kb_is_refused_even_when_it_looks_right(self):
        self.net.routes[INFO_URL] = json_response(key_info(key_alias="a" * 70_000))
        self.assertIsNone(self.llm(self.get()))

    def test_reset_forgets_the_cache(self):
        self.get()
        self.quota.reset()
        self.get()
        self.assertEqual(len(self.info_calls()), 2)


class NeverTest(LitellmCase):
    """Spies across every /quota path: fresh, refresh, floor, 401, 404, 500, a transport error, bad JSON, stale."""

    FAILURES = (("401", httpx.Response(401, json={"error": KEY})), ("404", httpx.Response(404, text=KEY + BODY_MARK)),
                ("500 with the key in the body", httpx.Response(500, text=KEY + BODY_MARK)),
                ("bad json", httpx.Response(200, text="{" + KEY)),
                ("transport", lambda request: (_ for _ in ()).throw(httpx.ConnectError("boom " + KEY))),
                ("timeout", lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow " + KEY))),
                ("wrong shape", json_response({"key": KEY, "info": {"spend": "x", "status": "active"}})))

    def run_all(self, refresh):
        """Every path of one /quota: fresh, inside the floor, and each failure on a cold cache and after a good read (stale). Returns the requests seen and every answer text."""
        seen = []
        texts = []
        real = httpx.Client.send

        def watch(client, request, **kw):
            seen.append((request.method, request.url.path, request.url.query, request.content))
            return real(client, request, **kw)

        def no_socket(*a, **k):
            raise AssertionError("a connection outside the stub client")

        def poll(name):
            with mock.patch.object(httpx.Client, "send", watch), mock.patch.object(socket.socket, "connect", no_socket):
                response = self.get(refresh=1) if refresh else self.get()
            texts.append((name, response.text))

        self.net.routes[INFO_URL] = llm_ok(key_alias=ALIAS, max_budget=10, budget_duration="1d")
        poll("fresh")
        poll("inside the floor")
        for name, answer in self.FAILURES:
            for cold in (True, False):
                self.quota.reset()
                if not cold:
                    self.net.routes[INFO_URL] = llm_ok(key_alias=ALIAS)
                    poll(name + " (setup)")
                    self.clock.advance(400)
                self.net.routes[INFO_URL] = answer
                poll(name + (" cold" if cold else " after a good read"))
        return seen, texts

    def test_never_calls_global_or_post(self):
        seen, _texts = self.run_all(refresh=True)
        self.assertGreaterEqual(len(seen), 20)
        self.assertEqual({call[0] for call in seen}, {"GET"})
        self.assertEqual({call[1] for call in seen}, {"/key/info"}, "every request of the whole /quota is one GET of /key/info: nothing else goes out here")
        self.assertEqual({call[2] for call in seen}, {b""}, "no query")
        self.assertEqual({call[3] for call in seen}, {b""}, "no body")
        for forbidden in ("/global", "/spend", "/user/info", "/key/generate", "/key/update", "/key/delete", "/health", "/model", "reveal"):
            self.assertFalse([c for c in seen if forbidden in c[1]], forbidden)

    def test_never_a_master_key_or_admin_route_when_a_second_key_is_configured(self):
        self.env["MASTER"] = "sk-master-key"
        self.model_cfg = {"providers": {"a": {"base_url": BASE, "api_key": "${LITELLM_API_KEY}"}}}
        self.get()
        self.assertEqual({r.headers["authorization"] for r in self.net.requests}, {"Bearer " + KEY}, "only the route's own key, nothing from the environment at large")
        self.assertNotIn("MASTER", self.env_asked, "no other variable is read for LiteLLM")

    def test_key_never_in_answer_or_logs(self):
        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage() + " " + str(record.args) + " " + repr(record.exc_info))
        handler = Catch(level=logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, handler)
        self.addCleanup(root.setLevel, old_level)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            _seen, texts = self.run_all(refresh=False)
            usage_text = json.dumps(self.litellm.read("default")) if self.litellm is not None else ""
        self.assertGreaterEqual(len(texts), 20)
        for name, text in texts:
            self.assertNotIn(KEY, text, name)
            self.assertNotIn(sha(KEY), text, name)
            self.assertNotIn(BODY_MARK, text, name)
        self.assertNotIn(KEY, usage_text)
        self.assertEqual({r.url.host for r in self.net.requests}, {"llm.example.com"}, "the key is sent to its own host and only there")
        self.assertEqual({r.headers["authorization"] for r in self.net.requests}, {"Bearer " + KEY})
        joined = " ".join(records) + out.getvalue() + err.getvalue()
        self.assertNotIn(KEY, joined)
        self.assertNotIn(ALIAS, joined)
        self.assertEqual(out.getvalue() + err.getvalue(), "", "nothing printed")
        self.assertEqual([r for r in records if "litellm" in r.lower()], [], "the LiteLLM reader logs nothing")
        # the key sits in a local for the call only: not an attribute of any module-level cache
        for holder in (self.litellm, self.quota):
            for name, value in vars(holder).items():
                if isinstance(value, (dict, list, set, tuple)):
                    self.assertNotIn(KEY, repr(value), f"{holder.__name__}.{name} keeps the raw key")

    def test_error_text_is_fixed_text(self):
        self.get()
        self.clock.advance(301)
        reasons = set()
        for answer in (httpx.Response(500, text=KEY), lambda request: (_ for _ in ()).throw(httpx.ConnectError("secret " + KEY)),
                       httpx.Response(200, text="not json " + KEY)):
            self.net.routes[INFO_URL] = answer
            self.clock.advance(301)
            reasons.add(self.only(self.get())["reason"])
        self.assertEqual(reasons, {"LiteLLM key usage not readable: HTTP 500 Internal Server Error.", "LiteLLM key usage not readable: ConnectError.",
                                   "LiteLLM key usage not readable: answer is not JSON."})


class UsageMergeTest(UsageCase):
    """D13: a ``by_route`` row belongs to a key when its normalised ``billing_base_url`` equals the key's ``base_url``; provider names are never compared."""

    def setUp(self):
        super().setUp()
        api = self.api
        self.litellm = sys.modules.get("positronick_litellm")
        self.env = {"LITELLM_API_KEY": KEY}
        self.model_cfg = providers(**{"litellm-gateway": BASE})
        self.net.routes[INFO_URL] = llm_ok(key_alias=ALIAS)
        for module, name, value in ((self.quota, "_env_value", lambda n: self.env.get(n, "")),):
            old = getattr(module, name)
            setattr(module, name, value)
            self.addCleanup(setattr, module, name, old)

    def rows(self, body):
        return body["by_route"]

    def detect(self):
        """What the plugin API's litellm module detects for the profile (a failed assertion, not an error, on a plugin without it)."""
        self.assertIsNotNone(self.litellm, "litellm.py is loaded with the plugin API")
        return self.litellm.read("default")

    def test_by_route_rows_merged_by_base_url_not_provider(self):  # a gateway: the same route recorded as `custom` and as `custom:litellm-gateway`
        accounts = self.detect()
        self.assertEqual([a["id"] for a in accounts], [account_id()])
        wanted = account_id()
        self.add(provider="custom", base_url=BASE, model="gpt-x", t_in=100, t_out=1)
        self.add(provider="custom:litellm-gateway", base_url="HTTPS://LLM.example.com/v1/", model="gpt-x", t_in=200, t_out=2)
        self.add(provider="custom:litellm-gateway", base_url="https://other.example.test/v1", model="gpt-x", t_in=300, t_out=3)  # same provider name, another host
        self.add(provider="litellm-gateway", base_url="", model="gpt-x", t_in=400, t_out=4)  # the name alone is nothing
        self.add(provider="custom", base_url="", model="gpt-x", t_in=500, t_out=5)  # an empty base URL is never merged
        self.add(provider="custom", base_url=BASE + "/other", model="gpt-x", t_in=600, t_out=6)  # same host, another path
        body = self.ok()
        keyed = [r for r in self.rows(body) if r.get("litellm_key")]
        self.assertEqual(sorted((r["provider"], r["tokens"]["input"]) for r in keyed), [("custom", 100), ("custom:litellm-gateway", 200)])
        self.assertEqual({r["litellm_key"] for r in keyed}, {wanted})
        unkeyed = sorted((r["provider"], r["tokens"]["input"]) for r in self.rows(body) if "litellm_key" not in r)
        self.assertEqual(unkeyed, [("custom", 1100), ("custom:litellm-gateway", 300), ("litellm-gateway", 400)], "the two unmatched `custom` groups stay one row, as before")

    def test_the_same_provider_with_a_matching_and_a_non_matching_url_stays_two_rows(self):
        self.detect()
        self.add(provider="custom", base_url=BASE, model="gpt-x", t_in=100, t_out=1)
        self.add(provider="custom", base_url="https://elsewhere.test/v1", model="gpt-x", t_in=900, t_out=9)
        rows = self.rows(self.ok())
        self.assertEqual(sorted((r["tokens"]["input"], r.get("litellm_key")) for r in rows), [(100, account_id()), (900, None)])

    def test_no_detected_key_no_field(self):
        self.model_cfg = {}
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.assertEqual([r for r in self.rows(self.ok()) if "litellm_key" in r], [])
        self.assertEqual(self.net.requests, [], "no candidate, no request")

    def test_usage_before_any_quota_has_no_key_and_makes_no_request(self):
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.assertEqual([r for r in self.rows(self.ok()) if "litellm_key" in r], [], "an empty cache: no field, filled in after a /quota")
        self.assertEqual(self.net.requests, [], "/usage never calls LiteLLM")
        self.detect()  # what a /quota does
        self.usage.reset()
        self.assertEqual([r["litellm_key"] for r in self.rows(self.ok()) if "litellm_key" in r], [account_id()], "a warm cache: the field is set")
        self.usage.reset()
        self.ok()
        self.quota.build_answer("default", refresh=True)
        self.assertEqual(len(self.net.calls(INFO_URL)), 1, "one GET in all: /usage added none, and the 300 s floor stands")

    def test_usage_with_a_silent_or_dripping_litellm_is_fast_and_asks_nothing(self):
        import time
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        for name, answer in (("silent", lambda request: time.sleep(2) or llm_ok()), ("drip", drip_response())):
            with self.subTest(name):
                self.net.routes[INFO_URL] = answer
                self.net.requests.clear()
                self.usage.reset()
                began = time.monotonic()
                body = self.ok()
                self.assertLess(time.monotonic() - began, 0.2)
                self.assertEqual(self.net.requests, [], "no network call from /usage")
                self.assertEqual([r for r in self.rows(body) if "litellm_key" in r], [])

    def test_usage_never_reads_the_config_or_the_key(self):
        self.detect()
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.env_asked = []
        old = self.quota._env_value
        asked = []
        self.quota._env_value = lambda name: asked.append(name) or old(name)
        self.addCleanup(setattr, self.quota, "_env_value", old)
        self.usage.reset()
        self.ok()
        self.assertEqual(asked, [], "/usage resolves no key")

    def test_a_row_with_no_base_url_is_never_merged_even_when_a_key_is_detected(self):
        self.detect()
        self.add(provider="litellm-gateway", base_url="", model="gpt-x")
        self.assertEqual([r for r in self.rows(self.ok()) if "litellm_key" in r], [])
        self.assertEqual(len(self.net.calls(INFO_URL)), 1)

    def test_a_key_not_known_to_litellm_gives_no_field(self):
        self.net.routes[INFO_URL] = httpx.Response(401, json={})
        self.assertEqual(self.detect(), [])
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.assertEqual([r for r in self.rows(self.ok()) if "litellm_key" in r], [])

    def test_a_stale_key_still_names_its_rows_and_a_gone_one_does_not(self):
        self.detect()
        self.clock.advance(301)
        self.net.routes[INFO_URL] = httpx.Response(500)
        self.assertEqual(self.detect()[0]["state"], "stale")
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.assertEqual([r["litellm_key"] for r in self.rows(self.ok()) if "litellm_key" in r], [account_id()])
        self.clock.advance(6 * 3600 + 400)
        self.usage.reset()
        self.assertEqual([r for r in self.rows(self.ok()) if "litellm_key" in r], [])

    def test_a_clock_moved_back_by_more_than_6_h_keeps_the_key(self):  # a negative age is not an old one
        self.detect()
        self.add(provider="custom", base_url=BASE, model="gpt-x")
        self.clock.advance(-7 * 3600)
        self.assertEqual(self.litellm.keys_by_base_url("default"), {"https://llm.example.com/v1": account_id()})
        self.usage.reset()
        self.assertEqual([r["litellm_key"] for r in self.rows(self.ok()) if "litellm_key" in r], [account_id()])


if __name__ == "__main__":
    unittest.main()
