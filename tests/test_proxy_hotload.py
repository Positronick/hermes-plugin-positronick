"""F3: `hermes plugins install/enable/update` makes the RUNNING gateway re-discover plugins, so a new version's ``register()`` runs in a
process that still holds the previous version's helper modules (they live under their own ``sys.modules`` names, which Hermes's unload does
not purge) and may still hold its wrappers. These tests build that situation and check the new version cleans up after the old one.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
from _isolation import prime_helpers, snapshot_runtime  # noqa: E402
import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile
import types
import unittest

os.environ.setdefault("POSITRONICK_PROXY", "off")  # nothing here may patch the real Hermes

ROOT = pathlib.Path(__file__).resolve().parent.parent
HELPERS = ("positronick_ticket_meta", "positronick_pins", "positronick_proxy_settings", "positronick_proxy_runtime",
           "positronick_memory_review", "positronick_delivery_watch", "positronick_app_chats", "positronick_plan_mode",
           "positronick_cards", "positronick_account_rules", "positronick_account_switch")  # = HELPER_MODULES of __init__.py
_counter = [0]


def import_plugin_init():
    """Execute __init__.py the way Hermes does for a (re)load: a fresh module object, no package."""
    _counter[0] += 1
    name = f"positronick_plugin_under_test_{_counter[0]}"
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Handle:
    def __init__(self):
        self.active = True


class FakeCtx:
    def __init__(self, with_on_unload=True, tool_handle=True):
        self.order = []
        self.unload_callbacks = []
        self.handle = Handle() if tool_handle else None
        if with_on_unload:
            self.on_unload = lambda callback: self.unload_callbacks.append(callback)

    def register_tool(self, **kwargs):
        self.order.append(("tool", kwargs["name"]))
        return self.handle

    def register_system_prompt_section(self, **kwargs):
        self.order.append(("section", kwargs["id"]))

    def dispatch_tool(self, *args, **kwargs):
        return "{}"


class HotLoadTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        self._env = {k: os.environ.get(k) for k in ("HERMES_HOME", "POSITRONICK_PROXY")}
        os.environ["HERMES_HOME"] = self.home
        os.environ["POSITRONICK_PROXY"] = "off"
        prime_helpers(import_plugin_init())  # all of them present first: tearDown puts back the very objects the other files hold
        self._saved = {name: sys.modules.get(name) for name in HELPERS}
        self._restore_runtime = snapshot_runtime(sys.modules["positronick_proxy_runtime"])  # tests below replace its functions and add probes

    def tearDown(self):
        self._restore_runtime()
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)

    def stale_v03_modules(self):
        """What a gateway that loaded v0.3 still holds: helper modules without a fingerprint, schema 2, no proxy code."""
        reverted = []
        stale = {}
        for name in HELPERS:
            module = types.ModuleType(name)
            module.SCHEMA_VERSION = 2
            stale[name] = module
            sys.modules[name] = module
        stale["positronick_proxy_runtime"].revert = lambda: reverted.append("old runtime")
        return stale, reverted

    def test_stale_helper_modules_from_the_previous_version_are_replaced(self):
        stale, _ = self.stale_v03_modules()
        import_plugin_init()
        for name in HELPERS[:3]:
            self.assertIsNot(sys.modules[name], stale[name], f"{name} still the v0.3 module")
        self.assertEqual(sys.modules["positronick_ticket_meta"].SCHEMA_VERSION, 7, "the fresh ticket_meta knows the proxy and memory-review tables")
        self.assertTrue(hasattr(sys.modules["positronick_proxy_settings"], "effective"))

    def test_the_previous_versions_wrappers_are_reverted_before_the_new_modules_load(self):
        _, reverted = self.stale_v03_modules()
        import_plugin_init()
        self.assertEqual(reverted, ["old runtime"])

    def test_a_reload_of_the_same_unchanged_code_reuses_the_modules(self):
        import_plugin_init()
        before = {name: sys.modules[name] for name in HELPERS}
        import_plugin_init()
        for name in HELPERS:
            self.assertIs(sys.modules[name], before[name], name)

    def test_a_changed_helper_file_is_reloaded(self):
        import_plugin_init()
        module = sys.modules["positronick_proxy_settings"]
        real = module._positronick_fingerprint
        # The module is the one the other files (and plugin_api) hold: put the real fingerprint back, or the next setUp sees it as stale and replaces it.
        self.addCleanup(setattr, module, "_positronick_fingerprint", real)
        module._positronick_fingerprint = ("something else", 0)  # as if the file on disk had been replaced
        import_plugin_init()
        self.assertIsNot(sys.modules["positronick_proxy_settings"], module)

    def test_register_applies_the_runtime_after_the_tools_with_a_liveness_probe_tied_to_the_tool_handle(self):
        plugin = import_plugin_init()
        runtime = sys.modules["positronick_proxy_runtime"]
        calls = []
        runtime.apply_and_record = lambda **kwargs: calls.append(kwargs)
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual(len(calls), 1)
        self.assertEqual([kind for kind, _ in ctx.order][:3], ["tool", "tool", "tool"])
        alive = calls[0]["alive"]
        self.assertTrue(alive())
        ctx.handle.active = False  # Hermes disposed the plugin's registrations: `plugins remove` / `disable`
        self.assertFalse(alive())

    def test_register_hooks_revert_into_on_unload_when_hermes_has_it(self):
        plugin = import_plugin_init()
        runtime = sys.modules["positronick_proxy_runtime"]
        runtime.apply_and_record = lambda **kwargs: runtime.set_alive(kwargs["alive"])  # what the real one does first
        reverted = []
        runtime.revert = lambda: reverted.append(True)
        ctx = FakeCtx(with_on_unload=True)
        plugin.register(ctx)
        self.assertEqual(len(ctx.unload_callbacks), 1, "one unload callback releases both the proxy and the delivery watcher")
        ctx.unload_callbacks[0]()
        self.assertEqual(reverted, [True])

    def test_one_of_two_registrations_unloading_keeps_the_wrappers(self):
        plugin = import_plugin_init()
        runtime = sys.modules["positronick_proxy_runtime"]
        runtime.apply_and_record = lambda **kwargs: runtime.set_alive(kwargs["alive"])
        reverted = []
        runtime.revert = lambda: reverted.append(True)
        first, second = FakeCtx(), FakeCtx()
        plugin.register(first)
        plugin.register(second)
        first.handle.active = False
        first.unload_callbacks[0]()
        self.assertEqual(reverted, [], "the second scope's registration is still alive")
        second.handle.active = False
        second.unload_callbacks[0]()
        self.assertEqual(reverted, [True])

    def test_register_works_on_a_hermes_without_on_unload_or_tool_handles(self):
        plugin = import_plugin_init()
        runtime = sys.modules["positronick_proxy_runtime"]
        calls = []
        runtime.apply_and_record = lambda **kwargs: calls.append(kwargs)
        plugin.register(FakeCtx(with_on_unload=False, tool_handle=False))
        self.assertTrue(calls[0]["alive"](), "no handle to watch: counts as alive")

    def test_a_failure_in_the_runtime_never_stops_the_tools_from_registering(self):
        plugin = import_plugin_init()
        runtime = sys.modules["positronick_proxy_runtime"]

        def broken(**kwargs):
            raise RuntimeError("boom")

        runtime.apply_and_record = broken
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual([name for kind, name in ctx.order if kind == "tool"], ["ticket_meta_get", "ticket_meta_set", "pins_list", "propose_plan",
                                                                              "positronick_card", "positronick_card_close", "positronick_cards"])


if __name__ == "__main__":
    unittest.main()
