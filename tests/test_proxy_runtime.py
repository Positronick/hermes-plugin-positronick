"""v0.4 proxy runtime: the four wrappers, against fakes shaped like STOCK Hermes (hermetic: no real Hermes module is touched).

Each behaviour is asserted BEFORE ``apply()`` (that is stock Hermes: the bug) and AFTER it (the fix), so a test cannot pass by accident.
Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import logging
import os
import pathlib
import sys
import types
import unittest
from unittest import mock
from urllib.parse import urlsplit

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_runtime():
    name = "positronick_proxy_runtime"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "proxy_runtime.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


proxy = load_runtime()

LOOP = "http://127.0.0.1:3456"
CATALOG = "https://api.anthropic.com"


class RateLimited(Exception):
    status_code = 429


def make_stock():
    """Fake modules with the same function shapes and the same STOCK behaviour as hermes v0.23."""
    runtime = types.ModuleType("fake_hermes_cli.runtime_provider")

    def _anthropic_base_url_override_ok(base_url):
        host = (urlsplit((base_url or "").strip()).hostname or "").lower()
        return bool(host) and (host == "api.anthropic.com" or host.endswith((".anthropic.com", ".claude.com", ".azure.com")))

    def _anthropic_cfg_base_url(model_cfg):
        value = str(model_cfg.get("base_url") or "").strip().rstrip("/")
        # stock resolves the check as a module global, so a patched module attribute is seen
        return value if runtime._anthropic_base_url_override_ok(value) else ""

    runtime._anthropic_base_url_override_ok = _anthropic_base_url_override_ok
    runtime._anthropic_cfg_base_url = _anthropic_cfg_base_url
    runtime.get_secret_str = lambda name, default="": os.environ.get(name, default)

    adapter = types.ModuleType("fake_agent.anthropic_adapter")

    def build_anthropic_client(api_key, base_url=None, timeout=None, *, drop_context_1m_beta=False):
        return {"api_key": api_key, "base_url": base_url, "timeout": timeout, "drop": drop_context_1m_beta}

    adapter.build_anthropic_client = build_anthropic_client

    retry = types.ModuleType("fake_agent.retry_utils")

    def adaptive_rate_limit_backoff(attempt, *, base_url, model, error, default_wait, short_attempts=3):
        return default_wait, None

    retry.adaptive_rate_limit_backoff = adaptive_rate_limit_backoff

    # a module that did `from agent.anthropic_adapter import build_anthropic_client` BEFORE the plugin loaded
    consumer = types.ModuleType("fake_agent.run_agent")
    consumer.build_anthropic_client = build_anthropic_client
    consumer.adaptive_rate_limit_backoff = adaptive_rate_limit_backoff
    return {
        "hermes_cli.runtime_provider": runtime, "agent.anthropic_adapter": adapter, "agent.retry_utils": retry,
    }, consumer


class RuntimeTest(unittest.TestCase):
    config = {"provider": "anthropic", "base_url": LOOP}
    settings = {"enabled": True, "base_url": None, "backoff_seconds": 30, "prefer_over_remembered": True}

    def setUp(self):
        self._env = dict(os.environ)
        os.environ.pop("POSITRONICK_PROXY", None)
        os.environ.pop("ANTHROPIC_BASE_URL", None)
        proxy.revert()
        # liveness probes are module state shared with every test file: a plugin.register() in an earlier case (test_pins, test_catalog_proxy,
        # ...) leaves a probe that answers alive for good, so release() never reverts and the unload row is never written. Start clean.
        proxy.set_alive(None)
        proxy._warned.clear()
        self.mods, self.consumer = make_stock()
        sys.modules["fake_agent.run_agent"] = self.consumer
        self.profile = "scout"
        self.settings_now = dict(self.settings)
        self.config_now = dict(self.config)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        proxy.revert()
        getattr(proxy, "set_alive", lambda fn: None)(None)
        sys.modules.pop("fake_agent.run_agent", None)
        os.environ.clear()
        os.environ.update(self._env)

    def apply(self):
        return proxy.apply(
            resolve=lambda name: self.mods[name], settings=lambda profile: dict(self.settings_now),
            profile=lambda: self.profile, config=lambda: dict(self.config_now), force=True,
        )

    @property
    def rp(self):
        return self.mods["hermes_cli.runtime_provider"]

    @property
    def adapter(self):
        return self.mods["agent.anthropic_adapter"]

    @property
    def retry(self):
        return self.mods["agent.retry_utils"]


class HonorLoopbackTest(RuntimeTest):
    # WHY: stock Hermes ignores a 127.0.0.1 model.base_url for native Anthropic and sends the call to api.anthropic.com.
    def test_stock_ignores_a_loopback_url_and_the_patch_honours_it(self):
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": LOOP}), "")
        self.apply()
        self.assertTrue(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": LOOP + "/"}), LOOP)

    def test_https_and_a_port_and_a_path_on_127_0_0_1_are_honoured(self):
        self.apply()
        for url in ("https://127.0.0.1:8443/x", "http://127.0.0.1", "http://127.0.0.1:3456/teamclaude"):
            self.assertTrue(self.rp._anthropic_base_url_override_ok(url), url)

    # F5: only the literal 127.0.0.1 is trusted (`localhost` can resolve to ::1, another listener).
    def test_localhost_and_ipv6_are_not_honoured(self):
        self.apply()
        for url in ("http://localhost:3456", "http://[::1]:3456", "https://LOCALHOST"):
            self.assertFalse(self.rp._anthropic_base_url_override_ok(url), url)
        os.environ["ANTHROPIC_BASE_URL"] = "http://localhost:3456"
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), "")

    # WHY (security): the patch must never let a credential be sent to another machine.
    def test_nothing_but_loopback_is_added(self):
        self.apply()
        for url in ("http://192.168.1.5:3456", "http://0.0.0.0:3456", "https://evil.example.com", "http://127.0.0.1.evil.com", "ftp://127.0.0.1", "", None):
            self.assertFalse(self.rp._anthropic_base_url_override_ok(url), url)

    def test_the_stock_answers_are_unchanged(self):
        self.apply()
        self.assertTrue(self.rp._anthropic_base_url_override_ok(CATALOG))
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": CATALOG}), CATALOG)

    def test_the_env_var_is_respected_when_the_config_names_none(self):
        os.environ["ANTHROPIC_BASE_URL"] = LOOP + "/"
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), "")
        self.apply()
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), LOOP)

    def test_a_non_loopback_env_var_is_ignored(self):
        os.environ["ANTHROPIC_BASE_URL"] = "https://proxy.example.com"
        self.apply()
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), "")

    def test_the_config_wins_over_the_env_var(self):
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9999"
        self.apply()
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": LOOP}), LOOP)

    def test_the_plugins_explicit_proxy_url_wins_over_the_config(self):
        self.settings_now["base_url"] = "http://127.0.0.1:4000"
        self.apply()
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": LOOP}), "http://127.0.0.1:4000")
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), "http://127.0.0.1:4000")

    def test_disabled_in_the_settings_means_stock_behaviour_at_call_time(self):
        self.apply()
        self.settings_now["enabled"] = False
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": LOOP}), "")
        self.settings_now["enabled"] = True
        self.assertTrue(self.rp._anthropic_base_url_override_ok(LOOP))


class PreferConfiguredRouteTest(RuntimeTest):
    # WHY: a session that remembered api.anthropic.com (legacy adoption, persisted gateway runtime) beat the configured proxy and sent
    # TeamClaude `tc-` keys to Anthropic (401). The client must be built for the configured loopback instead.
    def test_a_remembered_catalog_route_does_not_win(self):
        self.assertEqual(self.adapter.build_anthropic_client("tc-key", CATALOG)["base_url"], CATALOG)  # stock
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("tc-key", CATALOG)["base_url"], LOOP)

    def test_a_client_built_with_no_url_goes_to_the_proxy_too(self):
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("tc-key")["base_url"], LOOP)
        self.assertEqual(self.adapter.build_anthropic_client("tc-key", None)["base_url"], LOOP)

    def test_every_other_url_is_left_exactly_as_given(self):
        self.apply()
        for url in ("https://my-azure.openai.azure.com/anthropic", "http://127.0.0.1:9999", "https://proxy.example.com"):
            self.assertEqual(self.adapter.build_anthropic_client("k", url)["base_url"], url)

    def test_other_arguments_pass_through_untouched(self):
        self.apply()
        client = self.adapter.build_anthropic_client("k", CATALOG, 45.0, drop_context_1m_beta=True)
        self.assertEqual((client["timeout"], client["drop"]), (45.0, True))
        keyword = self.adapter.build_anthropic_client(api_key="k", base_url=CATALOG)
        self.assertEqual(keyword["base_url"], LOOP)

    def test_a_module_that_imported_the_function_before_the_plugin_loaded_is_patched_too(self):
        self.assertEqual(self.consumer.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.apply()
        self.assertEqual(self.consumer.build_anthropic_client("k", CATALOG)["base_url"], LOOP)
        proxy.revert()
        self.assertEqual(self.consumer.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_no_route_configured_means_no_change(self):
        self.config_now = {"provider": "anthropic", "base_url": CATALOG}
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    # WHY: a bot on another provider (xai, openai) with a loopback base_url is none of this feature's business.
    def test_another_provider_is_never_redirected(self):
        self.config_now = {"provider": "xai-oauth", "base_url": LOOP}
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_the_env_var_is_the_route_when_the_config_has_none(self):
        self.config_now = {"provider": "anthropic"}
        os.environ["ANTHROPIC_BASE_URL"] = LOOP
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)

    def test_the_switch_for_remembered_routes_turns_only_this_rule_off(self):
        self.settings_now["prefer_over_remembered"] = False
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertTrue(self.rp._anthropic_base_url_override_ok(LOOP))  # the other rules still apply

    def test_disabled_means_the_catalog_host_stays(self):
        self.settings_now["enabled"] = False
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_the_explicit_setting_is_the_route(self):
        self.config_now = {"provider": "anthropic", "base_url": CATALOG}
        self.settings_now["base_url"] = "http://127.0.0.1:4000"
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], "http://127.0.0.1:4000")

    # WHY: a bug in this module must never break building a client: Hermes then behaves as stock.
    def test_a_failure_in_the_route_lookup_falls_back_to_the_original_call(self):
        def boom():
            raise RuntimeError("config unreadable")

        proxy.apply(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "x", config=boom, force=True)
        with self.assertLogs("positronick.proxy", level="WARNING"):
            self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)


class BackoffTest(RuntimeTest):
    def call(self, base_url, error, default=2.0):
        return self.retry.adaptive_rate_limit_backoff(1, base_url=base_url, model="m", error=error, default_wait=default)

    def test_a_loopback_429_waits_the_configured_seconds(self):
        self.assertEqual(self.call(LOOP, RateLimited()), (2.0, None))  # stock: the default 2 s burst
        self.apply()
        self.assertEqual(self.call(LOOP, RateLimited()), (30.0, "loopback_rate_limit"))

    def test_the_rate_limit_error_class_counts_even_without_a_status(self):
        class RateLimitError(Exception):
            pass

        self.apply()
        self.assertEqual(self.call(LOOP, RateLimitError())[0], 30.0)

    def test_other_hosts_and_other_errors_keep_the_default(self):
        self.apply()
        self.assertEqual(self.call("https://proxy.example.com", RateLimited()), (2.0, None))
        self.assertEqual(self.call("https://openrouter.ai/api/v1", RateLimited()), (2.0, None))
        self.assertEqual(self.call(LOOP, ValueError("boom")), (2.0, None))

    def test_the_setting_changes_the_wait_and_zero_turns_it_off(self):
        self.settings_now["backoff_seconds"] = 12
        self.apply()
        self.assertEqual(self.call(LOOP, RateLimited())[0], 12.0)
        self.settings_now["backoff_seconds"] = 0
        self.assertEqual(self.call(LOOP, RateLimited()), (2.0, None))

    def test_a_longer_default_is_never_shortened(self):
        self.apply()
        self.assertEqual(self.call(LOOP, RateLimited(), default=60.0)[0], 60.0)

    def test_hermes_own_provider_policy_is_left_alone(self):
        original = self.retry.adaptive_rate_limit_backoff
        self.retry.adaptive_rate_limit_backoff = lambda attempt, **kw: (9.0, "zai_coding_overload_long")
        self.consumer.adaptive_rate_limit_backoff = None
        self.apply()
        self.assertEqual(self.call(LOOP, RateLimited()), (9.0, "zai_coding_overload_long"))
        self.retry.adaptive_rate_limit_backoff = original


class FailClosedTest(RuntimeTest):
    # WHY: a Hermes update can move or reshape a target. We must then do NOTHING (stock behaviour), say so, and never crash it.
    def test_a_hermes_that_already_honours_loopback_is_left_alone(self):
        self.rp._anthropic_base_url_override_ok = lambda url: True
        result = self.apply()
        self.assertIn("honor_loopback_url", [item["patch"] for item in result["skipped"]])
        self.assertTrue(any("already supported" in item["reason"] for item in result["skipped"]))
        self.assertNotIn("honor_loopback_url", [item["patch"] for item in result["applied"]])

    def test_a_hermes_that_already_waits_on_a_loopback_429_is_left_alone(self):
        self.retry.adaptive_rate_limit_backoff = lambda attempt, *, base_url, model, error, default_wait, short_attempts=3: (30.0, "loopback_rate_limit")
        result = self.apply()
        self.assertIn("loopback_backoff", [item["patch"] for item in result["skipped"]])

    def test_a_changed_signature_is_not_wrapped_and_is_reported_with_a_warning(self):
        self.adapter.build_anthropic_client = lambda token, url=None: ("client", token, url)
        with self.assertLogs("positronick.proxy", level="WARNING") as logs:
            result = self.apply()
        self.assertIn("prefer_configured_route", [item["patch"] for item in result["skipped"]])
        self.assertTrue(any("NOT applied" in line and "stock behaviour" in line for line in logs.output))
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG), ("client", "k", CATALOG))

    def test_a_missing_target_is_skipped_not_fatal(self):
        del self.retry.adaptive_rate_limit_backoff
        with self.assertLogs("positronick.proxy", level="WARNING"):
            result = self.apply()
        reasons = {item["patch"]: item["reason"] for item in result["skipped"]}
        self.assertIn("target missing", reasons["loopback_backoff"])
        self.assertIn("honor_loopback_url", [item["patch"] for item in result["applied"]])  # the others still apply

    def test_a_missing_module_is_skipped_not_fatal(self):
        mods = dict(self.mods)

        def resolve(name):
            if name == "agent.retry_utils":
                raise ImportError("no module named agent.retry_utils")
            return mods[name]

        with self.assertLogs("positronick.proxy", level="WARNING"):
            result = proxy.apply(resolve=resolve, settings=lambda p: dict(self.settings_now), profile=lambda: "x", config=lambda: self.config_now, force=True)
        self.assertEqual(len(result["applied"]), 3)

    def test_the_environment_kill_switch_does_nothing_at_all(self):
        os.environ["POSITRONICK_PROXY"] = "off"
        result = self.apply()
        self.assertEqual(result["applied"], [])
        self.assertTrue(result["off_by_env"])
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))

    def test_the_kill_switch_also_works_after_applying(self):
        self.apply()
        os.environ["POSITRONICK_PROXY"] = "off"
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertEqual(self.retry.adaptive_rate_limit_backoff(1, base_url=LOOP, model="m", error=RateLimited(), default_wait=2.0), (2.0, None))

    def test_applying_twice_wraps_once(self):
        self.apply()
        wrapped = self.adapter.build_anthropic_client
        result = proxy.apply()  # Hermes imports the plugin once per process, but a second register() must not double-wrap
        self.assertIs(self.adapter.build_anthropic_client, wrapped)  # not wrapped a second time
        self.assertEqual(len(result["applied"]), 4)
        proxy.revert()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)  # one revert is enough

    def test_revert_restores_every_original(self):
        stock = (self.rp._anthropic_base_url_override_ok, self.rp._anthropic_cfg_base_url, self.adapter.build_anthropic_client, self.retry.adaptive_rate_limit_backoff)
        self.apply()
        proxy.revert()
        now = (self.rp._anthropic_base_url_override_ok, self.rp._anthropic_cfg_base_url, self.adapter.build_anthropic_client, self.retry.adaptive_rate_limit_backoff)
        self.assertEqual(stock, now)
        self.assertEqual(proxy.status()["applied"], [])

    def test_the_status_names_what_was_applied_and_the_hermes_version(self):
        result = self.apply()
        self.assertEqual(
            sorted(item["patch"] for item in result["applied"]),
            ["configured_route", "honor_loopback_url", "loopback_backoff", "prefer_configured_route"],
        )
        self.assertIn("hermes", result)
        self.assertEqual(next(item for item in result["applied"] if item["patch"] == "prefer_configured_route")["rebound_modules"], 1)  # the consumer


class FailClosedSettingsTest(RuntimeTest):
    """F2: when the settings cannot be read, Hermes keeps its stock behaviour (the switch fails OFF, never on), and the status says why."""

    def boom(self, profile=None):
        raise RuntimeError("database is locked")

    def apply_with(self, settings):
        return proxy.apply(resolve=lambda name: self.mods[name], settings=settings, profile=lambda: "scout",
                           config=lambda: dict(self.config_now), force=True)

    def assert_stock(self):
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertEqual(self.retry.adaptive_rate_limit_backoff(1, base_url=LOOP, model="m", error=RateLimited(), default_wait=2.0), (2.0, None))

    def test_a_settings_read_that_raises_means_stock_behaviour(self):
        self.apply_with(self.boom)
        self.assert_stock()

    def test_a_settings_answer_that_carries_an_error_and_enabled_false_means_stock_behaviour(self):
        self.apply_with(lambda p: {"enabled": False, "base_url": None, "backoff_seconds": 30, "prefer_over_remembered": True,
                                   "source": {}, "error": "no such table: proxy_settings"})
        self.assert_stock()

    def test_the_reason_is_in_the_status_and_logged_once(self):
        result = self.apply_with(self.boom)
        with self.assertLogs("positronick.proxy", level="WARNING") as logs:
            self.rp._anthropic_base_url_override_ok(LOOP)
            self.rp._anthropic_base_url_override_ok(LOOP)
        self.assertEqual(sum("settings" in line for line in logs.output), 1)
        reasons = proxy.status()["fail_closed"]
        self.assertEqual(len(reasons), 1)
        self.assertIn("database is locked", reasons[0])
        self.assertIn("applied", result)

    def test_default_settings_fall_back_to_off_when_the_settings_module_cannot_load(self):
        original = proxy._load_settings_module
        proxy._load_settings_module = lambda: (_ for _ in ()).throw(ImportError("gone"))
        try:
            answer = proxy.default_settings("scout")
        finally:
            proxy._load_settings_module = original
        self.assertIs(answer["enabled"], False)

    def test_a_ready_check_that_fails_leaves_hermes_untouched_and_says_so(self):
        def not_ready():
            raise RuntimeError("settings storage is not ready: no such table")

        with self.assertLogs("positronick.proxy", level="WARNING"):
            result = proxy.apply(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "x",
                                 config=lambda: self.config_now, force=True, ready=not_ready)
        self.assertEqual(result["applied"], [])
        self.assertIn("not ready", result["skipped"][0]["reason"])
        self.assert_stock()

    # F3: a hot load that found the storage not ready must be able to try again at the next register(), not stay off until a restart.
    def test_a_not_ready_start_is_retried_on_the_next_apply(self):
        state = {"ready": False}

        def ready():
            if not state["ready"]:
                raise RuntimeError("no such table")

        kwargs = dict(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "x",
                      config=lambda: self.config_now, ready=ready)
        with self.assertLogs("positronick.proxy", level="WARNING"):
            first = proxy.apply(force=True, **kwargs)
        self.assertEqual(first["applied"], [])
        state["ready"] = True
        second = proxy.apply(**kwargs)  # no force: the same call a second register() makes
        self.assertEqual(len(second["applied"]), 4)

    def test_the_ready_check_runs_before_any_wrapper_is_installed(self):
        order = []
        original = self.adapter.build_anthropic_client

        def ready():
            order.append(("ready", self.adapter.build_anthropic_client is original))

        proxy.apply(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "x",
                    config=lambda: self.config_now, force=True, ready=ready)
        self.assertEqual(order, [("ready", True)])


class LivenessTest(RuntimeTest):
    """F3: after `hermes plugins remove/disable` Hermes disposes the plugin's registrations; the wrappers must then pass through."""

    def test_wrappers_pass_through_once_the_plugin_is_no_longer_alive(self):
        alive = {"now": True}
        proxy.set_alive(lambda: alive["now"])
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)
        alive["now"] = False
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertEqual(self.retry.adaptive_rate_limit_backoff(1, base_url=LOOP, model="m", error=RateLimited(), default_wait=2.0), (2.0, None))
        self.assertFalse(proxy.status()["alive"])
        alive["now"] = True
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)

    def test_a_liveness_probe_that_raises_counts_as_not_alive(self):
        proxy.set_alive(lambda: (_ for _ in ()).throw(RuntimeError("x")))
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_without_a_probe_the_plugin_counts_as_alive(self):
        proxy.set_alive(None)
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)

    # F3: a newer copy of this module (a hot update) must not stack its wrappers on the older copy's.
    def test_a_second_copy_of_the_module_replaces_the_first_copys_wrappers_instead_of_stacking(self):
        calls = []
        original = self.adapter.build_anthropic_client

        def counting(api_key, base_url=None, timeout=None, *, drop_context_1m_beta=False):
            calls.append(base_url)
            return original(api_key, base_url, timeout, drop_context_1m_beta=drop_context_1m_beta)

        self.adapter.build_anthropic_client = counting
        self.apply()  # copy one wraps
        spec = importlib.util.spec_from_file_location("positronick_proxy_runtime_copy2", ROOT / "proxy_runtime.py")
        copy2 = importlib.util.module_from_spec(spec)
        sys.modules["positronick_proxy_runtime_copy2"] = copy2
        spec.loader.exec_module(copy2)
        self.addCleanup(lambda: (copy2.revert(), sys.modules.pop("positronick_proxy_runtime_copy2", None)))
        result = copy2.apply(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "scout",
                             config=lambda: dict(self.config_now), force=True)
        self.assertIn("prefer_configured_route", [item["patch"] for item in result["applied"]])
        self.adapter.build_anthropic_client("k", CATALOG)
        self.assertEqual(calls, [LOOP], "one layer: the original is reached once, with the rewritten URL")
        copy2.revert()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)


class ProviderScopeTest(RuntimeTest):
    """F4: a proxy URL set in the plugin applies to bots that use Anthropic, not to every bot that happens to build an Anthropic client."""

    other = {"provider": "xai-oauth", "base_url": "https://api.x.ai/v1"}

    def test_the_explicit_url_is_not_used_for_a_model_config_of_another_provider(self):
        self.settings_now["base_url"] = "http://127.0.0.1:4000"
        self.apply()
        for provider in ("openrouter", "xai-oauth", "openai-codex"):
            self.assertEqual(self.rp._anthropic_cfg_base_url({"provider": provider}), "", provider)
        self.assertEqual(self.rp._anthropic_cfg_base_url({"provider": "anthropic"}), "http://127.0.0.1:4000")
        self.assertEqual(self.rp._anthropic_cfg_base_url({"provider": "auto"}), "http://127.0.0.1:4000")
        self.assertEqual(self.rp._anthropic_cfg_base_url({}), "http://127.0.0.1:4000")

    def test_a_client_for_a_bot_on_another_provider_is_not_redirected_by_the_explicit_url(self):
        self.settings_now["base_url"] = "http://127.0.0.1:4000"
        self.config_now = dict(self.other)
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_a_bot_that_is_explicitly_enabled_is_redirected_whatever_its_main_provider(self):
        self.settings_now.update(base_url="http://127.0.0.1:4000", source={"enabled": "bot"})
        self.config_now = dict(self.other)
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], "http://127.0.0.1:4000")
        self.assertEqual(self.rp._anthropic_cfg_base_url({"provider": "xai-oauth"}), "http://127.0.0.1:4000")

    def test_global_enablement_alone_is_not_an_explicit_bot_choice(self):
        self.settings_now.update(base_url="http://127.0.0.1:4000", source={"enabled": "global"})
        self.config_now = dict(self.other)
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)


class RouteAgreementTest(RuntimeTest):
    """F7: a redirected client's agent still believes it talks to api.anthropic.com. Every Hermes decision keyed on that URL that the
    plugin can keep consistent is tested here; the rest are listed in the README ("What a redirected session looks like")."""

    def call(self, url):
        return self.retry.adaptive_rate_limit_backoff(1, base_url=url, model="m", error=RateLimited(), default_wait=2.0)

    def test_a_429_on_a_redirected_session_waits_like_one_routed_to_the_proxy(self):
        self.apply()
        self.assertEqual(self.call(LOOP), (30.0, "loopback_rate_limit"))
        self.assertEqual(self.call(CATALOG), (30.0, "loopback_rate_limit"), "the agent still says api.anthropic.com")

    def test_without_a_configured_route_a_429_from_the_catalog_host_keeps_the_default(self):
        self.config_now = {"provider": "anthropic", "base_url": CATALOG}
        self.apply()
        self.assertEqual(self.call(CATALOG), (2.0, None))

    def test_a_bot_on_another_provider_keeps_the_default_wait_for_the_catalog_host(self):
        self.config_now = {"provider": "xai-oauth", "base_url": LOOP}
        self.apply()
        self.assertEqual(self.call(CATALOG), (2.0, None))

    def test_prefer_over_remembered_false_means_the_session_is_not_redirected_so_no_extra_wait(self):
        self.settings_now["prefer_over_remembered"] = False
        self.apply()
        self.assertEqual(self.call(CATALOG), (2.0, None))


class BuildFailureTest(RuntimeTest):
    # F9: if building the loopback client fails, the error must reach Hermes. Quietly building a client for api.anthropic.com would send
    # the proxy's key to Anthropic, the very thing this feature exists to stop.
    def test_a_failure_building_the_redirected_client_is_not_swallowed(self):
        seen = []

        def failing(api_key, base_url=None, timeout=None, *, drop_context_1m_beta=False):
            seen.append(base_url)
            raise ValueError("cannot build")

        self.adapter.build_anthropic_client = failing
        self.apply()
        with self.assertRaises(ValueError):
            self.adapter.build_anthropic_client("tc-key", CATALOG)
        self.assertEqual(seen, [LOOP], "never retried against api.anthropic.com")

    def test_a_failure_in_the_route_lookup_still_falls_back_to_the_original_call(self):
        def boom():
            raise RuntimeError("config unreadable")

        proxy.apply(resolve=lambda name: self.mods[name], settings=lambda p: dict(self.settings_now), profile=lambda: "x", config=boom, force=True)
        with self.assertLogs("positronick.proxy", level="WARNING") as logs:
            self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
            self.adapter.build_anthropic_client("k", CATALOG)
        self.assertEqual(len(logs.output), 2, "every fallback is logged, not just the first")
        self.assertFalse(any("config unreadable" in line for line in logs.output), "no exception text in the log")


class RebindSafetyTest(RuntimeTest):
    # F11: looking for `from x import name` copies must not trigger a lazy module's __getattr__ (an import, a warning).
    def test_the_rebind_scan_does_not_touch_module_getattr(self):
        touched = []

        class Lazy(types.ModuleType):
            def __getattr__(self, name):
                touched.append(name)
                raise AttributeError(name)

        lazy = Lazy("fake_lazy_module")
        sys.modules["fake_lazy_module"] = lazy
        self.addCleanup(lambda: sys.modules.pop("fake_lazy_module", None))
        self.apply()
        proxy.revert()
        self.assertEqual(touched, [])


class N1EmptyUrlTest(RuntimeTest):
    # N1: the 429 wait is for the proxy (a loopback URL) or for a session whose agent still says api.anthropic.com. An EMPTY or missing
    # URL is neither: a different provider's call that lost its URL must keep Hermes's own wait.
    def call(self, url, model="gpt-5"):
        return self.retry.adaptive_rate_limit_backoff(1, base_url=url, model=model, error=RateLimited(), default_wait=2.0)

    def test_an_empty_or_missing_base_url_keeps_the_default_wait(self):
        self.apply()
        self.assertEqual(self.call(""), (2.0, None))
        self.assertEqual(self.call(None), (2.0, None))
        self.assertEqual(self.call("None"), (2.0, None))  # run_agent passes str(base_url)

    def test_the_catalog_host_with_a_route_still_waits(self):
        self.apply()
        self.assertEqual(self.call(CATALOG, "claude-sonnet-4-5"), (30.0, "loopback_rate_limit"))
        self.assertEqual(self.call("https://API.anthropic.com/v1"), (30.0, "loopback_rate_limit"))


class N2ConfiguredRouteGuardTest(RuntimeTest):
    # N2: the module promises "if our own code raises, the original answer is used". It must hold for every wrapper.
    def test_a_failure_in_the_plugins_own_code_returns_the_original_answer(self):
        self.settings_now["base_url"] = "http://127.0.0.1:4000"
        self.apply()
        original = proxy._allows_provider
        proxy._allows_provider = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("bug"))
        try:
            self.assertEqual(self.rp._anthropic_cfg_base_url({"base_url": CATALOG}), CATALOG)
            self.assertEqual(self.rp._anthropic_cfg_base_url({}), "")
        finally:
            proxy._allows_provider = original

    def test_the_env_lookup_failing_returns_the_original_answer(self):
        self.apply()
        os.environ["ANTHROPIC_BASE_URL"] = LOOP
        original = proxy.is_loopback_url
        proxy.is_loopback_url = lambda url: (_ for _ in ()).throw(RuntimeError("bug"))
        try:
            self.assertEqual(self.rp._anthropic_cfg_base_url({}), "")
        finally:
            proxy.is_loopback_url = original

    # An answer that carries an error is "could not read the settings": OFF, even if it also says enabled (effective() never does).
    def test_an_error_beside_enabled_true_still_means_stock_behaviour(self):
        proxy.apply(
            resolve=lambda name: self.mods[name], profile=lambda: "x", config=lambda: dict(self.config_now), force=True,
            settings=lambda p: {"enabled": True, "base_url": None, "backoff_seconds": 30, "prefer_over_remembered": True, "source": {},
                                "error": "no such table: proxy_settings"},
        )
        self.assertFalse(self.rp._anthropic_base_url_override_ok(LOOP))
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertIn("no such table", proxy.status()["fail_closed"][0])


class OwnAddressTest(RuntimeTest):
    """Whose ``ANTHROPIC_BASE_URL``: what Hermes answers for the bot is final. The process environment can hold another bot's."""

    config = {"provider": "anthropic"}

    def routes(self):
        """What each of the two functions says: the address of a new client, and the one for a session that remembered Anthropic's own."""
        return self.rp._anthropic_cfg_base_url({}), self.adapter.build_anthropic_client("k", CATALOG)["base_url"]

    def setUp(self):
        super().setUp()
        os.environ["ANTHROPIC_BASE_URL"] = LOOP
        self.apply()
        self.assertEqual(self.routes(), (LOOP, LOOP))

    def test_none_from_hermes_is_an_answer(self):
        for none in ("", None):
            with self.subTest(none=none):
                self.mods["hermes_cli.runtime_provider"].get_secret_str = lambda name, default="": none
                self.assertEqual(self.routes(), ("", CATALOG))

    def test_a_read_that_fails_gives_no_address(self):
        def refuse(name, default=""):
            raise RuntimeError("which bot?")
        self.mods["hermes_cli.runtime_provider"].get_secret_str = refuse
        self.assertEqual(self.routes(), ("", CATALOG))

    def test_a_runtime_module_without_the_reader_still_asks_hermes(self):
        del self.mods["hermes_cli.runtime_provider"].get_secret_str
        with mock.patch.dict(sys.modules, {"agent.secret_scope": types.SimpleNamespace(get_secret_str=lambda name, default="": "")}):
            self.assertEqual(self.routes(), ("", CATALOG))

    def test_a_reader_that_does_not_load_gives_no_address(self):
        del self.mods["hermes_cli.runtime_provider"].get_secret_str
        for error in (ImportError("broken"), ModuleNotFoundError("no such module", name="something_it_needs")):
            with self.subTest(error=error), mock.patch.object(proxy.importlib, "import_module", side_effect=error):
                self.assertEqual(self.routes(), ("", CATALOG))

    def test_only_a_hermes_without_the_reader_uses_the_process_environment(self):
        del self.mods["hermes_cli.runtime_provider"].get_secret_str
        with mock.patch.dict(sys.modules, {"agent.secret_scope": types.ModuleType("agent.secret_scope")}):
            self.assertEqual(self.routes(), (LOOP, LOOP))
        for name in ("agent", "agent.secret_scope"):
            with self.subTest(missing=name), mock.patch.object(proxy.importlib, "import_module", side_effect=ModuleNotFoundError("not there", name=name)):
                self.assertEqual(self.routes(), (LOOP, LOOP))


class N4LivenessTest(RuntimeTest):
    # N4: a gateway can load the plugin for several profile scopes, each with its own registration. One disposed registration must not
    # switch the proxy off for the others, and the last one going must (and reverts).
    def test_the_proxy_stays_on_while_any_registration_is_alive(self):
        first, second = {"on": True}, {"on": True}
        proxy.set_alive(lambda: first["on"])
        proxy.set_alive(lambda: second["on"])
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)
        first["on"] = False
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)
        second["on"] = False
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)
        self.assertFalse(proxy.status()["alive"])

    def test_releasing_one_registration_reverts_only_when_none_is_left(self):
        probe_a, probe_b = (lambda: True), (lambda: True)
        proxy.set_alive(probe_a)
        proxy.set_alive(probe_b)
        self.apply()
        proxy.release(probe_a)
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)
        self.assertEqual(len(proxy.status()["applied"]), 4)
        proxy.release(probe_b)
        self.assertEqual(proxy.status()["applied"], [])
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)

    def test_releasing_an_unknown_probe_changes_nothing(self):
        proxy.set_alive(lambda: True)
        self.apply()
        proxy.release(lambda: True)
        self.assertEqual(len(proxy.status()["applied"]), 4)

    def test_a_dead_probe_is_dropped_when_the_next_one_registers(self):
        proxy.set_alive(lambda: False)
        proxy.set_alive(lambda: True)
        self.assertEqual(len(proxy._state["alive"]), 1)


class N5ReleaseMarkerTest(RuntimeTest):
    # N5: after the LAST registration unloads there are no probes left, which used to read as "no probe ever installed" = alive. A
    # wrapper kept somewhere other than a module attribute (a reference taken earlier) would then redirect again.
    def test_a_wrapper_reference_held_elsewhere_passes_through_after_the_last_unload(self):
        probe = lambda: True  # noqa: E731
        proxy.set_alive(probe)
        self.apply()
        held = self.adapter.build_anthropic_client  # a reference the module attribute swap does not reach
        self.assertEqual(held("k", CATALOG)["base_url"], LOOP)
        proxy.release(probe)
        self.assertEqual(held("k", CATALOG)["base_url"], CATALOG)
        self.assertFalse(proxy.is_alive())
        self.assertFalse(proxy.status()["alive"])

    def test_a_registration_after_the_unload_switches_it_on_again(self):
        first = lambda: True  # noqa: E731
        proxy.set_alive(first)
        self.apply()
        proxy.release(first)
        proxy.set_alive(lambda: True)
        self.assertTrue(proxy.is_alive())
        self.apply()
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], LOOP)

    def test_clearing_the_probes_clears_the_marker(self):
        probe = lambda: True  # noqa: E731
        proxy.set_alive(probe)
        proxy.release(probe)
        proxy.set_alive(None)
        self.assertTrue(proxy.is_alive(), "no probe ever installed (a test, or a Hermes without handles) counts as alive")

    def test_releasing_one_of_two_does_not_set_the_marker(self):
        a, b = (lambda: True), (lambda: True)
        proxy.set_alive(a)
        proxy.set_alive(b)
        proxy.release(a)
        self.assertTrue(proxy.is_alive())


class UnloadRecordTest(RuntimeTest):
    # Info: after `plugins disable/remove` the wrappers are gone but the database row still listed the patches as applied, so the app's
    # Proxy screen would show a stale "applied". The last unload re-records the row: nothing applied, and why.
    def setUp(self):
        super().setUp()
        self.recorded = []
        recorded = self.recorded

        class Settings:
            @staticmethod
            def record_runtime(pid, role, hermes, applied, skipped):
                recorded.append({"pid": pid, "role": role, "applied": applied, "skipped": skipped})

        self._load = proxy._load_settings_module
        proxy._load_settings_module = lambda: Settings
        self.addCleanup(lambda: setattr(proxy, "_load_settings_module", self._load))

    def test_the_last_unload_leaves_a_row_that_says_nothing_is_applied_and_why(self):
        probe = lambda: True  # noqa: E731
        proxy.set_alive(probe)
        self.apply()
        self.recorded.clear()
        proxy.release(probe)
        self.assertEqual(len(self.recorded), 1)
        row = self.recorded[0]
        self.assertEqual(row["pid"], os.getpid())
        self.assertEqual(row["applied"], [])
        reasons = " ".join(item["reason"] for item in row["skipped"])
        self.assertIn("unloaded", reasons)
        self.assertIn("restart", reasons.lower())
        self.assertEqual(row["skipped"][0]["patch"], "all")

    def test_an_unload_that_leaves_another_registration_does_not_touch_the_row(self):
        a, b = (lambda: True), (lambda: True)
        proxy.set_alive(a)
        proxy.set_alive(b)
        self.apply()
        self.recorded.clear()
        proxy.release(a)
        self.assertEqual(self.recorded, [])

    def test_a_failing_recorder_never_breaks_the_unload(self):
        proxy._load_settings_module = lambda: (_ for _ in ()).throw(RuntimeError("db gone"))
        probe = lambda: True  # noqa: E731
        proxy.set_alive(probe)
        self.apply()
        proxy.release(probe)  # must not raise
        self.assertEqual(self.adapter.build_anthropic_client("k", CATALOG)["base_url"], CATALOG)


class HelpersTest(unittest.TestCase):
    def test_loopback_detection(self):
        for url in ("http://127.0.0.1:3456", "https://127.0.0.1", "HTTP://127.0.0.1:80/x"):
            self.assertTrue(proxy.is_loopback_url(url), url)
        for url in ("", None, "http://0.0.0.0", "http://10.0.0.1", "http://127.0.0.1.nip.io", "127.0.0.1:3456", "file:///tmp/x", "http://[::2]/",
                    "https://localhost", "http://[::1]:1/x", "HTTP://LOCALHOST:80", "http://127.0.0.2"):
            self.assertFalse(proxy.is_loopback_url(url), url)

    def test_catalog_detection(self):
        for url in ("", None, CATALOG, "https://api.anthropic.com/v1", "HTTPS://API.ANTHROPIC.COM"):
            self.assertTrue(proxy.is_catalog_url(url), url)
        for url in (LOOP, "https://api.anthropic.com.evil.com", "https://claude.ai"):
            self.assertFalse(proxy.is_catalog_url(url), url)

    def test_current_profile_from_the_home_directory(self):
        from unittest import mock

        with mock.patch.dict(sys.modules, {"hermes_constants": types.SimpleNamespace(get_hermes_home=lambda: "/x/.hermes/profiles/scout")}):
            self.assertEqual(proxy.current_profile(), "scout")
        with mock.patch.dict(sys.modules, {"hermes_constants": types.SimpleNamespace(get_hermes_home=lambda: "/x/.hermes")}):
            self.assertEqual(proxy.current_profile(), "default")


if __name__ == "__main__":
    unittest.main()
