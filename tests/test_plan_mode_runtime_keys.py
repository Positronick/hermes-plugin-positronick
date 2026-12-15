"""Plan mode: WHICH config keys mean "this chat runs on the Codex runtime" (t_63a8e7e7, QA's finding on cec4d45).

The other plan-mode tests stub ``configured_runtime``, so nothing pinned the keys. These tests run the REAL ``configured_runtime`` over REAL
YAML written to the temp ``config.yaml``, read through a loader that behaves like stock's ``load_config_readonly`` (parse the file; a file that
does not parse is served as a ``FailedConfigRead``: a dict with ``read_error``, hermes_cli/config_read_errors.py:125). Stock itself is not
imported, so the suite stays hermetic; the dev probe (not in the suite) compares every row of the table with stock's real resolver.

Stock selects Codex from: ``model.openai_runtime`` (runtime_provider.py:357-361), ``model.api_mode`` (agent/agent_init.py:271-284), and the
``api_mode`` / ``transport`` of the provider entry the request names (``providers.<p>``: runtime_provider_custom.py:177; legacy
``custom_providers``: :197, folded by config_providers.py:243). Which entry a chat requests is not decided by ``model.provider`` alone: a launch
flag (``HERMES_TUI_PROVIDER``), a composer pick and the fallback chain pick others (t_8e1601f3, QA's Q5a-Q6 on 64b70df). Daneel's ruling (option A):
ANY such selector anywhere in the config counts, active or not, so the table has no "a non-active provider is not Codex" row any more.

Everything runs against a TEMP HERMES_HOME.
Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_plan_mode_runtime_keys -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import os
import pathlib
import sys
import textwrap
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _yaml_read  # noqa: E402  (stock's loader, never PyYAML: stock 1.0 does not ship it)
from test_plan_mode_safety import SafetyTest  # noqa: E402

CODEX = "codex_app_server"
AUTO = "auto"
VETO = "veto"  # configured_runtime raises: unknown is unknown
VETO_UNREADABLE = "veto: config unreadable"  # ... because the YAML did not parse: plan_mode.py:435 raises RuntimeError("config unreadable: ...") from the loader's FailedConfigRead


def row(name, yaml_text, expected, env=None):
    return (name, textwrap.dedent(yaml_text).lstrip("\n"), expected, env or {})


# (name, config.yaml, what configured_runtime answers, HERMES_INFERENCE_PROVIDER)
TABLE = [
    row("model.openai_runtime", """
        model: {provider: openai, default: gpt-5, openai_runtime: codex_app_server}
        """, CODEX),
    row("model.openai_runtime, other case and spaces", """
        model: {provider: openai, openai_runtime: " Codex_App_Server "}
        """, CODEX),
    row("model.api_mode", """
        model: {provider: openai, default: gpt-5, api_mode: codex_app_server}
        """, CODEX),
    row("providers.<p>.api_mode", """
        model: {provider: myprov, default: gpt-5}
        providers:
          myprov: {api: "https://api.openai.com/v1", api_mode: codex_app_server}
        """, CODEX),
    row("providers.<p>.transport", """
        model: {provider: myprov, default: gpt-5}
        providers:
          myprov: {api: "https://api.openai.com/v1", transport: codex_app_server}
        """, CODEX),
    row("providers.<p>.apiMode (camelCase: stock ignores it here; this is stricter)", """
        model: {provider: myprov, default: gpt-5}
        providers:
          myprov: {api: "https://api.openai.com/v1", apiMode: codex_app_server}
        """, CODEX),
    row("providers.<p>.api_mode, mixed case and spaces", """
        model: {provider: myprov}
        providers:
          myprov: {api: "https://x", api_mode: " Codex_App_Server "}
        """, CODEX),
    row("providers entry found by its name field, provider written in another case", """
        model: {provider: MyProv, default: gpt-5}
        providers:
          key1: {name: myprov, api: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("providers entry found by its custom: slug", """
        model: {provider: "custom:myprov"}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("custom_providers (legacy list) api_mode", """
        model: {provider: legacy-one, default: gpt-5}
        custom_providers:
          - {name: legacy-one, base_url: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("custom_providers (legacy list) transport", """
        model: {provider: legacy-one}
        custom_providers:
          - {name: legacy-one, base_url: "https://x", transport: codex_app_server}
        """, CODEX),
    row("custom_providers entry found by a display name with a space", """
        model: {provider: my-legacy}
        custom_providers:
          - {name: My Legacy, base_url: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("custom_providers: the second entry matches", """
        model: {provider: two}
        custom_providers:
          - {name: one, base_url: "https://x", api_mode: chat_completions}
          - {name: two, base_url: "https://y", api_mode: codex_app_server}
        """, CODEX),
    row("custom_providers (legacy list) apiMode, camelCase (stock folds it into api_mode)", """
        model: {provider: legacy-one}
        custom_providers:
          - {name: legacy-one, base_url: "https://x", apiMode: codex_app_server}
        """, CODEX),
    row("model.api_mode on a named custom provider", """
        model: {provider: myprov, api_mode: codex_app_server}
        providers:
          myprov: {api: "https://x"}
        """, CODEX),
    row("model.provider auto and an entry named auto says codex: every entry counts", """
        model: {provider: auto}
        providers:
          auto: {api: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("provider named only by HERMES_INFERENCE_PROVIDER (no model.provider)", """
        model: {default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX, {"HERMES_INFERENCE_PROVIDER": "myprov"}),
    # -- option A: a NON-active provider counts (a launch flag, a composer pick or a fallback can pick it) ---------------
    row("a NON-active provider says codex (providers)", """
        model: {provider: myprov, default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: chat_completions}
          other: {api: "https://y", api_mode: codex_app_server}
        """, CODEX),
    row("a NON-active provider says codex (custom_providers)", """
        model: {provider: myprov}
        providers:
          myprov: {api: "https://x"}
        custom_providers:
          - {name: other, base_url: "https://y", api_mode: codex_app_server}
        """, CODEX),
    row("a provider entry says codex and no model.provider names anything", """
        model: {default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("a disabled provider entry says codex (stock skips it; this is stricter)", """
        model: {provider: openrouter}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server, enabled: false}
        """, CODEX),
    row("Q6 requested provider: HERMES_TUI_PROVIDER names the codex entry, model.provider is another", """
        model: {provider: openrouter, default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX, {"HERMES_TUI_PROVIDER": "myprov"}),
    row("Q5a fallback_providers names a providers entry that says codex", """
        model: {provider: anthropic, default: claude-x}
        fallback_providers:
          - {provider: myprov, model: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX),
    row("Q5b legacy fallback_model (a mapping) names a custom_providers entry that says codex", """
        model: {provider: anthropic, default: claude-x}
        fallback_model: {provider: legacy-one, model: gpt-5}
        custom_providers:
          - {name: legacy-one, base_url: "https://x", transport: codex_app_server}
        """, CODEX),
    row("Q5c fallback_providers entry with its own api_mode, no providers entry", """
        model: {provider: anthropic, default: claude-x}
        fallback_providers:
          - {provider: openrouter, model: gpt-5, api_mode: codex_app_server}
        """, CODEX),
    row("fallback_providers entry with its own transport, the second of two", """
        model: {provider: anthropic}
        fallback_providers:
          - {provider: openrouter, model: a, api_mode: chat_completions}
          - {provider: openrouter, model: b, transport: " Codex_App_Server "}
        """, CODEX),
    row("legacy fallback_model (a mapping) with its own api_mode", """
        model: {provider: anthropic}
        fallback_model: {provider: openrouter, model: gpt-5, api_mode: codex_app_server}
        """, CODEX),
    row("legacy fallback_model as a list with its own apiMode", """
        model: {provider: anthropic}
        fallback_model:
          - {provider: openrouter, model: gpt-5, apiMode: codex_app_server}
        """, CODEX),
    # -- not Codex ----------------------------------------------------------------------------------------------------
    row("the active provider has its own, different mode", """
        model: {provider: myprov}
        providers:
          myprov: {api: "https://x", api_mode: codex_responses, transport: anthropic_messages}
        """, AUTO),
    row("model.openai_runtime: auto", """
        model: {provider: openai, openai_runtime: auto}
        """, AUTO),
    row("no runtime keys at all", """
        model: {provider: openai, default: gpt-5}
        """, AUTO),
    row("empty config", "{}\n", AUTO),
    row("model is a plain string", "model: gpt-5\n", AUTO),
    row("an entry that is not a mapping is skipped", """
        model: {provider: myprov}
        providers:
          myprov: just-a-string
        custom_providers:
          - not-a-mapping
        """, AUTO),
    row("api_mode that is not a string is no selector", """
        model: {provider: myprov}
        providers:
          myprov: {api: "https://x", api_mode: 5, transport: [codex_app_server]}
        """, AUTO),
    row("fallback entries that name no codex anywhere", """
        model: {provider: anthropic, default: claude-x}
        fallback_providers:
          - {provider: openrouter, model: gpt-5, api_mode: chat_completions}
          - not-a-mapping
        fallback_model: {provider: myprov, model: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_responses}
        """, AUTO),
    row("HERMES_TUI_PROVIDER names a built-in whose default runtime is not codex_app_server (stock's table has none)", """
        model: {provider: openrouter, default: gpt-5}
        """, AUTO, {"HERMES_TUI_PROVIDER": "openai-codex", "HERMES_INFERENCE_PROVIDER": "openai"}),
    row("HERMES_TUI_PROVIDER names a built-in and model.openai_runtime is codex_app_server", """
        model: {provider: openrouter, default: gpt-5, openai_runtime: codex_app_server}
        """, CODEX, {"HERMES_TUI_PROVIDER": "openai"}),
    # -- unknown: the caller vetoes a may-be-plan chat -----------------------------------------------------------------
    row("fallback_providers is a string, not a list or mapping", """
        model: {provider: openrouter}
        fallback_providers: openrouter
        """, VETO),
    row("corrupt YAML", "model: [unclosed\n  x: : :\n", VETO_UNREADABLE),
    row("providers is a list", """
        model: {provider: myprov}
        providers: [a, b]
        """, VETO),
    row("custom_providers is a mapping, not a list", """
        model: {provider: myprov}
        custom_providers: {name: myprov, api_mode: codex_app_server}
        """, VETO),
    row("config top level is not a mapping", "- just\n- a list\n", VETO),
]


class FailedConfigRead(dict):
    """hermes_cli/config_read_errors.py:125: what stock serves when config.yaml exists but cannot be parsed."""

    def __init__(self, error):
        super().__init__()
        self.read_error = error


def stock_like_loader():
    """``load_config_readonly`` as far as plan mode depends on it: the user's YAML, or a FailedConfigRead when the file does not parse."""
    path = pathlib.Path(os.environ["HERMES_HOME"]) / "config.yaml"
    if not path.exists():
        return {}  # stock merges the user's (absent) file over DEFAULT_CONFIG, which names no provider entry
    try:
        loaded = _yaml_read.safe_load(path.read_text(encoding="utf-8"))
    except _yaml_read.YAMLError as exc:
        return FailedConfigRead(exc)
    return loaded if loaded is not None else {}


def with_stock_loader():
    module = types.ModuleType("hermes_cli.config")
    setattr(module, "load_config_readonly", stock_like_loader)
    return mock.patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"), "hermes_cli.config": module})


class RuntimeKeysTest(SafetyTest):
    """The real ``configured_runtime`` over real YAML. The 409 and the veto run on it too (no stub)."""

    def setUp(self):
        super().setUp()
        self.runtime.stop()  # the real configured_runtime, not the stub
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("HERMES_INFERENCE_PROVIDER", None)
        os.environ.pop("HERMES_TUI_PROVIDER", None)
        self.loader = with_stock_loader()
        self.loader.start()

    def tearDown(self):
        self.loader.stop()
        self.env.stop()
        self.runtime = mock.patch.object(self.plan, "configured_runtime", create=True, return_value="auto")
        self.runtime.start()  # TempHome.tearDown stops it
        super().tearDown()

    def write_config(self, text, env=None):
        (pathlib.Path(self.home) / "config.yaml").write_text(text, encoding="utf-8")
        for key, value in (env or {}).items():
            os.environ[key] = value

    def test_the_table_names_every_selector_and_a_negative_for_each(self):
        names = " | ".join(name for name, *_ in TABLE)
        for needed in ("model.openai_runtime", "model.api_mode", "providers.<p>.api_mode", "providers.<p>.transport", "custom_providers (legacy list) api_mode",
                       "NON-active provider says codex (providers)", "NON-active provider says codex (custom_providers)", "Q5a", "Q5b", "Q5c", "Q6",
                       "fallback_model", "fallback_providers is a string", "model.openai_runtime: auto", "corrupt YAML"):
            self.assertIn(needed, names)
        self.assertGreaterEqual(len(TABLE), 40)

    def test_configured_runtime_over_real_yaml(self):
        for name, text, expected, env in TABLE:
            with self.subTest(name):
                self.write_config(text, env)
                for key in ("HERMES_INFERENCE_PROVIDER", "HERMES_TUI_PROVIDER"):
                    if key not in env:
                        os.environ.pop(key, None)
                if expected == VETO_UNREADABLE:  # the veto must come through FailedConfigRead (read_error), not any other failure
                    with self.assertRaisesRegex(RuntimeError, "^config unreadable: "):
                        self.plan.configured_runtime()
                elif expected == VETO:
                    with self.assertRaises(Exception):
                        self.plan.configured_runtime()
                else:
                    self.assertEqual(self.plan.configured_runtime(), expected)

    def test_a_missing_config_file_is_the_default_config_and_auto(self):
        self.assertFalse((pathlib.Path(self.home) / "config.yaml").exists())
        self.assertEqual(self.plan.configured_runtime(), AUTO)

    # -- QA's probe config: the acceptance test ------------------------------------------------------------------------
    PROBE = ("model:\n  provider: myprov\n  default: gpt-5\nproviders:\n  myprov:\n    name: myprov\n    base_url: https://api.openai.com/v1\n"
             "    api_key: sk-not-real\n    api_mode: codex_app_server\n")

    def test_put_on_is_409_for_qas_probe_config_and_writes_nothing(self):
        self.write_config(self.PROBE)
        self.set_stored("auto")  # a fresh chat: no stored route yet
        response = self.http.put(f"{self.base}/fresh", json={"on": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "plan_mode_unsupported_runtime")
        self.assertIn("codex_app_server", response.json()["detail"])
        self.assertEqual(self.http.get(f"{self.base}/fresh").json(), {"on": False, "since": None})
        self.assertEqual(self.marker_files(), [])

    def test_a_plan_chat_on_qas_probe_config_gets_a_veto_and_never_the_planning_line(self):
        self.plan.set_mode("fresh", True)  # switched on while the config still said auto
        self.set_stored("auto")
        self.write_config(self.PROBE)
        answer = self.llm(session_id="fresh")
        self.assertEqual(answer["action"], "block")
        self.assertIn("Codex", answer["message"])
        self.assertNotIn("PLAN MODE is on", str(answer))
        self.assertNotIn("context", answer)

    def test_the_409_text_is_the_rulings_sentence(self):
        self.write_config(self.PROBE)
        self.set_stored("auto")
        detail = self.http.put(f"{self.base}/fresh", json={"on": True}).json()["detail"]
        self.assertIn("Plan mode is off on this Hermes while any provider or fallback in its config uses the Codex runtime (`codex_app_server`): "
                      "Codex's own tools can't be blocked.", detail)

    # -- QA's rows Q5a, Q5b, Q5c, Q6 (t_63a8e7e7 on 64b70df) end to end: a refusal and a veto, never "PLAN MODE is on" ------------------------------
    def assert_refused_and_vetoed(self, text, env=None):
        self.write_config(text, env)
        self.set_stored("auto")
        response = self.http.put(f"{self.base}/fresh", json={"on": True})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.http.get(f"{self.base}/fresh").json(), {"on": False, "since": None})
        self.plan.set_mode("fresh", True)  # switched on before the config changed, or by another profile
        answer = self.llm(session_id="fresh")
        self.assertEqual(answer["action"], "block")
        self.assertNotIn("PLAN MODE is on", str(answer))
        self.assertNotIn("context", answer)

    def test_q5a_a_fallback_that_names_a_codex_provider_refuses_and_vetoes(self):
        self.assert_refused_and_vetoed("model: {provider: anthropic, default: claude-x}\nfallback_providers:\n- {provider: myprov, model: gpt-5}\n"
                                       "providers:\n  myprov: {name: myprov, base_url: 'https://api.openai.com/v1', api_mode: codex_app_server}\n")

    def test_q5b_a_legacy_fallback_model_that_names_a_codex_entry_refuses_and_vetoes(self):
        self.assert_refused_and_vetoed("model: {provider: anthropic, default: claude-x}\nfallback_model: {provider: myprov, model: gpt-5}\n"
                                       "providers:\n  myprov: {api: 'https://x', api_mode: codex_app_server}\n")

    def test_q5c_a_fallback_entry_with_its_own_codex_api_mode_refuses_and_vetoes(self):
        self.assert_refused_and_vetoed("model: {provider: anthropic, default: claude-x}\nfallback_providers:\n"
                                       "- {provider: openrouter, model: gpt-5, api_mode: codex_app_server}\n")

    def test_q6_a_requested_provider_that_is_not_the_configured_one_refuses_and_vetoes(self):
        self.assert_refused_and_vetoed("model: {provider: openrouter, default: gpt-5}\nproviders:\n  myprov: {api: 'https://x', api_mode: codex_app_server}\n",
                                       {"HERMES_TUI_PROVIDER": "myprov", "HERMES_INFERENCE_PROVIDER": "myprov"})

    def test_a_config_with_no_codex_selector_anywhere_stays_200_with_the_planning_line(self):
        self.write_config("model: {provider: anthropic, default: claude-x}\nfallback_providers:\n- {provider: openrouter, model: gpt-5}\n"
                          "providers:\n  myprov: {api: 'https://x', api_mode: chat_completions}\n")
        self.set_stored("auto")
        self.assertEqual(self.http.put(f"{self.base}/fresh", json={"on": True}).status_code, 200)
        self.assertEqual(self.llm(session_id="fresh"), {"context": self.plan.PLAN_CONTEXT})

    def test_a_fallback_section_that_cannot_be_scanned_vetoes_a_plan_chat(self):
        self.plan.set_mode("fresh", True)
        self.set_stored("auto")
        self.write_config("model: {provider: myprov}\nfallback_providers: openrouter\n")
        answer = self.llm(session_id="fresh")
        self.assertEqual(answer["action"], "block")
        self.assertIn("could not be read", answer["message"])

    def test_put_on_is_200_for_the_same_provider_when_it_says_a_different_mode(self):
        self.write_config(self.PROBE.replace("codex_app_server", "chat_completions"))
        self.set_stored("auto")
        self.assertEqual(self.http.put(f"{self.base}/fresh", json={"on": True}).status_code, 200)
        self.assertEqual(self.llm(session_id="fresh"), {"context": self.plan.PLAN_CONTEXT})

    # -- fail closed, only where plan mode may be on --------------------------------------------------------------------
    def test_a_provider_section_that_cannot_be_scanned_vetoes_a_plan_chat(self):
        self.plan.set_mode("fresh", True)
        self.set_stored("auto")
        self.write_config("model: {provider: myprov}\nproviders: [a, b]\n")
        answer = self.llm(session_id="fresh")
        self.assertEqual(answer["action"], "block")
        self.assertIn("could not be read", answer["message"])

    def test_corrupt_yaml_vetoes_a_plan_chat(self):
        self.plan.set_mode("fresh", True)
        self.set_stored("auto")
        self.write_config("model: [unclosed\n  x: : :\n")
        with self.assertRaisesRegex(RuntimeError, "^config unreadable: "):  # the veto comes from the loader's FailedConfigRead
            self.plan.configured_runtime()
        self.assertEqual(self.llm(session_id="fresh")["action"], "block")

    def test_a_chat_that_is_not_in_plan_mode_never_reads_the_provider_entry(self):
        self.write_config(self.PROBE)
        with mock.patch.object(self.plan, "_any_entry_says_codex", create=True, side_effect=AssertionError("provider entry read")), \
                mock.patch.object(self.plan, "configured_runtime", side_effect=AssertionError("config read")):
            self.assertIsNone(self.llm(session_id="never-on"))
            self.assertIsNone(self.llm(session_id="never-on", conversation_id="x", parent_session_id="y"))

    def test_the_resolver_with_side_effects_is_never_called(self):
        """stock's resolve_runtime_provider can install a plugin and resolve credentials (runtime_provider.py:1131): plan mode only reads config."""
        module = types.ModuleType("hermes_cli.runtime_provider")
        resolver = mock.Mock(side_effect=AssertionError("resolver called"))
        setattr(module, "resolve_runtime_provider", resolver)
        self.write_config(self.PROBE)
        with mock.patch.dict(sys.modules, {"hermes_cli.runtime_provider": module}):
            self.assertEqual(self.plan.configured_runtime(), CODEX)
        resolver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
