"""Usage U1 (spec t_8e347a6f section U1): GET /usage, the subscription / API split per route and per day, and the top chats, from the profile's own
``state.db`` opened read only.

The fixture ``state.db`` is made by STOCK's own store (``hermes_state.SessionDB``: the real schema of the Hermes this runs on), then filled with plain
``sqlite3`` inserts. Nothing here reaches the network or a login: every upstream is an httpx mock transport that records what it was asked, the
clock is a fake one, and the Anthropic credential comes from a temp ``HERMES_HOME`` (its ``.env`` and ``auth.json``).

Run: HERMES_HOME=<temp outside ~/.hermes> TMPDIR=<same> PYTHONPATH=~/.hermes/hermes-agent <hermes python> -m unittest discover -s tests -p 'test_usage.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import builtins
import hashlib
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "/api/plugins/positronick"
NOW = 1_797_000_000.0
DAY = 86400.0
TC_URL = "http://127.0.0.1:3456/teamclaude/quota"
TC_STATUS_URL = "http://127.0.0.1:3456/teamclaude/status"
TC_GOOD = {"aggregate": {"weeklyShared": {"utilization": 0.24, "nextResetAt": 1797498000160}, "fiveHour": None}}
API_KEY = "sk-ant-api03-STUB-KEY-0123456789-do-not-leak"
OAT_KEY = "sk-ant-oat01-STUB-TOKEN-0123456789-do-not-leak"
SECRET_BODY = "UPSTREAM-BODY-SECRET-TEXT"


def load_api():
    name = "positronick_plugin_api"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeClock:
    def __init__(self, start=NOW):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Net:
    """An httpx mock transport that records every request and fails the request on a URL nobody registered."""

    def __init__(self):
        self.routes = {}
        self.requests = []

    def handler(self, request):
        self.requests.append(str(request.url))
        key = str(request.url)
        if key not in self.routes:
            raise AssertionError(f"unexpected upstream call: {key}")
        answer = self.routes[key]
        return answer(request) if callable(answer) else answer

    def factory(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)

    def calls(self, url=None):
        return [u for u in self.requests if url is None or u == url]


def snapshot_files(directory, prefix="state.db"):
    """name -> (mtime_ns, sha256) of every ``state.db*`` file in ``directory``."""
    out = {}
    for name in sorted(os.listdir(directory)):
        if name.startswith(prefix):
            path = os.path.join(directory, name)
            with open(path, "rb") as handle:
                out[name] = (os.stat(path).st_mtime_ns, hashlib.sha256(handle.read()).hexdigest())
    return out


class UsageCase(unittest.TestCase):
    template_dir = None

    @classmethod
    def setUpClass(cls):
        # The store of the Hermes this runs on, created by stock itself in a throwaway HERMES_HOME (tempfile is guarded against ~/.hermes by the import above).
        cls.template_dir = tempfile.mkdtemp(prefix="positronick-usage-template-")
        saved = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = cls.template_dir
        try:
            import warnings

            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                from hermes_state import SessionDB

                SessionDB().close()
        finally:
            if saved is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = saved
        cls.template = os.path.join(cls.template_dir, "state.db")
        assert os.path.isfile(cls.template)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.template_dir, ignore_errors=True)

    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ("HERMES_HOME", "HERMES_PROFILE_NAME", "HERMES_PROFILE", "ANTHROPIC_API_KEY",
                                                           "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")}
        self.addCleanup(self._restore_env)
        self.home = tempfile.mkdtemp(prefix="positronick-usage-home-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        os.environ["HERMES_HOME"] = self.home
        os.environ["HERMES_PROFILE_NAME"] = "default"
        for key in ("HERMES_PROFILE", "ANTHROPIC_API_KEY", "ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
            os.environ.pop(key, None)
        self.db = os.path.join(self.home, "state.db")
        shutil.copyfile(self.template, self.db)
        self.api = load_api()
        self.usage = self.api.usage
        self.quota = self.api.quota
        self.clock = FakeClock()
        self.net = Net()
        self.model_cfg = {}
        for module, name, value in ((self.usage, "_clock", self.clock), (self.quota, "_clock", self.clock),
                                    (self.quota, "_client_factory", self.net.factory), (self.quota, "_read_config", lambda: self.model_cfg),
                                    (self.quota, "_presence", lambda pid: {})):
            old = getattr(module, name)
            setattr(module, name, value)
            self.addCleanup(setattr, module, name, old)
        self.addCleanup(self.usage.reset)
        self.addCleanup(self.quota.reset)
        self.usage.reset()
        self.quota.reset()
        app = FastAPI()
        app.include_router(self.api.router, prefix=BASE)
        self.http = TestClient(app)
        self.n = 0

    def _restore_env(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # fixture ------------------------------------------------------------------------------------------------------------------------
    def add(self, sid=None, *, source="cli", age_days=1.0, parent=None, ended_after=None, end_reason=None, title=None, archived=0, started=None,
            last_activity=None, provider="anthropic", base_url="", mode="", status="estimated", model="claude-opus-4", t_in=1000, t_out=500,
            cache=200, estimated=2.83, actual=0.0, calls=3, usage="auto", task_rows=()):
        """One session row, plus one ``session_model_usage`` row with the same numbers (``usage=None``: no usage row)."""
        self.n += 1
        sid = sid or f"s{self.n}"
        started = NOW - age_days * DAY if started is None else started
        ended = None if ended_after is None else started + ended_after
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO sessions (id, source, parent_session_id, started_at, ended_at, end_reason, title, archived, last_activity_at, model, "
                "billing_provider, billing_base_url, billing_mode, cost_status, input_tokens, output_tokens, cache_read_tokens, "
                "estimated_cost_usd, actual_cost_usd, api_call_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, source, parent, started, ended, end_reason, title, archived, last_activity, model, provider, base_url, mode, status, t_in, t_out,
                 cache, estimated, actual, calls))
            if usage == "auto":
                conn.execute(
                    "INSERT INTO session_model_usage (session_id, model, billing_provider, billing_base_url, billing_mode, task, api_call_count, "
                    "input_tokens, output_tokens, cache_read_tokens, estimated_cost_usd, actual_cost_usd, cost_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, model, provider, base_url, mode, "", calls, t_in, t_out, cache, estimated, actual, status))
            for task, tokens in task_rows:
                conn.execute(
                    "INSERT INTO session_model_usage (session_id, model, billing_provider, billing_base_url, billing_mode, task, input_tokens, "
                    "output_tokens, estimated_cost_usd, cost_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (sid, "aux-model", provider, base_url, mode, task, tokens, 0, 9.0, "estimated"))
        return sid

    def get(self, **params):
        return self.http.get(f"{BASE}/usage", params=params)

    def ok(self, **params):
        response = self.get(**params)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"], body)
        return body

    def route(self, body, model="claude-opus-4"):
        rows = [r for r in body["by_route"] if r["model"] == model]
        self.assertEqual(len(rows), 1, body["by_route"])
        return rows[0]

    def write_env(self, **values):
        with open(os.path.join(self.home, ".env"), "w", encoding="utf-8") as handle:
            for key, value in values.items():
                handle.write(f"{key}={value}\n")

    def teamclaude_up(self):
        self.net.routes[TC_URL] = httpx.Response(200, json=TC_GOOD)


class RulesTest(UsageCase):
    """D14, rule by rule."""

    def test_codex_included_is_subscription_with_no_cost(self):
        self.add(provider="openai-codex", model="gpt-5", status="included", estimated=1.5)
        row = self.route(self.ok(), "gpt-5")
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"]), ("subscription", None, None))

    def test_billing_mode_subscription_included_and_xai_oauth_are_subscription(self):
        self.add(provider="custom", mode="subscription_included", model="m-a", status="estimated")
        self.add(provider="xai-oauth", model="grok", status="estimated", estimated=8.92)
        body = self.ok()
        self.assertEqual(self.route(body, "m-a")["billing"], "subscription")
        self.assertEqual((self.route(body, "grok")["billing"], self.route(body, "grok")["cost_usd"]), ("subscription", None))

    def test_anthropic_on_a_teamclaude_loopback_is_subscription_even_when_hermes_priced_it(self):
        self.teamclaude_up()
        self.add(base_url="http://127.0.0.1:3456", estimated=2.83)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["host_kind"]), ("subscription", None, "loopback"))
        self.assertEqual(self.net.calls(TC_URL), [TC_URL])

    def test_the_same_with_the_proxy_refusing_is_unknown(self):
        self.net.routes[TC_URL] = httpx.Response(503, text=SECRET_BODY)
        self.add(base_url="http://127.0.0.1:3456", estimated=2.83)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"]), ("unknown", None, None))

    def test_a_loopback_that_answers_200_without_aggregate_is_unknown(self):
        self.net.routes["http://127.0.0.1:8080/teamclaude/quota"] = httpx.Response(200, json={"hello": "world"})
        self.add(base_url="http://127.0.0.1:8080")
        self.assertEqual(self.route(self.ok())["billing"], "unknown")

    def test_a_loopback_proxy_that_does_not_answer_is_unknown(self):
        self.net.routes["http://127.0.0.1:8080/teamclaude/quota"] = lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused"))
        self.add(base_url="http://127.0.0.1:8080")
        self.assertEqual(self.route(self.ok())["billing"], "unknown")

    def test_a_non_anthropic_loopback_route_is_unknown_and_never_probed(self):
        self.add(provider="custom", base_url="http://127.0.0.1:11434/v1", model="local", status="estimated")
        row = self.route(self.ok(), "local")
        self.assertEqual((row["billing"], row["host_kind"]), ("unknown", "loopback"))
        self.assertEqual(self.net.requests, [])

    def test_localhost_and_ipv6_loopback_are_never_asked_only_the_literal_127_0_0_1_is(self):
        self.add(base_url="http://localhost:3456", model="m-localhost")
        self.add(base_url="http://[::1]:3456", model="m-v6")
        self.add(base_url="http://127.0.0.2:3456", model="m-127-2")
        body = self.ok()
        for model in ("m-localhost", "m-v6", "m-127-2"):
            self.assertEqual(self.route(body, model)["billing"], "unknown", model)
        self.assertEqual(self.net.requests, [])

    def test_a_non_loopback_host_is_never_probed_and_is_priced_as_api(self):
        self.add(base_url="https://proxy.example.com:3456", estimated=4.0)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"], row["host_kind"]), ("api", 4.0, "estimated", "other"))
        self.assertEqual(self.net.requests, [], "a TeamClaude probe went to a host that is not 127.0.0.1")

    def test_anthropic_without_a_base_url_and_an_api_key_in_the_env_is_api_priced_2_83_estimated(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(base_url="", estimated=2.83)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"], row["host_kind"]), ("api", 2.83, "estimated", "default"))

    def test_an_oauth_token_in_the_env_is_subscription_with_null_cost(self):
        os.environ["ANTHROPIC_API_KEY"] = OAT_KEY
        self.add(base_url="https://api.anthropic.com", estimated=2.83)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"], row["host_kind"]), ("subscription", None, None, "default"))

    def test_the_profiles_dotenv_is_read_too_and_the_token_variable_wins_over_the_key(self):
        self.write_env(ANTHROPIC_API_KEY=API_KEY, ANTHROPIC_TOKEN="'" + OAT_KEY + "'")
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "subscription")

    def test_no_key_and_no_pool_is_unknown(self):
        self.add(base_url="", estimated=2.83)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"]), ("unknown", None))

    def test_a_pool_entry_decides_by_its_auth_type_when_there_is_no_key(self):
        for auth_type, expected in (("oauth", "subscription"), ("api_key", "api")):
            with self.subTest(auth_type):
                self.usage.reset()
                with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as handle:
                    json.dump({"version": 1, "credential_pool": {"anthropic": [
                        {"id": "x1", "label": "one", "auth_type": auth_type, "priority": 0, "source": "manual:test", "access_token": "tok-" + auth_type}]}}, handle)
                self.db_reset_model(f"m-{auth_type}")
                self.add(model=f"m-{auth_type}")
                self.assertEqual(self.route(self.ok(), f"m-{auth_type}")["billing"], expected)

    def db_reset_model(self, model):  # a fresh clock tick: the 60 s answer cache is keyed by (profile, days)
        self.clock.advance(61)

    def test_a_pool_with_two_kinds_is_unknown(self):
        with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "credential_pool": {"anthropic": [
                {"id": "a", "label": "a", "auth_type": "oauth", "priority": 0, "source": "manual:a", "access_token": "t1"},
                {"id": "b", "label": "b", "auth_type": "api_key", "priority": 1, "source": "manual:b", "access_token": "t2"}]}}, handle)
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "unknown")

    def pool(self, *entries):
        with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "credential_pool": {"anthropic": [
                {"id": f"e{i}", "label": f"l{i}", "auth_type": auth, "priority": i, "source": source, "access_token": f"t{i}"} for i, (source, auth) in enumerate(entries)]}}, handle)

    def test_a_proxy_key_with_no_known_prefix_is_unknown_even_with_the_pool_stock_seeds_for_it(self):
        """F1: stock's load_pool persists ``env:ANTHROPIC_API_KEY`` with a DEFAULT auth_type api_key for every env key: not a recorded type."""
        self.pool(("env:ANTHROPIC_API_KEY", "api_key"))
        for where in ("env", "dotenv"):
            with self.subTest(where):
                self.usage.reset()
                self.clock.advance(61)
                os.environ.pop("ANTHROPIC_API_KEY", None)
                if where == "env":
                    os.environ["ANTHROPIC_API_KEY"] = "cc-proxy-key-0000"
                else:
                    self.write_env(ANTHROPIC_API_KEY="cc-proxy-key-0000")
                self.add(model=f"m-{where}")
                row = self.route(self.ok(), f"m-{where}")
                self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"]), ("unknown", None, None))

    def test_a_pool_that_holds_only_an_env_source_and_no_env_key_is_unknown(self):
        self.pool(("env:ANTHROPIC_API_KEY", "api_key"), ("env:ANTHROPIC_TOKEN", "oauth"))
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "unknown")

    def test_a_real_non_env_pool_entry_still_decides_and_an_env_row_beside_it_does_not_count(self):
        self.pool(("env:ANTHROPIC_API_KEY", "api_key"), ("manual:login", "oauth"))
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "subscription")

    def test_a_known_prefix_wins_over_a_pool_and_the_token_variable_decides_first(self):
        self.pool(("manual:login", "oauth"))
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "api")
        self.usage.reset()
        self.clock.advance(61)
        os.environ["ANTHROPIC_TOKEN"] = "cc-first-variable-wins"  # set, no known prefix: unknown, the key behind it is not consulted
        self.assertEqual(self.route(self.ok())["billing"], "unknown")

    def test_an_actual_row_is_its_actual_cost(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(status="actual", estimated=2.83, actual=1.25)
        row = self.route(self.ok())
        self.assertEqual((row["billing"], row["cost_usd"], row["cost_kind"]), ("api", 1.25, "actual"))

    def test_an_unknown_cost_status_on_another_host_is_unknown(self):
        self.add(provider="openrouter", base_url="https://openrouter.ai/api/v1", status="unknown", model="m-x")
        self.assertEqual(self.route(self.ok(), "m-x")["billing"], "unknown")

    def test_a_route_sums_its_sessions_and_hides_the_base_url_variants(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(base_url="", t_in=100, t_out=10, cache=5, estimated=1.0, calls=2)
        self.add(base_url="https://api.anthropic.com", t_in=200, t_out=20, cache=7, estimated=0.5, calls=4)
        row = self.route(self.ok())
        self.assertEqual(row["tokens"], {"input": 300, "output": 30, "cache_read": 12, "cache_write": 0, "reasoning": 0})
        self.assertEqual((row["api_calls"], row["sessions"], row["cost_usd"]), (6, 2, 1.5))

    def test_aux_task_rows_are_not_counted(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(t_in=100, t_out=10, task_rows=(("compression", 7777),))
        body = self.ok()
        self.assertEqual([r["model"] for r in body["by_route"]], ["claude-opus-4"])
        self.assertEqual(body["top_chats"][0]["tokens_in"], 100)


class WindowAndDayTest(UsageCase):
    def test_a_row_older_than_days_is_excluded_and_days_widens_it(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(age_days=2, model="new-model")
        self.add(age_days=10, model="old-model")
        self.assertEqual([r["model"] for r in self.ok(days=7)["by_route"]], ["new-model"])
        self.assertEqual(sorted(r["model"] for r in self.ok(days=30)["by_route"]), ["new-model", "old-model"])
        self.assertEqual(self.ok(days=1)["by_route"], [])

    def test_days_must_be_1_to_365_and_defaults_to_30(self):
        for bad in (0, -1, 366):
            self.assertEqual(self.get(days=bad).status_code, 422, bad)
        self.assertEqual(self.get(days="x").status_code, 422)
        self.assertEqual(self.ok()["days"], 30)
        self.assertEqual(self.ok(days=365)["days"], 365)
        self.assertEqual(self.ok(days=1)["days"], 1)

    def test_by_day_uses_the_local_day_of_the_session_start_and_splits_tokens_by_billing(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = NOW - 3 * DAY
        self.add(started=started, t_in=100, t_out=50, estimated=1.0)  # api, 150
        self.add(started=started + 60, provider="openai-codex", model="gpt-5", status="included", t_in=40, t_out=2)  # subscription 42
        self.add(started=started + 120, provider="custom", base_url="http://127.0.0.1:1/v1", model="loc", status="estimated", t_in=7, t_out=1)  # unknown 8
        self.add(started=NOW - DAY, t_in=10, t_out=5, estimated=0.25)
        days = {d["day"]: d for d in self.ok()["by_day"]}
        first = datetime.fromtimestamp(started).strftime("%Y-%m-%d")
        last = datetime.fromtimestamp(NOW - DAY).strftime("%Y-%m-%d")
        self.assertEqual(days[first], {"day": first, "api_cost_usd": 1.0, "cost_kind": "estimated", "subscription_tokens": 42, "api_tokens": 150, "unknown_tokens": 8})
        self.assertEqual(days[last], {"day": last, "api_cost_usd": 0.25, "cost_kind": "estimated", "subscription_tokens": 0, "api_tokens": 15, "unknown_tokens": 0})
        self.assertEqual(list(days), sorted(days))

    def test_the_by_day_tokens_add_up_to_the_by_route_tokens(self):
        os.environ["ANTHROPIC_API_KEY"] = OAT_KEY
        for i in range(5):
            self.add(age_days=i + 0.5, t_in=100 + i, t_out=10)
        body = self.ok()
        in_out = sum(r["tokens"]["input"] + r["tokens"]["output"] for r in body["by_route"])
        self.assertEqual(sum(d["subscription_tokens"] + d["api_tokens"] + d["unknown_tokens"] for d in body["by_day"]), in_out)


class ByDayCostKindTest(UsageCase):
    """Each ``by_day`` row says whether its API cost is estimated or actual, by the rule of the route rows: ``null`` without a priced row, ``actual``
    when every priced row is actual, ``estimated`` when any is."""

    def noon(self, age_days):
        return datetime.fromtimestamp(NOW - age_days * DAY).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()

    def day(self, body, started):
        rows = [d for d in body["by_day"] if d["day"] == datetime.fromtimestamp(started).strftime("%Y-%m-%d")]
        self.assertEqual(len(rows), 1, body["by_day"])
        return rows[0]

    def test_a_day_with_only_actual_rows_reads_actual_and_one_estimated_row_makes_it_estimated(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        a, b = self.noon(3), self.noon(2)
        self.add(started=a, status="actual", actual=1.5, estimated=0.0, model="m-a1")
        self.add(started=a + 60, status="actual", actual=0.5, estimated=0.0, model="m-a2")
        self.add(started=b, status="actual", actual=2.0, estimated=0.0, model="m-b1")
        self.add(started=b + 60, status="estimated", estimated=1.0, model="m-b2")
        body = self.ok()
        self.assertEqual((self.day(body, a)["cost_kind"], self.day(body, a)["api_cost_usd"]), ("actual", 2.0))
        self.assertEqual((self.day(body, b)["cost_kind"], self.day(body, b)["api_cost_usd"]), ("estimated", 3.0))

    def test_an_estimated_row_is_not_forgotten_when_an_actual_row_of_the_same_day_comes_after_it(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(2)
        self.add(started=started, status="estimated", estimated=1.0, model="m-c1")  # the estimated row is not the last one of the day (GROUP BY order: by model)
        self.add(started=started + 60, status="actual", actual=2.0, estimated=0.0, model="m-c2")
        self.assertEqual(self.day(self.ok(), started)["cost_kind"], "estimated")

    def test_a_legacy_actual_row_after_an_estimated_usage_row_does_not_make_the_day_actual(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(2)  # usage-table rows are read first, legacy rows last
        self.add("with-row", started=started, status="estimated", estimated=1.0, model="m-row")
        self.add("legacy", started=started + 60, usage=None, status="actual", actual=2.0, estimated=0.0, model="m-legacy")
        self.assertEqual(self.day(self.ok(), started)["cost_kind"], "estimated")

    def test_a_day_with_only_subscription_rows_has_no_cost_kind_and_no_cost(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(2)
        self.add(started=started, provider="openai-codex", model="gpt-5", status="included", t_in=40, t_out=2)
        day = self.day(self.ok(), started)
        self.assertEqual((day["cost_kind"], day["api_cost_usd"], day["subscription_tokens"], day["api_tokens"]), (None, 0.0, 42, 0))

    def test_a_day_with_only_unknown_rows_has_no_cost_kind(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(2)
        self.add(started=started, provider="custom", base_url="http://127.0.0.1:1/v1", model="loc", status="estimated", t_in=7, t_out=1)
        day = self.day(self.ok(), started)
        self.assertEqual((day["cost_kind"], day["api_cost_usd"], day["unknown_tokens"]), (None, 0.0, 8))

    def test_a_subscription_row_does_not_hide_the_kind_of_the_priced_row_of_its_day(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(2)
        self.add(started=started, status="actual", actual=1.0, estimated=0.0)
        self.add(started=started + 60, provider="openai-codex", model="gpt-5", status="included")
        self.assertEqual(self.day(self.ok(), started)["cost_kind"], "actual")

    def test_a_legacy_session_priced_estimated_makes_its_day_estimated(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(3)
        self.add("with-row", started=started, status="actual", actual=1.0, estimated=0.0, model="m-row")  # the day alone would read actual
        self.add("legacy", started=started + 60, usage=None, status="estimated", estimated=2.0, model="m-legacy")
        body = self.ok()
        self.assertEqual((self.day(body, started)["cost_kind"], self.day(body, started)["api_cost_usd"]), ("estimated", 3.0))

    def test_a_legacy_only_day_takes_its_kind_from_the_legacy_row(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(3)
        self.add("legacy", started=started, usage=None, status="actual", actual=2.0, estimated=0.0)
        self.assertEqual(self.day(self.ok(), started)["cost_kind"], "actual")

    def test_the_route_rows_keep_their_cost_kind(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        started = self.noon(3)
        self.add(started=started, status="actual", actual=1.5, estimated=0.0, model="m-act")
        self.add(started=started + 60, status="estimated", estimated=1.0, model="m-est")
        self.add(started=started + 120, status="actual", actual=1.0, estimated=0.0, model="m-mix")
        self.add(started=started + 180, status="estimated", estimated=1.0, model="m-mix")
        self.add(started=started + 240, provider="openai-codex", model="gpt-5", status="included")
        body = self.ok()
        self.assertEqual({r["model"]: (r["cost_kind"], r["cost_usd"]) for r in body["by_route"]},
                         {"m-act": ("actual", 1.5), "m-est": ("estimated", 1.0), "m-mix": ("estimated", 2.0), "gpt-5": (None, None)})


class TopChatsTest(UsageCase):
    def chain(self, ids, started0, gap=3600, **kw):
        """A compression chain: each session ended with ``compression`` and the next one started at that moment."""
        parent = None
        for i, sid in enumerate(ids):
            last = i == len(ids) - 1
            self.add(sid, parent=parent, started=started0 + i * gap, ended_after=None if last else gap, end_reason=None if last else "compression", **kw)
            parent = sid

    def test_a_compression_chain_of_3_and_2_subagents_is_one_chat_with_the_summed_tokens_and_helpers_2(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        t0 = NOW - 2 * DAY
        self.chain(["root", "mid", "tip"], t0, t_in=1000, t_out=100, cache=50, estimated=1.0, title=None)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE sessions SET title='The big chat' WHERE id='root'")
        self.add("h1", source="subagent", parent="mid", started=t0 + 4000, t_in=10, t_out=1, cache=1, estimated=0.1)
        self.add("h2", source="subagent", parent="tip", started=t0 + 8000, t_in=20, t_out=2, cache=2, estimated=0.2)
        self.add("lone", started=t0 + 9000, t_in=5, t_out=5, cache=0, estimated=0.05)
        top = self.ok()["top_chats"]
        self.assertEqual([c["id"] for c in top], ["root", "lone"])
        chat = top[0]
        self.assertEqual((chat["tokens_in"], chat["tokens_out"], chat["cache_read"], chat["helpers"]), (3030, 303, 153, 2))
        self.assertEqual((chat["title"], chat["source"], chat["billing"], chat["cost_usd"], chat["archived"]), ("The big chat", "cli", "api", 3.3, False))
        self.assertEqual(chat["started_at"], datetime.utcfromtimestamp(t0).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(set(chat), {"id", "title", "source", "tokens_in", "tokens_out", "cache_read", "helpers", "billing", "cost_usd", "started_at",
                                     "last_active_at", "archived"})

    def test_a_chain_whose_root_started_before_the_window_still_has_that_root(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        # root is 40 days old (outside days=7); its continuation started 3 days ago.
        self.add("oldroot", started=NOW - 40 * DAY, ended_after=37 * DAY, end_reason="compression", t_in=9999, t_out=1)
        self.add("cont", parent="oldroot", started=NOW - 3 * DAY, t_in=100, t_out=10)
        top = self.ok(days=7)["top_chats"]
        self.assertEqual([(c["id"], c["tokens_in"]) for c in top], [("oldroot", 100)])  # the old root's own tokens are outside the window

    def test_a_child_that_is_not_a_compression_continuation_is_a_chat_of_its_own(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        t0 = NOW - DAY
        self.add("p", started=t0, ended_after=100, end_reason="user_exit", t_in=10, t_out=1)
        self.add("c-after-user-exit", parent="p", started=t0 + 200, t_in=20, t_out=2)
        self.add("p2", started=t0, ended_after=100, end_reason="compression", t_in=10, t_out=1)
        self.add("c-before-end", parent="p2", started=t0 + 50, t_in=30, t_out=3)  # started BEFORE its parent ended: not a continuation
        ids = {c["id"] for c in self.ok()["top_chats"]}
        self.assertEqual(ids, {"p", "c-after-user-exit", "p2", "c-before-end"})

    def test_cron_runs_are_chats_of_their_own_and_an_archived_chat_says_so(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("cron1", source="cron", t_in=500, t_out=5, title="nightly-report")
        self.add("old", archived=1, t_in=900, t_out=9)
        top = {c["id"]: c for c in self.ok()["top_chats"]}
        self.assertEqual((top["cron1"]["source"], top["cron1"]["title"], top["cron1"]["archived"]), ("cron", "nightly-report", False))
        self.assertTrue(top["old"]["archived"])

    def test_ranked_by_input_plus_output_not_by_cache_and_cut_at_20(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        for i in range(25):
            self.add(f"c{i:02d}", t_in=100 + i, t_out=0, cache=0)
        self.add("cachey", t_in=1, t_out=1, cache=10_000_000)
        top = self.ok()["top_chats"]
        self.assertEqual(len(top), 20)
        self.assertEqual(top[0]["id"], "c24")
        self.assertNotIn("cachey", [c["id"] for c in top])
        self.assertEqual([c["tokens_in"] for c in top], sorted((c["tokens_in"] for c in top), reverse=True))

    def test_a_chats_billing_is_the_one_with_most_tokens_and_a_subscription_chat_has_null_cost(self):
        self.add("mixed", t_in=10, t_out=0, provider="custom", base_url="https://x.example/v1", status="estimated", estimated=1.0)
        self.add("sub", provider="openai-codex", model="gpt-5", status="included", t_in=500, t_out=5)
        top = {c["id"]: c for c in self.ok()["top_chats"]}
        self.assertEqual((top["sub"]["billing"], top["sub"]["cost_usd"]), ("subscription", None))
        self.assertEqual(top["mixed"]["billing"], "api")

    def test_a_session_with_no_usage_row_uses_its_own_totals(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("legacy", usage=None, t_in=77, t_out=3)
        self.assertEqual([(c["id"], c["tokens_in"]) for c in self.ok()["top_chats"]], [("legacy", 77)])

    def test_a_parent_cycle_ends(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("a", parent="b", started=NOW - DAY, ended_after=10, end_reason="compression")
        self.add("b", parent="a", started=NOW - DAY + 20, ended_after=10, end_reason="compression")
        self.assertEqual(self.get().status_code, 200)


class LegacySessionsTest(UsageCase):
    """F4: a session with no ``session_model_usage`` row (task '') is counted from its own columns, so the totals equal stock's analytics for any days."""

    STOCK_DAILY = ("SELECT date(started_at, 'unixepoch', 'localtime'), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) FROM sessions "
                   "WHERE started_at > ? GROUP BY 1 ORDER BY 1")

    def stock(self, days):
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)) as conn:
            return conn.execute(self.STOCK_DAILY, (NOW - days * DAY,)).fetchall()

    def test_days_90_with_sessions_older_than_the_usage_table_equals_stocks_sql_per_day(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("new1", age_days=3, t_in=100, t_out=10)
        self.add("new2", age_days=20, t_in=200, t_out=20)
        self.add("old1", age_days=60, usage=None, t_in=5000, t_out=500, model="legacy-a")
        self.add("old2", age_days=60, usage=None, t_in=70, t_out=7, model="legacy-a")
        self.add("old3", age_days=80, usage=None, t_in=900, t_out=90, model="legacy-b", provider="openai-codex", status="included")
        self.add("aux-only", age_days=10, usage=None, t_in=40, t_out=4, task_rows=(("compression", 1234),), model="legacy-c")  # only an aux row: still legacy
        for days in (30, 90):
            with self.subTest(days=days):
                self.usage.reset()
                self.clock.advance(61)
                body = self.ok(days=days)
                plugin = {d["day"]: d["subscription_tokens"] + d["api_tokens"] + d["unknown_tokens"] for d in body["by_day"]}
                stock = {day: t_in + t_out for day, t_in, t_out in self.stock(days) if t_in + t_out}
                self.assertEqual(plugin, stock)
                self.assertEqual(sum(r["tokens"]["input"] + r["tokens"]["output"] for r in body["by_route"]), sum(stock.values()))
        body = self.ok(days=90)
        self.assertEqual(self.route(body, "legacy-a")["tokens"]["input"], 5070)
        self.assertEqual((self.route(body, "legacy-a")["billing"], self.route(body, "legacy-a")["cost_usd"], self.route(body, "legacy-a")["sessions"]), ("api", 5.66, 2))
        self.assertEqual((self.route(body, "legacy-b")["billing"], self.route(body, "legacy-b")["cost_usd"]), ("subscription", None))
        self.assertEqual(self.route(body, "legacy-c")["tokens"]["output"], 4)  # its own columns; the aux row's 1234 is not counted
        self.assertEqual(self.ok(days=30)["by_route"][0]["model"], "claude-opus-4")

    def test_a_session_with_a_usage_row_is_not_counted_twice(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("both", t_in=100, t_out=10)
        body = self.ok()
        self.assertEqual(sum(r["tokens"]["input"] + r["tokens"]["output"] for r in body["by_route"]), 110)
        self.assertEqual(sum(r["sessions"] for r in body["by_route"]), 1)

    def test_by_route_by_day_and_top_chats_agree_on_the_tokens_with_legacy_sessions(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add("a", usage=None, t_in=70, t_out=7)
        self.add("b", t_in=30, t_out=3)
        body = self.ok()
        total = sum(r["tokens"]["input"] + r["tokens"]["output"] for r in body["by_route"])
        self.assertEqual(total, 110)
        self.assertEqual(sum(d["subscription_tokens"] + d["api_tokens"] + d["unknown_tokens"] for d in body["by_day"]), total)
        self.assertEqual(sum(c["tokens_in"] + c["tokens_out"] for c in body["top_chats"]), total)


class SchemaAndStoreTest(UsageCase):
    def test_a_db_missing_cost_status_answers_unsupported_schema_with_http_200(self):
        os.remove(self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, parent_session_id TEXT, started_at REAL, ended_at REAL, end_reason TEXT, "
                         "title TEXT, archived INTEGER, last_activity_at REAL, model TEXT, api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER, "
                         "cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER, billing_provider TEXT, billing_base_url TEXT, billing_mode TEXT, estimated_cost_usd REAL, actual_cost_usd REAL)")
            conn.execute("CREATE TABLE session_model_usage (session_id TEXT, model TEXT, billing_provider TEXT, billing_base_url TEXT, billing_mode TEXT, "
                         "task TEXT, api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, "
                         "cache_write_tokens INTEGER, reasoning_tokens INTEGER, estimated_cost_usd REAL, actual_cost_usd REAL, cost_status TEXT)")
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": False, "error": "unsupported_schema", "missing": ["sessions.cost_status"]})

    def test_a_store_without_the_usage_table_names_every_missing_column(self):
        os.remove(self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        body = self.get().json()
        self.assertEqual(body["error"], "unsupported_schema")
        self.assertIn("session_model_usage.cost_status", body["missing"])
        self.assertIn("sessions.started_at", body["missing"])

    def test_a_missing_store_and_a_garbage_store_are_503_without_a_path_or_sqlite_text(self):
        os.remove(self.db)
        response = self.get()
        self.assertEqual((response.status_code, response.json()), (503, {"ok": False, "error": "state_unavailable"}))
        with open(self.db, "wb") as handle:
            handle.write(b"this is not a database" * 100)
        response = self.get(days=2)
        self.assertEqual((response.status_code, response.json()), (503, {"ok": False, "error": "state_unavailable"}))
        self.assertNotIn(self.home, response.text)

    def test_a_failed_read_is_not_cached(self):
        os.remove(self.db)
        self.assertEqual(self.get().status_code, 503)
        shutil.copyfile(self.template, self.db)
        self.assertEqual(self.get().status_code, 200)

    def test_the_default_store_is_the_state_db_of_the_home_this_process_runs_in(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(model="mine")
        other = tempfile.mkdtemp(prefix="positronick-usage-other-")
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        shutil.copyfile(self.template, os.path.join(other, "state.db"))
        with closing(sqlite3.connect(os.path.join(other, "state.db"))) as conn, conn:
            conn.execute("INSERT INTO sessions (id, source, started_at, billing_provider, input_tokens, output_tokens) VALUES ('x','cli',?, 'anthropic', 5, 5)", (NOW - DAY,))
        self.assertEqual([r["model"] for r in self.ok()["by_route"]], ["mine"])
        os.environ["HERMES_HOME"] = other
        self.usage.reset()
        other_routes = self.ok()["by_route"]  # the other home's own store: its one session has no usage row, so it is counted from its own columns
        self.assertEqual([(r["model"], r["tokens"]["input"], r["tokens"]["output"]) for r in other_routes], [("", 5, 5)])
        self.assertEqual([c["id"] for c in self.ok(days=2)["top_chats"]], ["x"])


class ProfileScopeTest(UsageCase):
    def test_an_explicit_other_profile_is_400_wrong_profile_before_the_store_is_touched(self):
        os.remove(self.db)  # a store that would answer 503 if the route got as far as reading it
        seen = []
        old = self.usage._state_db
        self.usage._state_db = lambda: seen.append(1) or old()
        self.addCleanup(setattr, self.usage, "_state_db", old)
        for other in ("muso", "Muso", "../x", "a b", "x" * 200):
            response = self.get(profile=other)
            self.assertEqual(response.status_code, 400, other)
            self.assertEqual(response.json()["error"], "wrong_profile")
        self.assertEqual((seen, self.net.requests), ([], []))

    def test_the_own_profile_and_an_empty_one_are_served(self):
        for name in ("default", "DEFAULT", "", "  "):
            self.assertEqual(self.get(profile=name).status_code, 200, name)

    def test_a_named_profile_serves_itself_only(self):
        os.environ["HERMES_PROFILE_NAME"] = "qa"
        self.assertEqual(self.get(profile="qa").status_code, 200)
        self.assertEqual(self.get(profile="default").status_code, 400)
        self.assertEqual(self.get(profile="muso").status_code, 400)
        self.assertEqual(self.ok()["profile"], "qa")

    def test_the_cache_is_keyed_by_profile_and_by_days(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(age_days=2, model="m1")
        self.assertEqual([r["model"] for r in self.ok(days=7)["by_route"]], ["m1"])
        self.add(age_days=3, model="m2")  # inside every cached window, written after the first answer
        self.assertEqual([r["model"] for r in self.ok(days=7)["by_route"]], ["m1"])  # same (profile, days) inside 60 s: the cached answer
        self.assertEqual(sorted(r["model"] for r in self.ok(days=8)["by_route"]), ["m1", "m2"])  # another days: its own entry
        os.environ["HERMES_PROFILE_NAME"] = "qa"
        self.assertEqual(sorted(r["model"] for r in self.ok(days=7)["by_route"]), ["m1", "m2"])  # another profile: its own entry
        self.assertEqual(self.ok(days=7)["profile"], "qa")

    def test_the_answer_is_cached_60_seconds(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(model="m1")
        reads = []
        real = self.usage._connect
        self.usage._connect = lambda path: reads.append(1) or real(path)
        self.addCleanup(setattr, self.usage, "_connect", real)
        self.ok()
        self.clock.advance(59)
        self.ok()
        self.assertEqual(len(reads), 1)
        self.clock.advance(2)
        self.ok()
        self.assertEqual(len(reads), 2)


class TeamClaudeProbeTest(UsageCase):
    def test_q1s_cached_teamclaude_answer_is_reused_and_usage_makes_no_request_of_its_own(self):
        self.teamclaude_up()
        self.net.routes[TC_STATUS_URL] = httpx.Response(200, json={"accounts": []})
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}
        quota_answer = self.http.get(f"{BASE}/quota")
        self.assertEqual(quota_answer.status_code, 200)
        before = list(self.net.requests)
        self.assertEqual(self.net.calls(TC_URL), [TC_URL])
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok())["billing"], "subscription")
        self.assertEqual(self.net.requests, before, "usage asked TeamClaude again although Q1 had a good read of that origin")

    def test_one_probe_per_origin_per_300_seconds_even_when_the_answer_cache_misses(self):
        self.net.routes[TC_URL] = httpx.Response(503)
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok(days=7))["billing"], "unknown")
        self.clock.advance(70)  # the 60 s answer cache is over, the 300 s probe floor is not
        self.ok(days=7)
        self.ok(days=8)
        self.assertEqual(len(self.net.calls(TC_URL)), 1)
        self.net.routes[TC_URL] = httpx.Response(200, json=TC_GOOD)
        self.clock.advance(240)
        self.assertEqual(self.route(self.ok(days=7))["billing"], "subscription")
        self.assertEqual(len(self.net.calls(TC_URL)), 2)

    def failing_teamclaude(self):
        self.net.routes[TC_URL] = httpx.Response(503)
        self.net.routes[TC_STATUS_URL] = httpx.Response(503)
        self.model_cfg = {"model": {"provider": "anthropic", "base_url": "http://127.0.0.1:3456"}}

    def test_quota_then_usage_inside_300_seconds_is_one_teamclaude_request_in_total(self):
        """F3: one floor per origin across /quota and /usage, failure included."""
        self.failing_teamclaude()
        self.assertEqual(self.http.get(f"{BASE}/quota").status_code, 200)
        self.assertEqual(len(self.net.calls(TC_URL)), 1)
        self.clock.advance(10)
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok())["billing"], "unknown")
        self.assertEqual(len(self.net.calls(TC_URL)), 1, "usage asked TeamClaude inside quota's 300 s floor")
        self.assertEqual(len(self.net.calls(TC_STATUS_URL)), 1)

    def test_usage_then_quota_inside_300_seconds_is_one_teamclaude_request_in_total(self):
        self.failing_teamclaude()
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok())["billing"], "unknown")
        self.assertEqual(len(self.net.calls(TC_URL)), 1)
        self.clock.advance(10)
        response = self.http.get(f"{BASE}/quota")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.net.calls(TC_URL)), 1, "quota asked TeamClaude inside usage's 300 s floor")
        self.assertEqual(self.net.calls(TC_STATUS_URL), [])
        row = next(r for r in response.json()["providers"] if r["id"] == "anthropic")
        self.assertEqual(row["state"], "unknown")  # a failed read with fixed text: /quota keeps the last good numbers (stale) when it has them
        self.assertNotIn("127.0.0.1", response.text)

    def test_a_good_usage_probe_inside_the_floor_still_answers_subscription_for_the_next_build(self):
        self.teamclaude_up()
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok(days=7))["billing"], "subscription")
        self.clock.advance(70)  # the 60 s answer cache is over, the floor is not
        self.assertEqual(self.route(self.ok(days=7))["billing"], "subscription")
        self.assertEqual(len(self.net.calls(TC_URL)), 1)

    def test_after_the_floor_both_routes_may_ask_again_once_each(self):
        self.failing_teamclaude()
        self.http.get(f"{BASE}/quota")
        self.clock.advance(301)
        self.add(base_url="http://127.0.0.1:3456")
        self.ok()
        self.assertEqual(len(self.net.calls(TC_URL)), 2)

    def test_the_probe_is_made_once_per_build_however_many_rows_use_the_origin(self):
        self.teamclaude_up()
        for i in range(4):
            self.add(base_url="http://127.0.0.1:3456", model=f"m{i}")
        self.ok()
        self.assertEqual(len(self.net.calls(TC_URL)), 1)

    def test_the_probe_sends_no_key_and_no_cookie(self):
        seen = []
        self.net.routes[TC_URL] = lambda request: seen.append(dict(request.headers)) or httpx.Response(200, json=TC_GOOD)
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(base_url="http://127.0.0.1:3456")
        self.ok()
        self.assertEqual(len(seen), 1)
        self.assertFalse({"authorization", "x-api-key", "cookie"} & set(seen[0]), seen[0])

    def test_a_redirect_is_not_followed(self):
        self.net.routes[TC_URL] = httpx.Response(302, headers={"location": "https://evil.example/"})
        self.add(base_url="http://127.0.0.1:3456")
        self.assertEqual(self.route(self.ok())["billing"], "unknown")
        self.assertEqual(self.net.requests, [TC_URL])


class NoResolverTest(UsageCase):
    """Rule 1: classifying a route never calls stock's resolver, a refresh, select() or an auth-store save, and never opens Claude Code's login file."""

    TARGETS = (
        ("agent.anthropic_credentials", "resolve_anthropic_token"), ("agent.anthropic_credentials", "native_anthropic_fallback_token"),
        ("agent.anthropic_credentials", "read_claude_code_credentials"), ("agent.anthropic_credentials", "_refresh_oauth_token"),
        ("agent.anthropic_credentials", "refresh_anthropic_oauth_pure"), ("agent.anthropic_credentials", "_resolve_anthropic_pool_token"),
        ("agent.anthropic_credentials", "_read_claude_code_credentials_from_file"), ("agent.anthropic_credentials", "_read_claude_code_credentials_from_keychain"),
        ("agent.credential_pool", "load_pool"), ("agent.credential_pool.CredentialPool", "select"), ("agent.credential_pool.CredentialPool", "_refresh_entry"),
        ("agent.credential_pool.CredentialPool", "_refresh_anthropic"), ("hermes_cli.auth", "_save_auth_store"), ("hermes_cli.auth", "save_auth_store"),
    )

    def patches(self, calls):
        import importlib

        def boom(name):
            def raiser(*args, **kwargs):
                calls.append(name)
                raise AssertionError(f"{name} was called")
            return raiser

        stack = []
        for path, attr in self.TARGETS:
            try:
                if path.endswith(".CredentialPool"):
                    owner = getattr(importlib.import_module(path.rsplit(".", 1)[0]), "CredentialPool")
                else:
                    owner = importlib.import_module(path)
            except Exception:  # noqa: BLE001 - a Hermes without this module has nothing to call
                continue
            if hasattr(owner, attr):
                stack.append(mock.patch.object(owner, attr, boom(f"{path}.{attr}")))
        # every other public or private refresh* of those modules
        for module_name in ("agent.anthropic_credentials", "agent.credential_pool", "hermes_cli.auth"):
            try:
                module = importlib.import_module(module_name)
            except Exception:  # noqa: BLE001
                continue
            for attr in dir(module):
                if "refresh" in attr.lower() and callable(getattr(module, attr)) and not attr.startswith("__") and (module_name, attr) not in self.TARGETS:
                    if isinstance(getattr(module, attr), type):
                        continue
                    stack.append(mock.patch.object(module, attr, boom(f"{module_name}.{attr}")))
        return stack

    def run_with_spies(self, setup=None):
        calls, opened = [], []
        real_open = builtins.open

        def spy(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        patches = self.patches(calls)
        self.assertGreater(len(patches), 5, "the stock names to forbid were not found: the test would prove nothing")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.object(builtins, "open", spy):
            if setup:
                setup()
            body = self.ok()
        return body, calls, opened

    def test_no_resolver_refresh_select_or_save_is_called_and_the_claude_code_login_file_is_never_opened(self):
        self.add(model="m-key")
        self.add(model="m-none", base_url="https://api.anthropic.com")
        fake_claude = tempfile.mkdtemp(prefix="positronick-usage-claude-")
        self.addCleanup(shutil.rmtree, fake_claude, ignore_errors=True)
        with open(os.path.join(fake_claude, ".credentials.json"), "w") as handle:
            handle.write(json.dumps({"claudeAiOauth": {"accessToken": "CLAUDE-CODE-LOGIN-DO-NOT-READ", "refreshToken": "r"}}))
        os.environ["CLAUDE_CONFIG_DIR"] = fake_claude
        self.addCleanup(os.environ.pop, "CLAUDE_CONFIG_DIR", None)
        body, calls, opened = self.run_with_spies()
        self.assertEqual(calls, [])
        self.assertEqual([p for p in opened if ".credentials.json" in p or fake_claude in p], [])
        self.assertEqual({r["billing"] for r in body["by_route"]}, {"unknown"})

    def test_the_same_with_a_key_and_with_a_pool(self):
        os.environ["ANTHROPIC_API_KEY"] = OAT_KEY
        self.add(model="m-key")
        body, calls, _opened = self.run_with_spies()
        self.assertEqual((calls, body["by_route"][0]["billing"]), ([], "subscription"))
        os.environ.pop("ANTHROPIC_API_KEY")
        self.usage.reset()
        with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "credential_pool": {"anthropic": [
                {"id": "a", "label": "a", "auth_type": "api_key", "priority": 0, "source": "manual:a", "access_token": "t1"}]}}, handle)
        _body, calls, _opened = self.run_with_spies()
        self.assertEqual(calls, [])
        self.assertEqual(_body["by_route"][0]["billing"], "api")

    def test_an_unreadable_pool_is_unknown_not_an_error(self):
        self.usage._pool_entries = lambda pid: (_ for _ in ()).throw(OSError("denied"))
        self.addCleanup(setattr, self.usage, "_pool_entries", self.usage._default_pool_entries)
        self.add()
        self.assertEqual(self.route(self.ok())["billing"], "unknown")


class ReadOnlyTest(UsageCase):
    def test_the_connection_cannot_write_even_with_query_only_turned_off(self):
        conn = self.usage._connect(self.db)
        try:
            conn.execute("PRAGMA query_only=0")  # the URI's mode=ro is the second lock
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE zz (a)")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM sessions")
        finally:
            conn.close()

    def test_the_store_is_opened_by_a_mode_ro_uri_and_query_only_is_set_before_any_read(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add()
        seen = []
        real = sqlite3.connect

        class Spy:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, *args):
                seen.append(sql)
                return self.conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        def connect(target, *args, **kwargs):
            seen.append(("connect", target, kwargs.get("uri")))
            return Spy(real(target, *args, **kwargs))

        with mock.patch.object(self.usage.sqlite3, "connect", connect):
            self.ok()
        opened = [item for item in seen if isinstance(item, tuple)]
        self.assertEqual(len(opened), 1)
        _tag, uri, is_uri = opened[0]
        self.assertTrue(is_uri and uri.startswith("file:"), uri)
        self.assertRegex(uri, r"[?&]mode=ro(&|$)")
        self.assertNotRegex(uri, r"mode=rw")
        statements = [item for item in seen if isinstance(item, str)]
        self.assertEqual(statements[0], "PRAGMA query_only=1")

    def test_a_cold_store_is_unchanged_in_bytes_and_mtime(self):
        """The db file's bytes and mtime; a ``-shm`` / ``-wal`` side file may appear (SQLite's own read-lock index of any WAL reader)."""
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add()
        before = snapshot_files(self.home)
        self.assertEqual(sorted(before), ["state.db"], "the fixture should be a cold store: just state.db")
        self.ok()
        self.ok(days=7)
        after = snapshot_files(self.home)
        self.assertEqual(after["state.db"], before["state.db"])
        self.assertLessEqual(set(after), {"state.db", "state.db-shm", "state.db-wal"})
        if "state.db-wal" in after:
            self.assertEqual(os.path.getsize(self.db + "-wal"), 0)

    def test_the_uri_never_says_immutable(self):
        """F2: ``immutable=1`` tells SQLite the file cannot change; a writer that checkpoints mid-read then gives a torn answer."""
        self.add()
        seen = []
        real = sqlite3.connect
        with mock.patch.object(self.usage.sqlite3, "connect", lambda target, *a, **k: seen.append(target) or real(target, *a, **k)):
            self.ok()
        self.assertEqual(len(seen), 1)
        self.assertNotIn("immutable", seen[0])
        self.assertIn("mode=ro", seen[0])

    def test_a_writer_that_rewrites_and_checkpoints_mid_read_does_not_tear_the_answer(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        for i in range(30):
            self.add(f"old{i}", model="old-model", t_in=10, t_out=1)
        real = self.usage._by_route_and_day
        done = []

        def rewrite_midway(conn, cutoff, judge):
            first = conn.execute("SELECT COUNT(*) FROM session_model_usage").fetchone()[0]  # the read snapshot is now pinned
            writer = sqlite3.connect(self.db, timeout=1)
            writer.execute("DELETE FROM session_model_usage")
            writer.execute("UPDATE sessions SET model = 'new-model'")
            writer.execute("INSERT INTO session_model_usage (session_id, model, billing_provider, task, input_tokens, output_tokens, cost_status) "
                           "SELECT id, 'new-model', 'anthropic', '', 999, 9, 'estimated' FROM sessions")
            writer.commit()
            try:
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                writer.close()
            done.append(first)
            return real(conn, cutoff, judge)

        with mock.patch.object(self.usage, "_by_route_and_day", rewrite_midway):
            body = self.ok()
        self.assertEqual(done, [30])
        self.assertEqual({r["model"] for r in body["by_route"]}, {"old-model"}, "one consistent snapshot: old rows only, never a mix")
        self.assertEqual(sum(r["tokens"]["input"] for r in body["by_route"]), 300)

    def test_a_store_with_a_live_writer_keeps_its_db_and_wal_bytes_and_mtime_and_the_wal_rows_are_read(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add(model="in-db")
        writer = sqlite3.connect(self.db)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO sessions (id, source, started_at, model, billing_provider, input_tokens, output_tokens, cost_status) "
                       "VALUES ('inwal','cli',?, 'in-wal', 'anthropic', 40, 2, 'estimated')", (NOW - DAY,))
        writer.execute("INSERT INTO session_model_usage (session_id, model, billing_provider, task, input_tokens, output_tokens, cost_status) "
                       "VALUES ('inwal','in-wal','anthropic','',40,2,'estimated')")
        writer.commit()
        self.assertTrue(os.path.getsize(self.db + "-wal") > 0)
        self.assertEqual(sorted(r["model"] for r in self.ok(days=3)["by_route"]), ["in-db", "in-wal"])  # read through the WAL; also lets -shm settle
        before = snapshot_files(self.home)
        self.assertEqual(sorted(before), ["state.db", "state.db-shm", "state.db-wal"])
        self.ok(days=4)
        self.ok(days=5)
        self.assertEqual(snapshot_files(self.home), before)
        self.assertEqual(writer.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 2)

    def test_the_read_holds_no_lock_afterwards_a_writer_can_write_at_once(self):
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.add()
        self.ok()
        with closing(sqlite3.connect(self.db, timeout=0.1)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE sessions SET title='x'")

    def test_the_source_has_no_vacuum_checkpoint_or_write_statement(self):
        text = (ROOT / "usage.py").read_text()
        code = text.split("from __future__ import annotations", 1)[1]  # after the module text, which names them to forbid them
        code = "\n".join(line for line in code.splitlines() if not line.lstrip().startswith("#"))
        for needle in ("VACUUM", "wal_checkpoint", "INSERT ", "UPDATE ", "DELETE ", "REPLACE ", "journal_mode", "mode=rw"):
            self.assertNotIn(needle, code, needle)


class NoSecretTest(UsageCase):
    def test_the_answer_never_holds_a_base_url_a_key_a_prefix_a_path_or_an_upstream_body(self):
        self.teamclaude_up()
        os.environ["ANTHROPIC_API_KEY"] = API_KEY
        self.write_env(ANTHROPIC_TOKEN=OAT_KEY)
        with open(os.path.join(self.home, "auth.json"), "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "credential_pool": {"anthropic": [
                {"id": "a", "label": "pool-label-SECRET", "auth_type": "oauth", "priority": 0, "source": "manual:a", "access_token": "POOL-TOKEN-SECRET"}]}}, handle)
        self.add(base_url="http://127.0.0.1:3456", model="m1", title="a title")
        self.add(base_url="", model="m2")
        self.add(base_url="https://user:pw-SECRET@proxy.example.com/v1?key=QUERY-SECRET", model="m3")
        self.add(provider="custom", base_url="http://127.0.0.1:9999/v1", model="m4")
        self.net.routes["http://127.0.0.1:9999/teamclaude/quota"] = httpx.Response(500, text=SECRET_BODY)
        responses = [self.get(), self.get(days=7)]
        self.clock.advance(400)
        self.net.routes[TC_URL] = httpx.Response(500, text=SECRET_BODY)
        responses.append(self.get(days=9))
        for response in responses:
            text = response.text
            self.assertEqual(response.status_code, 200, text)
            for needle in (API_KEY, OAT_KEY, "sk-ant", "STUB-KEY", "STUB-TOKEN", "POOL-TOKEN-SECRET", "pool-label-SECRET", SECRET_BODY, "127.0.0.1", "3456",
                           "proxy.example.com", "pw-SECRET", "QUERY-SECRET", "http://", "https://", self.home, "state.db", "/Users/", "api.anthropic.com"):
                self.assertNotIn(needle, text, needle)
        body = responses[0].json()
        self.assertEqual({r["host_kind"] for r in body["by_route"]}, {"default", "loopback", "other"})
        for row in body["by_route"]:
            self.assertEqual(set(row), {"model", "provider", "billing", "host_kind", "tokens", "api_calls", "sessions", "cost_usd", "cost_kind"})

    def test_the_errors_hold_no_path_either(self):
        os.remove(self.db)
        text = self.get().text
        self.assertNotIn(self.home, text)
        text = self.get(profile="muso").text
        self.assertNotIn(self.home, text)


class HealthTest(UsageCase):
    def test_health_says_api_8_plugin_0_9_0_and_lists_usage_before_quota_accounts_and_litellm(self):
        body = self.http.get(f"{BASE}/health").json()
        self.assertEqual((body["version"], body["api"]), ("0.9.0", 8))
        self.assertEqual(body["features"][-3:], ["usage", "quota_accounts", "litellm"])  # 0.9.0 appends quota_accounts after usage, A5 appends litellm
        self.assertEqual(body["features"][-4], "quota")

    def test_plugin_yaml_and_manifest_say_0_9_0(self):
        self.assertEqual(json.loads((ROOT / "dashboard" / "manifest.json").read_text())["version"], "0.9.0")
        import re

        self.assertRegex((ROOT / "plugin.yaml").read_text(), r"(?m)^version: 0\.9\.0$")
        self.assertIsNone(re.search(r"0\.7\.1", (ROOT / "plugin.yaml").read_text().split("\n", 2)[1]))

    def test_the_route_is_get_only(self):
        self.assertEqual(self.http.post(f"{BASE}/usage").status_code, 405)


if __name__ == "__main__":
    unittest.main()
