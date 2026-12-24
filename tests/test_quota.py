"""Quota Q1 (spec t_8e347a6f section 7): GET /quota answers the subscription numbers of Claude, SuperGrok and ChatGPT/Codex.

Nothing here reaches the network or uses a login: every upstream is the stub of ``fetch_account_usage`` / ``resolve_xai_http_credentials`` or an
httpx mock transport that fails the test on any URL it was not told about. The clock is a fake one.

Run: HERMES_HOME=<temp> PYTHONPATH=~/.hermes/hermes-agent <hermes python> -m unittest discover -s tests -p 'test_quota.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import os
import pathlib
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ.setdefault("POSITRONICK_PROXY", "off")

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "/api/plugins/positronick"
TOKEN = "xai-STUB-TOKEN-0123456789-do-not-leak"
CODEX_TOKEN = "codex-STUB-TOKEN-do-not-leak"
BODY_MARK = "UPSTREAM-BODY-SECRET-TEXT"

GROK_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
TC_URL = "http://127.0.0.1:3456/teamclaude/quota"
TC_STATUS_URL = "http://127.0.0.1:3456/teamclaude/status"  # Q2: login health, read inside the same poll as TC_URL
API_KEY_REASON = "Anthropic account limits are only available for OAuth-backed Claude accounts."
TC_GOOD = {"aggregate": {"weeklyShared": {"utilization": 0.24, "nextResetAt": 1797498000160}, "fiveHour": None}}

# The shape of pi-supergrok-usage's samples/grok-billing.json as the spec describes it (config.creditUsagePercent, config.currentPeriod,
# productUsage, prepaidBalance). Rebuilt from the spec, not copied: that repo was not reachable from this card.
GROK_BILLING = {
    "config": {
        "creditUsagePercent": 1,
        "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-08-17T17:33:48Z", "end": "2026-08-24T17:33:48Z"},
    },
    "productUsage": [{"product": "GROK_BUILD", "usagePercent": 1}],
    "prepaidBalance": {"amount": "0"},
}


def load_api():
    name = "positronick_plugin_api"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def snapshot(provider="openai-codex", windows=(), plan=None, identity=None, unavailable_reason=None):
    """What agent.account_usage.AccountUsageSnapshot carries, as far as the plugin reads it."""
    return SimpleNamespace(provider=provider, source="stub", plan=plan, identity=identity, unavailable_reason=unavailable_reason,
                           windows=tuple(windows), details=(), raw={"token": CODEX_TOKEN})


def window(label, used, reset=None, scope="account"):
    return SimpleNamespace(label=label, used_percent=used, reset_at=reset, scope=scope, detail=None)


class FakeClock:
    def __init__(self, start=1_797_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Net:
    """An httpx mock transport that records every request and fails the test on an URL nobody registered."""

    def __init__(self):
        self.routes = {}
        self.requests = []

    def handler(self, request):
        self.requests.append(request)
        key = str(request.url)
        if key not in self.routes:
            raise AssertionError(f"unexpected upstream call: {key}")
        answer = self.routes[key]
        return answer(request) if callable(answer) else answer

    def factory(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)

    def calls(self, url=None):
        return [r for r in self.requests if url is None or str(r.url) == url]


def json_response(payload, status=200):
    return httpx.Response(status, json=payload)


_MISSING = object()
CLAUDE_OWNED_TOKEN = "sk-ant-oat-FIXTURE-OWNED"


def claude_row(key, token, **over):
    """One owned Claude login as ``quota._default_claude_accounts`` builds it."""
    row = {"key": key, "label": None, "token": token, "status": None, "status_at": None, "status_reason": None, "reset_at": None, "inherited": False, "dead": False}
    row.update(over)
    return row


def xai_account(key, token, **over):
    """One SuperGrok login as ``quota._default_xai_accounts`` builds it (A2)."""
    row = {"key": key, "label": None, "token": token, "sub": None, "email": None, "status": None, "status_at": None, "status_reason": None, "reset_at": None,
           "inherited": False, "dead": False}
    row.update(over)
    return row


def codex_account(key, principal, **over):
    """One Codex login as ``quota._default_codex_accounts`` builds it (A2): no token, a principal, an email claim."""
    row = {"key": key, "label": None, "principal": principal, "email": None, "status": None, "status_at": None, "status_reason": None, "inherited": False, "dead": False}
    row.update(over)
    return row


class QuotaCase(unittest.TestCase):
    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ("HERMES_PROFILE_NAME", "HERMES_PROFILE")}
        os.environ["HERMES_PROFILE_NAME"] = "default"  # the profile this route serves, whatever the runner's own env says
        os.environ.pop("HERMES_PROFILE", None)
        self.addCleanup(self._restore_env)
        self.api = load_api()
        self.quota = self.api.quota
        self.addCleanup(self.quota.reset)
        self.quota.reset()
        self.clock = FakeClock()
        self.net = Net()
        self.usage_calls = []
        self.usage = {}  # provider -> snapshot | Exception | None
        self.xai_rows = []  # the SuperGrok logins as ``quota._default_xai_accounts`` builds them (A2): none unless a test calls login_xai()
        self.codex_rows = []  # the Codex logins as ``quota._default_codex_accounts`` builds them (A2)
        self.codex_credential = {"token": CODEX_TOKEN, "base_url": None, "principal": None}  # the login ``quota._default_codex_credential`` hands the fetcher (None: no Codex login)
        self.codex_calls = []  # api_key / base_url / read_only of every CODEX fetcher call, in order
        self.model_cfg = {}
        self.present = {}  # provider -> {name: bool}: the stub of the local credential presence check (a fingerprint of booleans)
        self.claude_owned = {"pool": True}  # the HERMES-OWNED Claude credentials (0.8.1, M3): the default is "has one", so the stock fetcher is called
        self.claude_token = CLAUDE_OWNED_TOKEN  # the owned token handed to stock explicitly (None: nothing owned, no fetcher call)
        self.claude_rows = None  # a list of claude_row(...) dicts: the owned logins in the order stock serves them (None: the one row of claude_token)
        self.fetch_keys = []  # the api_key of every ANTHROPIC fetcher call, in order (None: no explicit key)
        self.presence_calls = []
        self.warn = {}  # provider -> number | Exception | None (the stub of the stock policy lookup)
        self.patches = {
            "_clock": self.clock,
            "_client_factory": self.net.factory,
            "_usage_fetcher": self._fetch,
            "_xai_accounts": lambda: [dict(r) for r in self.xai_rows],
            "_codex_accounts": lambda: [dict(r) for r in self.codex_rows],
            "_codex_credential": lambda: dict(self.codex_credential) if self.codex_credential is not None else None,
            "_xai_headers": lambda: {"x-grok-client-mode": "cli", "x-grok-client-version": "1.0.4"},
            "_read_config": lambda: self.model_cfg,
            "_warn_percent": self._warn_percent,
            "_presence": self._presence,
            "_claude_owned": lambda: dict(self.claude_owned),
            "_claude_accounts": self._claude_accounts,
            "_process_route": lambda cfg: None,  # 0.9.0: no external-process Claude route unless a test names one
        }
        for name, value in self.patches.items():
            old = getattr(self.quota, name, _MISSING)  # a seam that an older quota.py lacks (the 0.8.1 tests run red on it, not as an import error)
            setattr(self.quota, name, value)
            self.addCleanup(setattr if old is not _MISSING else delattr, *((self.quota, name, old) if old is not _MISSING else (self.quota, name)))
        app = FastAPI()
        app.include_router(self.api.router, prefix=BASE)
        self.http = TestClient(app)

    def _restore_env(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # stubs -------------------------------------------------------------------------------------------------------------
    def _fetch(self, provider, on_error, api_key=None, base_url=None, read_only=False):
        self.usage_calls.append(provider)
        if provider == "anthropic":
            self.fetch_keys.append(api_key)
        elif provider == "openai-codex":
            self.codex_calls.append({"api_key": api_key, "base_url": base_url, "read_only": read_only})
        answer = self.usage.get(provider)
        if isinstance(answer, Exception):
            on_error(answer)
            return None
        return answer

    def _claude_accounts(self):
        """The stub of the owned-login list: one row for ``claude_token`` (None: nothing owned), or the rows a test put in ``claude_rows``."""
        if self.claude_rows is not None:
            return [dict(r) for r in self.claude_rows]
        return [] if self.claude_token is None else [claude_row("r1", self.claude_token)]

    def claude_calls(self):
        return [c for c in self.usage_calls if c == "anthropic"]

    def _presence(self, provider):
        self.presence_calls.append(provider)
        return dict(self.present.get(provider, {}))

    def _warn_percent(self, provider):
        answer = self.warn.get(provider)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def login_xai(self):
        self.xai_rows = [xai_account("x1", TOKEN)]

    def get(self, **params):
        return self.http.get(f"{BASE}/quota", params=params)

    def row(self, response, provider_id):
        self.assertEqual(response.status_code, 200, response.text)
        rows = {row["id"]: row for row in response.json()["providers"]}
        return rows[provider_id]


class ShapeTest(QuotaCase):
    def test_always_three_providers_in_fixed_order_with_the_d4_keys(self):
        body = self.get().json()
        self.assertEqual([p["id"] for p in body["providers"]], ["anthropic", "xai-oauth", "openai-codex"])
        self.assertEqual([p["label"] for p in body["providers"]], ["Claude", "SuperGrok", "ChatGPT / Codex"])
        self.assertEqual(set(body), {"profile", "fetched_at", "providers"})
        self.assertRegex(body["fetched_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        for p in body["providers"]:
            self.assertEqual(set(p), {"id", "label", "connected", "source", "account_key", "plan", "windows", "as_of", "state", "reason", "login", "warn_used_percent", "accounts"})
            self.assertEqual(p["accounts"], [])
            self.assertEqual(p["login"], {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None})
            self.assertIsNone(p["warn_used_percent"], "no policy declared by the stub: null")

    def test_nothing_connected_means_not_connected_and_no_windows(self):
        for p in self.get().json()["providers"]:
            self.assertEqual((p["connected"], p["state"], p["windows"], p["source"], p["as_of"]), (False, "not_connected", [], None, None))
        self.assertEqual(self.net.requests, [])

    def test_profile_is_the_one_the_route_serves(self):
        self.assertEqual(self.get().json()["profile"], "default")


class ClaudeTest(QuotaCase):
    def tc(self, payload=None, status=200):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        self.net.routes[TC_URL] = json_response(payload, status) if payload is not None else httpx.Response(status, text="nope")
        self.net.routes[TC_STATUS_URL] = json_response({"accounts": []})  # Q2: the login-health read of the same poll

    def test_teamclaude_aggregate_gives_one_week_window_and_no_five_hour(self):
        self.tc({"accounts": [], "aggregate": {"weeklyShared": {"utilization": 0.24, "nextResetAt": 1797498000160}, "fiveHour": None}})
        row = self.row(self.get(), "anthropic")
        self.assertEqual(row["windows"], [{"id": "week", "label": "Week", "used_percent": 24.0, "resets_at": "2026-12-17T09:00:00Z", "scope": "account"}])
        self.assertEqual((row["state"], row["connected"], row["source"], row["account_key"]), ("ok", True, "teamclaude", "teamclaude@127.0.0.1:3456"))
        self.assertEqual(self.usage_calls.count("anthropic"), 0, "a TeamClaude route never calls Hermes's fetcher")
        self.assertEqual([str(r.url) for r in self.net.requests], [TC_STATUS_URL, TC_URL])
        request = self.net.requests[1]
        self.assertEqual(request.method, "GET")
        self.assertEqual(set(request.headers) - {"host", "accept", "accept-encoding", "connection", "user-agent"}, set(), "no key, no cookie")

    def test_teamclaude_model_windows_are_model_scoped_and_ordered(self):
        self.tc({"aggregate": {"fiveHour": {"utilization": 0.5, "nextResetAt": 1797498000000}, "weeklyShared": {"utilization": 1.5},
                               "weeklySonnet": {"utilization": 0.1}, "weeklyFable": {"utilization": 0}, "weeklyOpus": {"utilization": 0.9}}})
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(w["id"], w["used_percent"], w["scope"]) for w in row["windows"]],
                         [("five_hour", 50.0, "account"), ("week", 100.0, "account"), ("sonnet_week", 10.0, "model"), ("fable_week", 0.0, "model")])
        self.assertIsNone(row["windows"][1]["resets_at"])

    def test_behind_teamclaude_a_wrong_or_failed_answer_is_a_failed_read_and_stock_is_never_asked(self):
        cases = ({"nothing": 1}, {"aggregate": "x"}, {"aggregate": {"fiveHour": None}})
        for payload in cases:
            self.quota.reset()
            self.usage_calls.clear()
            self.tc(payload)
            self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])  # stock WOULD answer: it must not be asked
            row = self.row(self.get(), "anthropic")
            self.assertEqual((row["state"], row["windows"]), ("unknown", []), payload)
            self.assertTrue(row["reason"].startswith("Claude usage not readable: "), row["reason"])
            self.assertEqual(self.claude_calls(), [], "a TeamClaude route never falls back to stock")
        self.quota.reset()
        self.tc(None, status=500)
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["reason"]), ("unknown", "Claude usage not readable: HTTP 500 Internal Server Error"))
        self.assertEqual(self.quota.last_failure("default", "anthropic")["status"], 500)
        self.assertEqual(self.claude_calls(), [])

    def _good_then_down(self, down):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])  # stock would answer 48 %: it is never asked on this route
        self.tc({"aggregate": {"weeklyShared": {"utilization": 0.24, "nextResetAt": 1797498000160}, "fiveHour": None}})
        first = self.row(self.get(), "anthropic")
        self.assertEqual(first["state"], "ok")
        self.clock.advance(301)
        self.net.routes[TC_URL] = down
        second = self.row(self.get(), "anthropic")
        self.assertEqual((second["state"], second["connected"], second["source"]), ("stale", True, "teamclaude"))
        self.assertEqual((second["windows"], second["as_of"]), (first["windows"], first["as_of"]))
        self.assertEqual(second["windows"][0]["used_percent"], 24.0)
        self.assertEqual(self.claude_calls(), [], "stock is not a fallback after a TeamClaude failure")
        return second

    def test_teamclaude_down_after_a_good_read_is_stale_with_the_old_numbers(self):
        def refuse(request):
            raise httpx.ConnectError("refused " + TOKEN)
        second = self._good_then_down(refuse)
        self.assertEqual(second["reason"], "Claude usage not readable: ConnectError")
        self.assertNotIn(TOKEN, json.dumps(second))

    def test_teamclaude_503_after_a_good_read_is_stale_with_the_old_numbers(self):
        second = self._good_then_down(httpx.Response(503, text=BODY_MARK))
        self.assertEqual(second["reason"], "Claude usage not readable: HTTP 503 Service Unavailable")
        self.assertEqual(self.quota.last_failure("default", "anthropic")["status"], 503)

    def test_teamclaude_wrong_shape_after_a_good_read_is_stale(self):
        second = self._good_then_down(json_response({"aggregate": "x"}))
        self.assertEqual(second["reason"], "Claude usage not readable: unexpected answer shape")

    # -- Q1b round 2: route first, then source -----------------------------------------------------------------------------------
    def test_loopback_route_with_a_stock_that_would_answer_48_gives_teamclaude_and_stock_is_called_0_times(self):
        self.tc(TC_GOOD)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)], plan="Max")
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["source"], row["windows"][0]["used_percent"]), ("ok", "teamclaude", 24.0))
        self.assertEqual((self.claude_calls(), len(self.net.requests)), ([], 2))

    def test_loopback_route_with_a_cc_proxy_key_in_the_env_never_reaches_stock(self):  # QA probe A: stock counts a ``cc-`` key as OAuth and sends it to Anthropic
        self.tc(TC_GOOD)
        sent = []
        self.quota._usage_fetcher = lambda provider, on_error, api_key=None, **kw: sent.append(os.environ.get("ANTHROPIC_API_KEY")) if provider == "anthropic" else None
        old = os.environ.get("ANTHROPIC_API_KEY")
        os.environ["ANTHROPIC_API_KEY"] = "cc-" + TOKEN
        self.addCleanup(lambda: os.environ.pop("ANTHROPIC_API_KEY", None) if old is None else os.environ.__setitem__("ANTHROPIC_API_KEY", old))
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["source"], sent), ("teamclaude", []))

    def test_loopback_route_with_a_claude_code_login_present_never_reaches_stock(self):  # QA probe B: that login is another account than TeamClaude's
        self.tc(TC_GOOD)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])  # what a borrowed Claude Code login would answer
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["source"], row["windows"][0]["used_percent"], self.claude_calls()), ("teamclaude", 24.0, []))

    def test_a_config_that_cannot_be_read_is_a_failed_read_and_calls_neither_source(self):
        def boom():
            raise RuntimeError("config broke " + TOKEN)
        self.quota._read_config = boom
        self.usage["anthropic"] = snapshot("anthropic", [window("Current session", 12.0)])
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["windows"], row["reason"]), ("unknown", [], "Claude usage not readable: config unreadable"))
        self.assertEqual((self.claude_calls(), self.net.requests), ([], []))
        self.assertNotIn(TOKEN, response.text)

    def test_a_config_that_becomes_unreadable_after_a_good_read_is_stale_with_the_old_numbers(self):
        self.tc(TC_GOOD)
        first = self.row(self.get(), "anthropic")
        self.clock.advance(301)

        def boom():
            raise RuntimeError("config broke")
        self.quota._read_config = boom
        second = self.row(self.get(), "anthropic")
        self.assertEqual((second["state"], second["windows"], second["as_of"]), ("stale", first["windows"], first["as_of"]))
        self.assertEqual((self.claude_calls(), len(self.net.requests)), ([], 2), "no stock call and no second TeamClaude read (status + quota are the one first read)")

    def test_a_non_loopback_route_asks_stock_first_and_never_teamclaude_48(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://api.anthropic.com"}}
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)], plan="Max")
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(w["id"], w["used_percent"]) for w in row["windows"]], [("week", 48.0)])
        self.assertEqual((row["state"], row["source"], row["account_key"]), ("ok", "hermes", None))
        self.assertEqual((self.usage_calls.count("anthropic"), self.net.requests), (1, []))

    def test_a_non_loopback_route_with_an_unavailable_reason_is_unknown_with_that_reason_and_teamclaude_is_not_asked(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://api.anthropic.com"}}
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.usage["anthropic"] = snapshot("anthropic", [], unavailable_reason=API_KEY_REASON)
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["source"], row["reason"], row["windows"]), ("unknown", "hermes", "API key, no plan limits", []))
        self.assertEqual(self.net.requests, [])

    def test_a_non_loopback_route_with_no_login_is_not_connected_and_teamclaude_is_not_asked(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://api.anthropic.com"}}
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.usage["anthropic"] = None
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["connected"]), ("not_connected", False))
        self.assertEqual(self.net.requests, [])

    def test_no_model_route_asks_stock_and_never_teamclaude(self):
        self.net.routes[TC_URL] = json_response(TC_GOOD)
        self.usage["anthropic"] = snapshot("anthropic", [], unavailable_reason=API_KEY_REASON)
        self.assertEqual(self.row(self.get(), "anthropic")["reason"], "API key, no plan limits")
        self.assertEqual(self.net.requests, [])

    def test_stock_failing_after_a_good_stock_read_is_stale_with_the_old_numbers(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])
        first = self.row(self.get(), "anthropic")
        self.clock.advance(301)
        self.usage["anthropic"] = httpx.ConnectError("refused " + TOKEN)
        second = self.row(self.get(), "anthropic")
        self.assertEqual((second["state"], second["source"], second["windows"], second["as_of"]), ("stale", "hermes", first["windows"], first["as_of"]))
        self.assertEqual(second["reason"], "Claude usage not readable: ConnectError")
        self.assertNotIn(TOKEN, json.dumps(second))

    def test_the_route_changing_from_teamclaude_to_another_replaces_the_row_with_stock(self):
        self.tc(TC_GOOD)
        self.assertEqual(self.row(self.get(), "anthropic")["source"], "teamclaude")
        self.clock.advance(301)
        self.model_cfg = {}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["source"], row["windows"][0]["used_percent"]), ("ok", "hermes", 48.0))

    def test_a_failing_teamclaude_is_one_read_for_the_300_second_floor(self):
        self.tc(None, status=500)
        self.get()
        self.assertEqual((self.claude_calls(), len(self.net.calls(TC_URL))), ([], 1))
        for step in (61, 100, 138):  # 61 s, 161 s, 299 s after: every Refresh is answered from the cache
            self.clock.advance(step)
            self.get(refresh=1)
            self.assertEqual(len(self.net.calls(TC_URL)), 1, step)
        self.clock.advance(2)
        self.get(refresh=1)
        self.assertEqual((self.claude_calls(), len(self.net.calls(TC_URL))), ([], 2), "after 300 s TeamClaude is read once more")

    def test_a_failing_stock_is_one_read_for_the_300_second_floor(self):
        self.usage["anthropic"] = httpx.ConnectError("refused")
        self.get()
        self.assertEqual(self.usage_calls.count("anthropic"), 1)
        for step in (61, 100, 138):
            self.clock.advance(step)
            self.get(refresh=1)
            self.assertEqual(self.usage_calls.count("anthropic"), 1, step)
        self.clock.advance(2)
        self.get(refresh=1)
        self.assertEqual(self.usage_calls.count("anthropic"), 2)

    def test_a_good_teamclaude_read_is_also_one_read_for_refresh(self):
        self.tc(TC_GOOD)
        self.get()
        self.clock.advance(120)
        self.get(refresh=1)
        self.assertEqual((self.claude_calls(), len(self.net.calls(TC_URL))), ([], 1))

    def test_a_non_loopback_route_stock_unavailable_is_unknown_not_teamclaude(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://proxy.example.com"}}
        self.usage["anthropic"] = snapshot("anthropic", [], unavailable_reason=API_KEY_REASON)
        self.assertEqual(self.row(self.get(), "anthropic")["state"], "unknown")
        self.assertEqual(self.net.requests, [])

    # -- Q1b: warn_used_percent ---------------------------------------------------------------------------------------------
    def test_a_persistent_policy_gives_its_warn_percent(self):
        self.warn["anthropic"] = 70.0
        self.assertEqual(self.row(self.get(), "anthropic")["warn_used_percent"], 70.0)

    def test_no_policy_or_a_low_only_policy_gives_null(self):
        for answer in (None, "x", True, float("nan")):
            self.quota.reset()
            self.warn["anthropic"] = answer
            self.assertIsNone(self.row(self.get(), "anthropic")["warn_used_percent"], answer)

    def test_a_policy_lookup_that_raises_is_null_and_the_row_survives(self):
        self.warn["anthropic"] = RuntimeError("hook broke " + TOKEN)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])
        response = self.get()
        row = self.row(response, "anthropic")
        self.assertEqual((row["state"], row["warn_used_percent"]), ("ok", None))
        self.assertNotIn(TOKEN, response.text)

    def test_warn_percent_is_on_every_row_clamped_and_not_cached(self):
        self.warn.update({"anthropic": 70.0, "openai-codex": 250.0})
        rows = {p["id"]: p for p in self.get().json()["providers"]}
        self.assertEqual((rows["anthropic"]["warn_used_percent"], rows["xai-oauth"]["warn_used_percent"], rows["openai-codex"]["warn_used_percent"]), (70.0, None, 100.0))
        self.warn["anthropic"] = 85.0  # a changed policy shows in the next answer from the cache, with no upstream call
        self.clock.advance(10)
        self.assertEqual(self.row(self.get(), "anthropic")["warn_used_percent"], 85.0)

    def test_a_route_that_is_not_a_loopback_still_uses_the_hermes_fetcher(self):
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "https://api.anthropic.com"}}
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 30.0)], plan="Max")
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["source"], row["state"], row["windows"][0]["used_percent"]), ("hermes", "ok", 30.0))
        self.assertEqual((self.usage_calls.count("anthropic"), self.net.requests), (1, []))

    def test_no_model_route_still_uses_the_hermes_fetcher(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 31.0)])
        self.assertEqual(self.row(self.get(), "anthropic")["source"], "hermes")
        self.assertEqual(self.usage_calls.count("anthropic"), 1)

    def test_only_the_literal_loopback_is_ever_asked(self):
        for url in ("http://localhost:3456", "http://[::1]:3456", "https://api.anthropic.com", "http://10.0.0.5:3456",
                    "http://127.0.0.1.evil.example:3456", "http://user:pw@127.0.0.1:3456", "ftp://127.0.0.1:3456", "", None, 5):
            self.quota.reset()
            self.model_cfg = {"model": {"provider": "anthropic", "base_url": url}}
            self.get()
        self.assertEqual(self.net.requests, [])

    def test_a_non_anthropic_route_is_not_asked(self):
        self.model_cfg = {"model": {"provider": "xai-oauth", "base_url": "http://127.0.0.1:3456"}}
        self.get()
        self.assertEqual(self.net.requests, [])

    def test_api_key_is_unknown_with_the_reason(self):
        self.usage["anthropic"] = snapshot("anthropic", [], unavailable_reason="Anthropic account limits are only available for OAuth-backed Claude accounts.")
        row = self.row(self.get(), "anthropic")
        self.assertEqual((row["state"], row["connected"], row["reason"], row["windows"]), ("unknown", True, "API key, no plan limits", []))

    def test_hermes_windows_map_to_wire_ids_and_scopes(self):
        reset = datetime(2026, 12, 20, 8, 30, 15, tzinfo=timezone.utc)
        self.usage["anthropic"] = snapshot("anthropic", [window("Current session", 7.0), window("Current week", 40.5, reset),
                                                         window("Opus week", 90.0, scope="model"), window("Sonnet week", 5.0, scope="model")])
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(w["id"], w["used_percent"], w["scope"]) for w in row["windows"]],
                         [("five_hour", 7.0, "account"), ("week", 40.5, "account"), ("opus_week", 90.0, "model"), ("sonnet_week", 5.0, "model")])
        self.assertEqual(row["windows"][1]["resets_at"], "2026-12-20T08:30:15Z")

    def test_percent_is_clamped_and_bad_numbers_are_dropped(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current session", 140.0), window("Current week", -3.0),
                                                         window("Opus week", float("nan")), window("Sonnet week", None)])
        row = self.row(self.get(), "anthropic")
        self.assertEqual([(w["id"], w["used_percent"]) for w in row["windows"]], [("five_hour", 100.0), ("week", 0.0)])


class DefaultFetcherTest(unittest.TestCase):
    """The real ``_default_usage_fetcher`` against a fake ``agent.account_usage`` (no stock import, no network): the dev fork (v0.23.0)
    has no ``on_error`` argument and the rehearsal on it answered a TypeError row before this."""

    def setUp(self):
        self.quota = load_api().quota
        self.saved = {name: sys.modules.get(name) for name in ("agent", "agent.account_usage")}
        self.addCleanup(self.restore)

    def restore(self):
        for name, module in self.saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def install(self, fetch):
        import types

        package = types.ModuleType("agent")
        package.__path__ = []
        module = types.ModuleType("agent.account_usage")
        module.fetch_account_usage = fetch
        sys.modules["agent"], sys.modules["agent.account_usage"] = package, module

    def test_a_fetcher_without_on_error_is_called_without_it(self):
        calls = []
        self.install(lambda provider, *, base_url=None, api_key=None, read_only=False, identity_id=None: calls.append(provider) or "snap")
        self.assertEqual(self.quota._default_usage_fetcher("openai-codex", lambda exc: None), "snap")
        self.assertEqual(calls, ["openai-codex"])

    def test_a_fetcher_with_on_error_gets_it(self):
        seen = []

        def fetch(provider, *, on_error=None):
            on_error(RuntimeError("x"))
            return None
        self.install(fetch)
        self.assertIsNone(self.quota._default_usage_fetcher("anthropic", seen.append))
        self.assertEqual(len(seen), 1)


class DefaultWarnPercentTest(unittest.TestCase):
    """The real ``_default_warn_percent`` against fake ``agent.account_usage`` and ``providers`` modules: the stock lookup chain, no stock import."""

    NAMES = ("agent", "agent.account_usage", "providers")
    NAME = "anthropic"  # the one profile name the fake registry knows

    def setUp(self):
        self.quota = load_api().quota
        self.saved = {name: sys.modules.get(name) for name in self.NAMES}
        self.addCleanup(self.restore)

    def restore(self):
        for name, module in self.saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def install(self, raw, normalize=True, profile=True):
        """Fake stock: ``normalize_account_usage_policy`` as stock's (a persistent policy keeps its warn, anything else is low_only/80)."""
        import types

        package = types.ModuleType("agent")
        package.__path__ = []
        module = types.ModuleType("agent.account_usage")
        if normalize:
            def normalize_account_usage_policy(value):
                value = value if isinstance(value, dict) else {}
                persistent = value.get("display_mode") == "persistent"
                return {"display_mode": "persistent" if persistent else "low_only", "warn_used_percent": value.get("warn_used_percent", 80.0)}
            module.normalize_account_usage_policy = normalize_account_usage_policy
        providers = types.ModuleType("providers")
        holder = SimpleNamespace(account_usage_policy=lambda: raw) if profile is True else profile
        providers.get_provider_profile = lambda name: holder if name == self.NAME else None
        self.asked = []
        lookup = providers.get_provider_profile
        providers.get_provider_profile = lambda name: (self.asked.append(name), lookup(name))[1]
        sys.modules["agent"], sys.modules["agent.account_usage"], sys.modules["providers"] = package, module, providers

    def test_persistent_gives_the_policy_warn_percent(self):
        self.install({"display_mode": "persistent", "warn_used_percent": 70})
        self.assertEqual(self.quota._default_warn_percent("anthropic"), 70)

    def test_supergrok_row_looks_up_stocks_xai_profile_not_xai_oauth(self):  # stock 1.0.3 providers/__init__.py:292 lists ``xai-oauth`` among the ids with no profile; the profile is ``xai`` (plugins/model-providers/xai/__init__.py:8)
        self.NAME = "xai"
        self.install({"display_mode": "persistent", "warn_used_percent": 70})
        self.assertEqual(self.quota._default_warn_percent("xai-oauth"), 70)
        self.assertEqual(self.asked, ["xai"])
        self.assertIsNone(self.quota._default_warn_percent("anthropic"), "the anthropic row asks for ``anthropic``, which this registry does not have")

    def test_low_only_gives_none(self):
        self.install({"display_mode": "low_only", "warn_used_percent": 70})
        self.assertIsNone(self.quota._default_warn_percent("anthropic"))

    def test_no_policy_hook_or_no_profile_gives_none(self):
        self.install(None, profile=SimpleNamespace())
        self.assertIsNone(self.quota._default_warn_percent("anthropic"))
        self.install(None, profile=None)
        self.assertIsNone(self.quota._default_warn_percent("anthropic"))
        self.assertIsNone(self.quota._default_warn_percent("openai-codex"))

    def test_normalize_account_usage_policy_missing_as_on_0_23_6_gives_none_and_no_exception(self):
        self.install({"display_mode": "persistent", "warn_used_percent": 70}, normalize=False)
        self.assertIsNone(self.quota._default_warn_percent("anthropic"))

    def test_the_route_answers_null_on_a_hermes_without_the_function(self):
        self.install({"display_mode": "persistent", "warn_used_percent": 70}, normalize=False)
        api = load_api()
        saved = {name: getattr(api.quota, name) for name in ("_usage_fetcher", "_xai_accounts", "_read_config", "_clock")}
        self.addCleanup(lambda: [setattr(api.quota, k, v) for k, v in saved.items()])
        api.quota.reset()
        self.addCleanup(api.quota.reset)
        api.quota._usage_fetcher = lambda provider, on_error, api_key=None, **kw: None
        api.quota._xai_accounts = lambda: []
        api.quota._read_config = lambda: {}
        old = {key: os.environ.get(key) for key in ("HERMES_PROFILE_NAME", "HERMES_PROFILE")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        os.environ["HERMES_PROFILE_NAME"] = "default"
        os.environ.pop("HERMES_PROFILE", None)
        app = FastAPI()
        app.include_router(api.router, prefix=BASE)
        body = TestClient(app).get(f"{BASE}/quota").json()
        self.assertEqual([p["warn_used_percent"] for p in body["providers"]], [None, None, None])


class CodexTest(QuotaCase):
    def test_session_and_weekly_windows(self):
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Session", 88.0), window("Weekly", 42.0)], plan="Plus", identity="codex:acct:sub")
        row = self.row(self.get(), "openai-codex")
        self.assertEqual([(w["id"], w["label"], w["used_percent"]) for w in row["windows"]], [("session", "Session", 88.0), ("week", "Week", 42.0)])
        self.assertEqual((row["state"], row["source"], row["plan"], row["account_key"], row["connected"]), ("ok", "hermes", "Plus", "codex:acct:sub", True))

    def test_no_login_is_not_connected(self):
        self.usage["openai-codex"] = None
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], row["connected"]), ("not_connected", False))

    def test_snapshot_without_windows_is_unknown_not_ok(self):
        self.usage["openai-codex"] = snapshot("openai-codex", [])
        row = self.row(self.get(), "openai-codex")
        self.assertEqual((row["state"], row["windows"]), ("unknown", []))
        self.assertTrue(row["reason"])

    def test_the_raw_payload_never_reaches_the_answer(self):
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 1.0)])
        self.assertNotIn(CODEX_TOKEN, self.get().text)


class SuperGrokTest(QuotaCase):
    def billing(self, answer):
        self.net.routes[GROK_URL] = answer

    def test_pi_sample_gives_week_one_percent_resetting_when_the_period_ends(self):
        self.login_xai()
        self.billing(json_response(GROK_BILLING))
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual(row["windows"], [{"id": "week", "label": "Week", "used_percent": 1.0, "resets_at": "2026-08-24T17:33:48Z", "scope": "account"}])
        self.assertEqual((row["state"], row["source"], row["connected"], row["reason"]), ("ok", "grok-billing", True, None))

    def test_request_is_the_fixed_get_with_bearer_and_the_two_grok_headers_and_no_redirects(self):
        self.login_xai()
        self.billing(json_response(GROK_BILLING))
        self.get()
        (request,) = self.net.requests
        self.assertEqual((request.method, str(request.url)), ("GET", GROK_URL))
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual((request.headers["x-grok-client-mode"], request.headers["x-grok-client-version"]), ("cli", "1.0.4"))
        self.assertEqual(request.extensions.get("timeout", {}).get("read"), 8.0)

    def test_no_login_makes_no_call_and_is_not_connected(self):
        for rows in ([], [xai_account("x1", "")]):  # no row, or a row with no token (an API key is not a pool row of auth_type oauth: _default_xai_accounts drops it)
            self.quota.reset()
            self.xai_rows = rows
            self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.assertEqual(self.net.requests, [])

    def test_failures_are_unknown_with_fixed_text_and_never_the_upstream_body(self):
        cases = {
            "302": httpx.Response(302, headers={"location": "https://evil.example/x"}, text=BODY_MARK),
            "500": httpx.Response(500, text=BODY_MARK),
            "401": httpx.Response(401, json={"error": BODY_MARK}),
            "non-json": httpx.Response(200, text=f"<html>{BODY_MARK}</html>"),
            "list": json_response([BODY_MARK]),
            "no percent, no period": json_response({"config": {"seats": 3}, "note": BODY_MARK}),
            "no percent, no period end": json_response({"config": {"currentPeriod": {"type": "x"}}, "note": BODY_MARK}),
            "bool percent": json_response({"config": {"creditUsagePercent": True}}),
            "string percent": json_response({"config": {"creditUsagePercent": BODY_MARK}}),
            "nan": httpx.Response(200, content=b'{"config": {"creditUsagePercent": NaN}}'),
            "too large": httpx.Response(200, content=b'{"config": {"pad": "' + b"x" * 70_000 + b'"}}'),
        }
        self.login_xai()
        for name, answer in cases.items():
            with self.subTest(name):
                self.quota.reset()
                self.billing(answer)
                response = self.get()
                row = self.row(response, "xai-oauth")
                self.assertEqual((row["state"], row["windows"]), ("unknown", []))
                self.assertTrue(row["reason"].startswith("SuperGrok") or (name == "401" and row["reason"] == self.quota.WHY_RENEWS), row["reason"])  # a 401 is an old token (A2, D4)
                self.assertNotIn(BODY_MARK, response.text)
                self.assertNotIn("evil.example", response.text)
                self.assertNotIn(TOKEN, response.text)

    def test_reason_names_the_status_and_phrase(self):
        self.login_xai()
        self.billing(httpx.Response(500, text=BODY_MARK))
        self.assertIn("HTTP 500 Internal Server Error", self.row(self.get(), "xai-oauth")["reason"])
        self.quota.reset()
        self.billing(httpx.Response(302, text=""))
        self.assertIn("HTTP 302 Found", self.row(self.get(), "xai-oauth")["reason"])

    def test_a_transport_error_is_named_by_its_class_only(self):
        self.login_xai()

        def boom(request):
            raise httpx.ConnectError(f"{BODY_MARK} {TOKEN}")
        self.billing(boom)
        response = self.get()
        self.assertIn("ConnectError", self.row(response, "xai-oauth")["reason"])
        self.assertNotIn(BODY_MARK, response.text)
        self.assertNotIn(TOKEN, response.text)

    def test_a_missing_percent_next_to_a_current_period_is_zero_percent(self):
        self.login_xai()
        self.billing(json_response({"config": {"currentPeriod": {"end": "2026-08-24T17:33:48Z"}}}))
        window_ = self.row(self.get(), "xai-oauth")["windows"][0]
        self.assertEqual((window_["used_percent"], window_["resets_at"]), (0.0, "2026-08-24T17:33:48Z"))

    def test_the_reset_falls_back_to_billingPeriodEnd_and_a_missing_end_is_a_null_reset(self):
        self.login_xai()
        self.billing(json_response({"config": {"creditUsagePercent": 12.5, "billingPeriodEnd": "2026-09-01T00:00:00.775Z"}}))
        self.assertEqual(self.row(self.get(), "xai-oauth")["windows"][0]["resets_at"], "2026-09-01T00:00:00Z")
        self.quota.reset()
        self.billing(json_response({"config": {"creditUsagePercent": 250}}))
        window_ = self.row(self.get(), "xai-oauth")["windows"][0]
        self.assertEqual((window_["used_percent"], window_["resets_at"]), (100.0, None))

    def test_a_login_list_that_cannot_be_read_is_not_connected_not_a_500_and_makes_no_request(self):
        def boom():
            raise RuntimeError(f"{TOKEN} broke")
        self.quota._xai_accounts = boom
        response = self.get()
        row = self.row(response, "xai-oauth")
        self.assertEqual((row["state"], row["accounts"]), ("not_connected", []))
        self.assertEqual(self.net.requests, [])
        self.assertNotIn(TOKEN, response.text)


class CacheTest(QuotaCase):
    def setUp(self):
        super().setUp()
        self.login_xai()
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)

    def grok_calls(self):
        return len(self.net.calls(GROK_URL))

    def test_fresh_for_five_minutes_then_read_again(self):
        self.get()
        self.clock.advance(299)
        self.get()
        self.assertEqual(self.grok_calls(), 1)
        self.clock.advance(2)
        self.get()
        self.assertEqual(self.grok_calls(), 2)

    def test_refresh_within_300_seconds_makes_no_upstream_call(self):
        self.usage["anthropic"] = snapshot("anthropic", [window("Current week", 48.0)])  # connected: a not-connected row is re-checked locally (Q2), these are not
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 10.0)])
        self.get()
        for step in (61, 100, 138):  # 61 s, 161 s, 299 s after the first read: each press of Refresh is answered from the cache
            self.clock.advance(step)
            self.get(refresh=1)
            self.assertEqual(self.grok_calls(), 1)
        self.assertEqual(sorted(self.usage_calls), ["anthropic", "openai-codex"], "the refreshes read no provider again")
        self.clock.advance(1)
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 2)

    def test_refresh_after_300_seconds_reads_again_for_every_provider(self):
        self.get()
        first = list(self.usage_calls)
        self.clock.advance(301)
        self.get(refresh=1)
        self.assertEqual(len(self.usage_calls), 2 * len(first))

    def test_a_failed_read_after_a_good_one_is_stale_with_the_old_numbers(self):
        first = self.row(self.get(), "xai-oauth")
        self.clock.advance(301)
        self.net.routes[GROK_URL] = httpx.Response(500, text=BODY_MARK)
        second = self.row(self.get(), "xai-oauth")
        self.assertEqual((second["state"], second["windows"], second["as_of"]), ("stale", first["windows"], first["as_of"]))
        self.assertIn("HTTP 500 Internal Server Error", second["reason"])
        self.assertTrue(second["connected"])
        self.assertNotIn(BODY_MARK, json.dumps(second))

    def test_a_failure_is_retried_after_300_seconds_and_not_before(self):
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        self.get()
        self.clock.advance(61)
        self.get()
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 1)
        self.clock.advance(238)
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 1)
        self.clock.advance(1)
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "ok")
        self.assertEqual(self.grok_calls(), 2)

    def test_a_not_connected_row_obeys_the_floor_and_is_read_again_early_only_when_a_login_appears_and_a_connected_one_obeys_the_floor(self):  # M1: no bypass
        self.xai_rows = []
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")
        self.clock.advance(100)
        self.login_xai()
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 0, "a login that the presence check cannot see changes nothing inside the floor")
        self.present["xai-oauth"] = {"pool": True}  # absent -> present: the fingerprint flipped
        self.assertEqual(self.row(self.get(refresh=1), "xai-oauth")["state"], "ok")
        self.assertEqual(self.grok_calls(), 1)
        self.clock.advance(150)  # 150 s after the connected read: the floor holds again
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 1)
        self.clock.advance(151)
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 2)

    def test_the_floor_is_300_seconds(self):
        self.assertEqual((self.quota.MIN_INTERVAL_SECONDS, self.quota.FRESH_SECONDS), (300.0, 300.0))

    def test_stale_numbers_are_dropped_after_six_hours(self):
        self.get()
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        self.clock.advance(6 * 3600 - 60)
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "stale")
        self.clock.advance(61)
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual((row["state"], row["windows"], row["as_of"]), ("unknown", [], None))

    def test_a_recovered_read_replaces_the_stale_one(self):
        self.get()
        self.clock.advance(301)
        self.net.routes[GROK_URL] = httpx.Response(500, text="")
        self.get()
        self.clock.advance(301)
        self.net.routes[GROK_URL] = json_response({"config": {"creditUsagePercent": 9}})
        row = self.row(self.get(), "xai-oauth")
        self.assertEqual((row["state"], row["windows"][0]["used_percent"]), ("ok", 9.0))

    def test_logging_out_clears_the_good_copy(self):
        self.get()
        self.clock.advance(301)
        self.xai_rows = []
        self.assertEqual(self.row(self.get(), "xai-oauth")["state"], "not_connected")

    def test_a_clock_that_moves_back_does_not_freeze_the_cache(self):
        self.get()
        self.clock.advance(-3600)
        self.get(refresh=1)
        self.assertEqual(self.grok_calls(), 2)

    def test_as_of_is_when_the_numbers_were_read(self):
        self.assertEqual(self.row(self.get(), "xai-oauth")["as_of"], "2026-12-11T14:40:00Z")
        self.clock.advance(120)
        self.assertEqual(self.row(self.get(), "xai-oauth")["as_of"], "2026-12-11T14:40:00Z")

    def test_a_reader_that_raises_something_odd_does_not_break_the_other_providers(self):
        self.usage["anthropic"] = KeyError("boom " + TOKEN)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 3.0)])
        response = self.get()
        self.assertEqual(self.row(response, "openai-codex")["state"], "ok")
        self.assertEqual(self.row(response, "anthropic")["state"], "unknown")
        self.assertNotIn(TOKEN, response.text)

    def test_the_last_failed_http_status_is_recorded_per_provider_for_q2(self):
        self.get()
        self.assertIsNone(self.quota.last_failure("default", "xai-oauth"))
        self.clock.advance(301)
        self.net.routes[GROK_URL] = httpx.Response(403, text="")
        self.get()
        failure = self.quota.last_failure("default", "xai-oauth")
        self.assertEqual(failure["status"], 403)
        self.assertEqual(sorted(failure), ["at", "detail", "status"])
        self.assertIsNone(self.quota.last_failure("default", "anthropic"))
        self.clock.advance(301)
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.get()
        self.assertIsNone(self.quota.last_failure("default", "xai-oauth"), "a good read clears it")

    def test_a_failure_without_an_http_status_records_none(self):
        def boom(request):
            raise httpx.ReadTimeout("slow")
        self.net.routes[GROK_URL] = boom
        self.get()
        self.assertEqual(self.quota.last_failure("default", "xai-oauth")["status"], None)
        self.assertEqual(self.quota.last_failure("default", "xai-oauth")["detail"], "ReadTimeout")

    def test_hermes_http_errors_are_named_by_status_and_phrase(self):
        request = httpx.Request("GET", "https://example.invalid/")
        self.usage["openai-codex"] = httpx.HTTPStatusError(f"{BODY_MARK}", request=request, response=httpx.Response(403, request=request, text=BODY_MARK))
        response = self.get()
        row = self.row(response, "openai-codex")
        self.assertIn("HTTP 403 Forbidden", row["reason"])
        self.assertEqual(self.quota.last_failure("default", "openai-codex")["status"], 403)
        self.assertNotIn(BODY_MARK, response.text)


class ProductionClientTest(unittest.TestCase):
    """The tests swap the client for a mock one, so this pins the one that really goes out (a redirect could lead off the pinned host)."""

    def test_the_default_client_never_follows_a_redirect_and_ignores_the_environment(self):
        client = load_api().quota._default_client_factory()
        try:
            self.assertIs(client.follow_redirects, False)
            self.assertIs(client.trust_env, False)
        finally:
            client.close()


class RouteTest(QuotaCase):
    def test_another_profile_is_a_400_before_any_upstream_call(self):
        self.login_xai()
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        response = self.get(profile="other", refresh=1)
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertEqual((body["ok"], body["error"]), (False, "wrong_profile"))
        self.assertEqual((self.net.requests, self.usage_calls), ([], []))

    def test_the_own_profile_and_an_empty_one_are_served(self):
        self.assertEqual(self.get(profile="default").status_code, 200)
        self.assertEqual(self.get(profile="DEFAULT").status_code, 200)
        self.assertEqual(self.get(profile="").status_code, 200)
        self.assertEqual(self.get(profile="  ").status_code, 200)

    def test_a_malformed_profile_is_wrong_profile_too(self):
        for bad in ("../x", "a b", "x" * 200):
            self.assertEqual(self.get(profile=bad).status_code, 400)
        self.assertEqual((self.net.requests, self.usage_calls), ([], []))

    def test_no_secret_in_the_answer_on_any_path(self):
        self.login_xai()
        self.net.routes[GROK_URL] = json_response(GROK_BILLING)
        self.usage["openai-codex"] = snapshot("openai-codex", [window("Weekly", 1.0)])
        self.assertNotIn(TOKEN, self.get().text)
        self.assertNotIn(CODEX_TOKEN, self.get().text)
        self.net.routes[GROK_URL] = httpx.Response(500, text=TOKEN)
        self.clock.advance(400)
        self.assertNotIn(TOKEN, self.get().text)

    def test_the_route_is_get_only(self):
        self.assertEqual(self.http.post(f"{BASE}/quota").status_code, 405)

    def test_health_says_api_8_plugin_0_9_0_and_lists_quota(self):
        body = self.http.get(f"{BASE}/health").json()
        self.assertEqual((body["version"], body["api"]), ("0.10.0", 8))
        self.assertIn("quota", body["features"])
        self.assertEqual(body["features"][-5:], ["quota", "usage", "quota_accounts", "litellm", "needs_you"])  # 0.10.0 keeps both sides: quota/usage, accounts/litellm, needs_you

    def test_plugin_yaml_and_manifest_say_0_9_0(self):
        self.assertEqual(json.loads((ROOT / "dashboard" / "manifest.json").read_text())["version"], "0.10.0")
        self.assertRegex((ROOT / "plugin.yaml").read_text(), r"(?m)^version: 0\.10\.0$")


if __name__ == "__main__":
    unittest.main()
