"""The render-hint prompt section (id positronick-render, D-C2/D-C8): text only for a chat the Positronick app made, "" for every other.

An app chat is one whose ``info["client"]`` is ``positronick-app`` (attached gateway) or whose ``conversation_id`` / ``session_id`` the app marked
over REST (both gateway kinds). The ``info`` keys are the ones stock Hermes passes a section (agent/system_prompt.py:87-100).

Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_render_hint -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")  # register() must not patch the real Hermes of this process

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def info(**overrides):
    base = {"session_id": "sess-1", "model": "m", "provider": "p", "platform": "cli", "profile_name": "default",
            "cwd": "/tmp", "conversation_id": "conv-1", "client": "", "client_version": ""}
    base.update(overrides)
    return types.MappingProxyType(base)  # stock Hermes hands a section a read-only mapping


class FakeCtx:
    def __init__(self):
        self.sections = {}
        self.hooks = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        return None

    def register_system_prompt_section(self, id, content, **kwargs):
        self.sections[id] = {"content": content, **kwargs}

    def register_hook(self, name, callback, **kwargs):
        self.hooks.append((name, callback))

    def dispatch_tool(self, *args, **kwargs):
        return "{}"


class RenderHintTest(unittest.TestCase):
    def setUp(self):
        self._home = os.environ.get("HERMES_HOME")
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        self.plugin = load_module("positronick_plugin", ROOT / "__init__.py")
        self.chats = sys.modules["positronick_app_chats"]
        self.ctx = FakeCtx()
        self.plugin.register(self.ctx)
        self.section = self.ctx.sections["positronick-render"]

    def tearDown(self):
        if self._home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._home
        shutil.rmtree(self.home, ignore_errors=True)

    def render(self, **overrides):
        return self.section["content"](info(**overrides))

    def test_the_section_is_registered_with_the_agreed_id_and_cap(self):
        self.assertEqual(self.section["max_chars"], 2000)
        self.assertTrue(callable(self.section["content"]), "a callable, so each chat is decided on its own info")
        self.assertIn("positronick-ticket-meta", self.ctx.sections, "the existing section stays")

    def test_the_client_label_gets_the_hint(self):
        text = self.render(client="positronick-app")
        self.assertIn("::preview", text)
        self.assertIn("MEDIA:", text)
        self.assertIn("window.hermes.send", text)
        self.assertIn("data-hermes-send", text)
        self.assertIn("hidden turn", text, "a widget's message reaches the bot as a hidden turn (Nick's Q3 B)")
        self.assertIn("does not see it as a chat bubble", text)
        self.assertNotIn("as the person", text, "the widget does not send as the person")
        self.assertIn("propose_plan", text)
        self.assertIn("Markdown", text)
        self.assertLessEqual(len(text), 2000)

    def test_a_marked_session_id_gets_the_hint(self):
        self.chats.mark("sess-1")
        self.assertIn("::preview", self.render())

    def test_a_marked_conversation_id_gets_the_hint(self):
        self.chats.mark("conv-1")
        self.assertIn("::preview", self.render(session_id="other"))

    def test_an_unmarked_chat_without_the_label_gets_nothing(self):
        self.chats.mark("someone-else")
        self.assertEqual(self.render(), "")

    def test_another_client_label_gets_nothing(self):
        for label in ("", "hermes-desktop", "Positronick-App", "positronick-app ", "positronick"):
            self.assertEqual(self.render(client=label), "", repr(label))

    def test_a_chat_with_empty_ids_gets_nothing_even_when_something_is_marked(self):
        self.chats.mark("sess-1")
        self.assertEqual(self.render(session_id="", conversation_id=""), "")
        self.assertEqual(self.render(session_id=None, conversation_id=None), "")
        self.assertEqual(self.section["content"](types.MappingProxyType({})), "")

    def test_a_database_error_means_no_hint_and_no_raise(self):
        self.chats.mark("sess-1")
        with mock.patch.object(self.plugin.app_chats, "is_app_chat", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self.render(), "")
        # the label alone still works while the database is down: it needs no lookup
        with mock.patch.object(self.plugin.app_chats, "is_app_chat", side_effect=sqlite3.OperationalError("locked")):
            self.assertIn("::preview", self.render(client="positronick-app"))

    def test_a_malformed_info_means_no_hint_and_no_raise(self):
        self.assertEqual(self.section["content"](None), "")
        self.assertEqual(self.section["content"]("not a mapping"), "")

    def test_the_text_fits_the_cap_stock_hermes_enforces(self):
        # stock drops a section whose stripped text is over max_chars (hermes_cli/plugins_dispatch.py:698-722)
        text = self.render(client="positronick-app")
        self.assertEqual(text, text.strip())
        self.assertLessEqual(len(text), self.section["max_chars"])

    def test_the_hint_grants_nothing_it_names_no_tool_to_call_except_propose_plan(self):
        text = self.render(client="positronick-app")
        for word in ("terminal", "write_file", "approve"):
            self.assertNotIn(f"call {word}", text)

    def test_the_marker_for_a_compressed_chat_reaches_the_new_id_through_the_hook(self):
        self.chats.mark("sess-1")
        hooks = dict(self.ctx.hooks)
        hooks["post_compaction"](session_id="sess-2", old_session_id="sess-1", kind="summarize", reason="auto",
                                 before_tokens=9, after_tokens=3, messages_removed=2)
        self.assertIn("::preview", self.render(session_id="sess-2", conversation_id="conv-x"))


if __name__ == "__main__":
    unittest.main()
