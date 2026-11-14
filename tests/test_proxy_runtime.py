"""v0.4 proxy runtime: the four wrappers, against fakes shaped like STOCK Hermes (hermetic: no real Hermes module is touched).

Each behaviour is asserted BEFORE ``apply()`` (that is stock Hermes: the bug) and AFTER it (the fix), so a test cannot pass by accident.
Run: HERMES_HOME=<temp> <hermes python> -m unittest discover -s tests -v
"""
import importlib.util
import logging
import os
import pathlib
import sys
import types
import unittest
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
        proxy._warned.clear()
        self.mods, self.consumer = make_stock()
        sys.modules["fake_agent.run_agent"] = self.consumer
        self.profile = "scout"
        self.settings_now = dict(self.settings)
        self.config_now = dict(self.config)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        proxy.revert()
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

    def test_localhost_and_ipv6_loopback_are_honoured_too(self):
        self.apply()
        for url in ("http://localhost:3456", "http://[::1]:3456", "https://127.0.0.1:8443/x"):
            self.assertTrue(self.rp._anthropic_base_url_override_ok(url), url)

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
        self.assertEqual(self.call(CATALOG, RateLimited()), (2.0, None))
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


class HelpersTest(unittest.TestCase):
    def test_loopback_detection(self):
        for url in ("http://127.0.0.1:3456", "https://localhost", "http://[::1]:1/x", "HTTP://LOCALHOST:80"):
            self.assertTrue(proxy.is_loopback_url(url), url)
        for url in ("", None, "http://0.0.0.0", "http://10.0.0.1", "http://127.0.0.1.nip.io", "127.0.0.1:3456", "file:///tmp/x", "http://[::2]/"):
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
