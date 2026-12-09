"""Conduit CD0: ``step_settings.run_kind()`` (D4) and ``profile_name()`` (D5).

``run_kind`` answers "chat" only when four signals are all clear; anything else, and any signal that cannot be read, is "worker".
These tests use stock Hermes's real ``gateway.session_context`` and ``agent.delegation_context`` (the stock checkout must be on
PYTHONPATH, as ``scripts/run_shuffled.sh`` does), not stubs of them.

Run: HERMES_HOME=<temp> PYTHONPATH=<hermes checkout> <hermes python> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import contextvars
import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_TASK", "HERMES_SESSION_SOURCE", "HERMES_CRON_SESSION",
            "HERMES_PROFILE_NAME", "HERMES_PROFILE")


def fresh(func, *args):
    """Run *func* in an empty ``contextvars.Context``: stock's session vars read as never bound, so the process env decides, whatever an
    earlier test in this process bound or cleared (``clear_session_vars`` leaves ``""`` behind, and ``""`` masks the env)."""
    return contextvars.Context().run(func, *args)


class RunKindTest(unittest.TestCase):
    def run_kind(self):
        return fresh(self.steps.run_kind)

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in ENV_KEYS[1:]:
            os.environ.pop(key, None)
        load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.steps = load_module("positronick_step_settings", ROOT / "step_settings.py")

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)

    def test_a_plain_interactive_run_is_a_chat(self):
        self.assertEqual(self.run_kind(), "chat")

    def test_kanban_task_env_is_worker(self):
        os.environ["HERMES_KANBAN_TASK"] = "t_abc123"
        self.assertEqual(self.run_kind(), "worker")

    def test_a_blank_kanban_task_env_is_not_a_worker(self):
        for blank in ("", "   "):
            os.environ["HERMES_KANBAN_TASK"] = blank
            self.assertEqual(self.run_kind(), "chat", repr(blank))

    def test_session_source_kanban_is_worker(self):
        os.environ["HERMES_SESSION_SOURCE"] = "kanban"
        self.assertEqual(self.run_kind(), "worker")
        os.environ["HERMES_SESSION_SOURCE"] = " Kanban "
        self.assertEqual(self.run_kind(), "worker")

    def test_other_session_sources_are_chats(self):
        for source in ("desktop", "cli", "api_server", "telegram", ""):
            os.environ["HERMES_SESSION_SOURCE"] = source
            self.assertEqual(self.run_kind(), "chat", source)

    def test_a_bound_session_var_wins_over_the_process_env(self):
        """Stock's get_session_env reads the ContextVar first: a worker turn bound in this context is a worker even with a clean env."""
        from gateway import session_context

        def bound():
            tokens = session_context.set_session_vars(source="kanban")
            try:
                return self.steps.run_kind()
            finally:
                session_context.clear_session_vars(tokens)

        self.assertEqual(fresh(bound), "worker")
        self.assertEqual(self.run_kind(), "chat", "the binding did not leak out of its context")

    def test_cron_and_delegated_child_are_workers(self):
        for truthy in ("1", "true", "TRUE", "yes", "on"):
            os.environ["HERMES_CRON_SESSION"] = truthy
            self.assertEqual(self.run_kind(), "worker", truthy)
        for falsy in ("", "0", "false", "no", "off"):
            os.environ["HERMES_CRON_SESSION"] = falsy
            self.assertEqual(self.run_kind(), "chat", falsy)
        os.environ.pop("HERMES_CRON_SESSION")
        from agent.delegation_context import delegated_child_context

        self.assertEqual(self.run_kind(), "chat")
        def inside_child():
            with delegated_child_context("child-session"):
                inner = self.steps.run_kind()
            return inner, self.steps.run_kind()

        self.assertEqual(fresh(inside_child), ("worker", "chat"), "the flag is restored after the child")

    def test_import_error_reads_as_worker(self):
        for module_name in ("gateway.session_context", "agent.delegation_context"):
            saved = sys.modules.get(module_name, "absent")
            sys.modules[module_name] = None  # an import of this name now raises ImportError
            try:
                self.assertEqual(self.run_kind(), "worker", module_name)
            finally:
                if saved == "absent":
                    sys.modules.pop(module_name, None)
                else:
                    sys.modules[module_name] = saved
        self.assertEqual(self.run_kind(), "chat")

    def test_any_read_that_raises_reads_as_worker(self):
        from gateway import session_context
        from agent import delegation_context

        def boom(*_args, **_kwargs):
            raise RuntimeError("cannot read")

        for owner, attr in ((session_context, "get_session_env"), (delegation_context, "is_delegated_child_context")):
            original = getattr(owner, attr)
            setattr(owner, attr, boom)
            try:
                self.assertEqual(self.run_kind(), "worker", attr)
            finally:
                setattr(owner, attr, original)
        self.assertEqual(self.run_kind(), "chat")

    def test_a_value_that_is_not_text_reads_as_worker_or_chat_but_never_raises(self):
        from gateway import session_context

        original = session_context.get_session_env
        session_context.get_session_env = lambda name, default="": None
        try:
            self.assertEqual(self.run_kind(), "chat", "None is treated as unset")
        finally:
            session_context.get_session_env = original


class ProfileNameTest(unittest.TestCase):
    """D5: the same answer ``_updated_by`` always gave, now in ``step_settings.profile_name``."""

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in ENV_KEYS[1:]:
            os.environ.pop(key, None)
        load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.steps = load_module("positronick_step_settings", ROOT / "step_settings.py")

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.home, ignore_errors=True)

    def test_the_dispatcher_env_wins(self):
        os.environ["HERMES_PROFILE"] = "other"
        self.assertEqual(self.steps.profile_name(), "other")
        os.environ["HERMES_PROFILE_NAME"] = "named"
        self.assertEqual(self.steps.profile_name(), "named")

    def test_a_blank_env_falls_through_to_the_home(self):
        os.environ["HERMES_PROFILE_NAME"] = "  "
        self.assertEqual(self.steps.profile_name(), "default")

    def test_the_root_home_is_default_and_a_profile_home_names_the_bot(self):
        self.assertEqual(self.steps.profile_name(), "default")
        profile_home = pathlib.Path(self.home) / "profiles" / "scout"
        profile_home.mkdir(parents=True)
        os.environ["HERMES_HOME"] = str(profile_home)
        self.assertEqual(self.steps.profile_name(), "scout")

    def _unreadable_home(self):
        """Context: ``get_hermes_home()`` raises (D5: no name can be read) while ``get_default_hermes_root`` (the DB path) still works."""
        import contextlib
        import hermes_constants

        @contextlib.contextmanager
        def broken():
            original = hermes_constants.get_hermes_home

            def boom():
                raise RuntimeError("home unreadable")

            hermes_constants.get_hermes_home = boom
            try:
                yield
            finally:
                hermes_constants.get_hermes_home = original

        return broken()

    def test_an_unreadable_home_is_an_empty_name(self):
        with self._unreadable_home():
            self.assertEqual(self.steps.profile_name(), "")

    def test_an_unreadable_name_does_not_pick_up_a_bot_named_bot(self):
        """D5: no name -> no bot row -> the global settings apply. ``"bot"`` is a valid profile id, so it must not be the fallback."""
        self.steps.put_settings("bot:bot", {"cap": True, "journal": True})
        self.steps.reset_cache()
        with self._unreadable_home():
            result = self.steps.effective(self.steps.profile_name())
        self.assertIs(result["cap"], False)
        self.assertIs(result["journal"], False)
        self.assertNotEqual(result["source"]["cap"], "bot")
        self.assertNotEqual(result["source"]["journal"], "bot")
        self.assertIn(result["source"]["cap"], ("default", "global"))

    def test_updated_by_still_labels_an_unreadable_name_bot(self):
        spec = importlib.util.spec_from_file_location("positronick_plugin_under_test_unreadable", ROOT / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        with self._unreadable_home():
            self.assertEqual(module._updated_by(), "bot")

    def test_init_updated_by_is_the_same_function(self):
        spec = importlib.util.spec_from_file_location("positronick_plugin_under_test_run_kind", ROOT / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        os.environ["HERMES_PROFILE_NAME"] = "named"
        self.assertEqual(module._updated_by(), "named")
        self.assertIs(module.step_settings, sys.modules["positronick_step_settings"])
        self.assertIn(("positronick_step_settings", "step_settings.py"), module.HELPER_MODULES)


if __name__ == "__main__":
    unittest.main()
