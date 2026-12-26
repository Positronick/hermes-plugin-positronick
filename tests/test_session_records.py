"""How the plugin reads a chat's session record: ``plan_mode.session_records``, by stock's public read-only store interface and nothing else.

Stock removes ``hermes_state.SessionDB`` in v0.27.0. A record that can't be read means "unknown", and plan mode refuses the turn then, so a reader that
needed the old class would stop every chat in plan mode there.

Everything runs against a TEMP HERMES_HOME. Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_session_records.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import contextlib
import os
import pathlib
import sqlite3
import sys
import unittest
from contextlib import closing
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")

from test_plan_mode_safety import SafetyTest  # noqa: E402  (the shared fixture: temp home, route, hooks)

CODEX = "codex_app_server"
CHATS = {  # what Hermes stored for the chat, and the runtime that means
    "top": ({"provider": "openai", "api_mode": CODEX}, CODEX),
    "nested": ({"gateway_runtime": {"provider": "openai", "api_mode": CODEX}}, CODEX),
    "nested-wins": ({"api_mode": CODEX, "gateway_runtime": {"provider": "openai", "api_mode": "chat_completions"}}, "auto"),
    "plain": ({"provider": "openai", "api_mode": "chat_completions"}, "auto"),
    "bare": (None, "auto"),
}
GONE = {"hermes_state": None}  # ``import hermes_state`` raises ModuleNotFoundError


class RowsCase(SafetyTest):
    def setUp(self):
        super().setUp()
        self.stored.stop()  # the real reader
        self.stored = mock.patch.object(self.plan, "stored_runtime", self.plan.stored_runtime)
        self.stored.start()
        from hermes_state import SessionDB  # stock's own writer, for the fixture in the temp home
        self.store = pathlib.Path(self.home) / "state.db"
        with closing(SessionDB(db_path=self.store)) as db:
            for chat, (config, _) in CHATS.items():
                db.create_session(chat, "cli", model="m", **({"model_config": config} if config else {}))

    @contextlib.contextmanager
    def locked(self):
        """Another process holds the store. Stock's own wait (5 s, more than once per read) is cut short."""
        with mock.patch("persistence.sqlite._holder._READ_BUSY_TIMEOUT_S", 0.05), closing(sqlite3.connect(self.store, isolation_level=None)) as other:
            other.execute("PRAGMA locking_mode = EXCLUSIVE")
            other.execute("BEGIN EXCLUSIVE")
            yield

    @contextlib.contextmanager
    def no_permission(self):
        self.store.chmod(0o000)
        try:
            yield
        finally:
            self.store.chmod(0o600)

    @contextlib.contextmanager
    def replaced(self, content):
        whole = self.store.read_bytes()
        self.store.unlink()
        if content is not None:
            self.store.write_bytes(content)
        try:
            yield
        finally:
            self.store.write_bytes(whole)

    def unreadable(self):
        return {"locked": self.locked(), "no permission": self.no_permission(), "not a database": self.replaced(b"not a database" * 100),
                "missing": self.replaced(None)}


class WithoutTheOldInterfaceTest(RowsCase):
    """A turn, and the switch, on a Hermes where ``hermes_state`` is gone."""

    def setUp(self):
        super().setUp()
        gone = mock.patch.dict(sys.modules, GONE)
        gone.start()
        self.addCleanup(gone.stop)

    def test_a_chat_in_plan_mode_with_a_readable_row_runs(self):
        for chat in ("plain", "bare", "nested-wins", "no-such-row"):
            with self.subTest(chat):
                self.plan.set_mode(chat, True)
                self.assertEqual(self.llm(session_id=chat), {"context": self.plan.PLAN_CONTEXT})

    def test_a_chat_in_plan_mode_stored_on_codex_is_refused_for_that_reason(self):
        for chat in ("top", "nested"):
            with self.subTest(chat):
                self.plan.set_mode(chat, True)
                answer = self.llm(session_id=chat)
                self.assertEqual(answer["action"], "block")
                self.assertIn("stored route is codex_app_server", answer["message"])

    def test_a_chat_that_is_not_in_plan_mode_runs(self):
        self.assertIsNone(self.llm(session_id="top"), "no chat is in plan mode")
        self.plan.set_mode("plain", True)
        self.assertIsNone(self.llm(session_id="top"), "another chat is")

    def test_a_row_that_cannot_be_read_is_still_unknown_and_the_turn_is_refused(self):
        self.plan.set_mode("plain", True)
        for label, broken in self.unreadable().items():
            with self.subTest(label), broken:
                answer = self.llm(session_id="plain")
                self.assertEqual(answer["action"], "block")
                self.assertIn("the runtime could not be read", answer["message"])
        self.assertEqual(self.llm(session_id="plain"), {"context": self.plan.PLAN_CONTEXT}, "readable again")

    def test_plan_mode_cannot_be_switched_on_for_a_chat_stored_on_codex(self):
        self.assertEqual(self.http.put(f"{self.base}/nested", json={"on": True}).status_code, 409)
        self.assertEqual(self.http.put(f"{self.base}/plain", json={"on": True}).status_code, 200)


class ReaderTest(RowsCase):
    """``session_records`` and the runtime it gives, on a Hermes with ``hermes_state`` and on one without."""

    def answers(self):
        found = {}
        for chat in (*CHATS, "no-such-row"):
            try:
                found[chat] = [record.source for record in self.plan.session_records(chat)], self.plan.stored_runtime(chat)
            except Exception:  # noqa: BLE001 - what the callers take as unknown
                found[chat] = "unknown"
        return found

    def test_a_readable_store(self):
        expected = {**{chat: (["cli"], runtime) for chat, (_, runtime) in CHATS.items()}, "no-such-row": ([], "auto")}
        self.assertEqual(self.answers(), expected)
        with mock.patch.dict(sys.modules, GONE):
            self.assertEqual(self.answers(), expected)

    def test_a_store_that_cannot_be_read(self):
        for label, broken in self.unreadable().items():
            with self.subTest(label), broken:
                self.assertEqual(set(self.answers().values()), {"unknown"})
                self.assertEqual(self.store.exists(), label != "missing", "a missing one is not made")

    def test_several_chats_and_ids_that_are_none(self):
        self.assertEqual([str(record.session_id) for record in self.plan.session_records("plain", "", None, 7, "no-such-row", "top")], ["plain", "top"])
        self.assertEqual(self.plan.stored_runtime("plain", "top"), CODEX)
        with self.replaced(None):
            self.assertEqual(self.plan.session_records("", None), [], "nothing to read, so nothing is opened")

    def test_the_wait_for_a_locked_store_is_the_callers(self):
        import persistence_assembly
        with mock.patch.object(persistence_assembly, "open_persistence_reader", wraps=persistence_assembly.open_persistence_reader) as reader:
            self.plan.session_records("plain", patience_s=0.05)
            self.plan.stored_runtime("plain")
            cards = sys.modules["positronick_cards"]
            self.assertEqual(cards._stored_as("plain", "no-such-row"), {"cli"})
        self.assertEqual([call.kwargs["patience_s"] for call in reader.call_args_list], [0.05, None, cards.HOOK_WAIT_SECONDS])

    def test_a_hermes_without_the_public_reader_is_unknown(self):
        for missing in ("persistence_assembly", "persistence.gateway.routing"):
            with self.subTest(missing), mock.patch.dict(sys.modules, {missing: None}):
                self.assertRaises(ImportError, self.plan.stored_runtime, "plain")


if __name__ == "__main__":
    unittest.main()
