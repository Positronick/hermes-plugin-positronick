"""Plan mode: WHICH config keys mean "this chat runs on the Codex runtime" (t_63a8e7e7, QA's finding on cec4d45).

The other plan-mode tests stub ``configured_runtime``, so nothing pinned the keys. These tests run the REAL ``configured_runtime`` over REAL
YAML written to the temp ``config.yaml``, read through a loader that behaves like stock's ``load_config_readonly`` (parse the file; a file that
does not parse is served as a ``FailedConfigRead``: a dict with ``read_error``, hermes_cli/config_read_errors.py:125). Stock itself is not
imported, so the suite stays hermetic; the dev probe (not in the suite) compares every row of the table with stock's real resolver.

Stock selects Codex from: ``model.openai_runtime`` (runtime_provider.py:357-361), ``model.api_mode`` (agent/agent_init.py:271-284), and the
``api_mode`` / ``transport`` of the provider entry the request names (``providers.<p>``: runtime_provider_custom.py:177; legacy
``custom_providers``: :197, folded by config_providers.py:243).

Everything runs against a TEMP HERMES_HOME.
Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_plan_mode_runtime_keys -v
"""
import os
import pathlib
import sys
import textwrap
import types
import unittest
from unittest import mock

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_plan_mode_safety import SafetyTest  # noqa: E402

CODEX = "codex_app_server"
AUTO = "auto"
VETO = "veto"  # configured_runtime raises: unknown is unknown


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
    row("provider named only by HERMES_INFERENCE_PROVIDER (no model.provider)", """
        model: {default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, CODEX, {"HERMES_INFERENCE_PROVIDER": "myprov"}),
    # -- not Codex ----------------------------------------------------------------------------------------------------
    row("a NON-active provider says codex (providers)", """
        model: {provider: myprov, default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: chat_completions}
          other: {api: "https://y", api_mode: codex_app_server}
        """, AUTO),
    row("a NON-active provider says codex (custom_providers)", """
        model: {provider: myprov}
        providers:
          myprov: {api: "https://x"}
        custom_providers:
          - {name: other, base_url: "https://y", api_mode: codex_app_server}
        """, AUTO),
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
    row("provider auto never names an entry", """
        model: {provider: auto}
        providers:
          auto: {api: "https://x", api_mode: codex_app_server}
        """, AUTO),
    row("no provider named anywhere: no entry is the active one", """
        model: {default: gpt-5}
        providers:
          myprov: {api: "https://x", api_mode: codex_app_server}
        """, AUTO),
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
    # -- unknown: the caller vetoes a may-be-plan chat -----------------------------------------------------------------
    row("corrupt YAML", "model: [unclosed\n  x: : :\n", VETO),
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
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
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
                       "NON-active provider", "model.openai_runtime: auto", "corrupt YAML"):
            self.assertIn(needed, names)
        self.assertGreaterEqual(len(TABLE), 25)

    def test_configured_runtime_over_real_yaml(self):
        for name, text, expected, env in TABLE:
            with self.subTest(name):
                self.write_config(text, env)
                for key in ("HERMES_INFERENCE_PROVIDER",):
                    if key not in env:
                        os.environ.pop(key, None)
                if expected == VETO:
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
        self.assertEqual(self.llm(session_id="fresh")["action"], "block")

    def test_a_chat_that_is_not_in_plan_mode_never_reads_the_provider_entry(self):
        self.write_config(self.PROBE)
        with mock.patch.object(self.plan, "_active_provider_entry_says_codex", create=True, side_effect=AssertionError("provider entry read")), \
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
