"""Plan mode, the independent safety review's fixes (t_f053e3fd, card t_9e531d07): the review's probes P1, P2 and P6 as tests.

- P1 / 🟡1: on the Codex runtime plan mode cannot be enforced (Codex's own shell and apply_patch skip pre_tool_call, and its MCP-bridged Hermes
  tools arrive with no ids), so ``on`` is refused there (409) and a turn of a chat in plan mode is vetoed in pre_llm_call.
- P6 / 🟡2: a broken plugin database must not stop every bot: a database error blocks only a chat that has a plan-mode marker (one file per
  stored id, written with every ``on``, removed with every ``off`` of the lineage). Both reads failing blocks.
- P2 / 🔵4: ``off`` for an id with nothing on in its lineage is 404 ``not_in_plan_mode``, not a silent 200.

Everything runs against a TEMP HERMES_HOME.
Run: HERMES_HOME=$(mktemp -d) <hermes python> -m unittest tests.test_plan_mode_safety -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import os
import pathlib
import shutil
import sqlite3
import sys
import unittest
from contextlib import closing
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_plan_mode import ROOT, TempHome, load_module  # noqa: E402  (the shared temp-home fixture)

TOOLS_WITH_EFFECTS = ("terminal", "send_message", "cronjob_manage", "write_file", "kanban_create")


class SafetyTest(TempHome):
    def setUp(self):
        super().setUp()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick/plan-mode"

    def set_runtime(self, value=None, error=None):
        """What ``configured_runtime`` answers in the process that runs the hook or the route."""
        self.runtime.stop()
        self.runtime = mock.patch.object(self.plan, "configured_runtime", create=True, return_value=value, side_effect=error)
        self.runtime.start()

    def corrupt_database(self):
        self.meta.db_path().parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(self.meta.db_path()).write_bytes(b"this is not a sqlite file" * 100)
        for sidecar in ("-wal", "-shm"):
            pathlib.Path(str(self.meta.db_path()) + sidecar).unlink(missing_ok=True)

    def restore_mode(self, directory):
        """Cleanups run after tearDown has removed the home: a missing directory is fine."""
        try:
            directory.chmod(0o700)
        except FileNotFoundError:
            pass
        shutil.rmtree(self.home, ignore_errors=True)  # tearDown could not remove a directory made unreadable

    def marker_files(self):
        directory = pathlib.Path(self.plan.marker_dir())
        return sorted(p.name for p in directory.glob("*.on")) if directory.exists() else []

    def llm(self, session_id="sess-1", **extra):
        return self.hook("pre_llm_call")(session_id=session_id, task_id="t", turn_id="u", user_message="hi", conversation_history=[],
                                         is_first_turn=True, model="m", platform="tui", **extra)

    def set_stored(self, value=None, error=None):
        """What ``stored_runtime`` answers: the runtime route stored on the chat's session row."""
        self.stored.stop()
        self.stored = mock.patch.object(self.plan, "stored_runtime", create=True, return_value=value, side_effect=error)
        self.stored.start()


class CodexRuntimeTest(SafetyTest):
    """🟡1 / P1. Option (a): the plugin can tell the runtime from the process's Hermes config, so ``on`` is refused and the turn is vetoed."""

    def test_on_is_refused_with_409_on_the_codex_runtime_and_nothing_is_written(self):
        self.set_runtime("codex_app_server")
        response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "plan_mode_unsupported_runtime")
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"on": False, "since": None})
        self.assertEqual(self.marker_files(), [])

    def test_on_still_works_on_the_default_runtime(self):
        self.set_runtime("auto")
        self.assertEqual(self.http.put(f"{self.base}/sess-1", json={"on": True}).status_code, 200)

    def test_off_is_never_refused_on_the_codex_runtime(self):
        self.set_runtime("auto")
        self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.set_runtime("codex_app_server")
        self.assertEqual(self.http.put(f"{self.base}/sess-1", json={"on": False}).status_code, 200)

    def test_a_chat_in_plan_mode_on_the_codex_runtime_gets_its_turn_vetoed(self):
        self.plan.set_mode("sess-1", True)  # switched on while the runtime was auto, then the config moved to Codex (or another bot's profile)
        self.set_runtime("codex_app_server")
        answer = self.llm()
        self.assertEqual(answer["action"], "block")
        self.assertIn("Codex", answer["message"])
        self.assertIn("plan mode", answer["message"].lower())
        self.assertNotIn("context", answer, "never tell the model 'PLAN MODE is on' when nothing blocks")

    def test_the_veto_is_a_directive_stock_hermes_collects(self):
        """agent/turn_context.py:931-936: a dict with action=block and a non-blank string message."""
        self.plan.set_mode("sess-1", True)
        self.set_runtime("codex_app_server")
        answer = self.llm()
        self.assertEqual(set(answer), {"action", "message"})
        self.assertTrue(answer["message"].strip())

    def test_an_unreadable_config_vetoes_a_chat_in_plan_mode(self):
        self.plan.set_mode("sess-1", True)
        self.set_runtime(error=RuntimeError("config unreadable"))
        answer = self.llm()
        self.assertEqual(answer["action"], "block", "cannot tell the runtime: not provably enforced")

    def test_a_chat_that_is_not_in_plan_mode_is_never_vetoed_and_never_reads_the_config(self):
        self.set_runtime("codex_app_server")
        self.assertIsNone(self.llm())
        self.assertIsNone(self.llm(session_id=""))
        self.runtime.stop()
        self.runtime = mock.patch.object(self.plan, "configured_runtime", create=True, side_effect=AssertionError("config read"))
        self.runtime.start()
        self.assertIsNone(self.llm(session_id="never-on"))

    def test_the_default_runtime_keeps_the_planning_line_and_no_veto(self):
        self.plan.set_mode("sess-1", True)
        self.set_runtime("auto")
        self.assertEqual(self.llm(), {"context": self.plan.PLAN_CONTEXT})

    def test_a_broken_database_with_a_marker_and_codex_still_vetoes(self):
        self.plan.set_mode("sess-1", True)
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm()["action"], "block")

    def test_a_broken_database_without_a_marker_never_vetoes(self):
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        self.assertIsNone(self.llm(session_id="never-on"))

    def test_configured_runtime_reads_both_keys_stock_honours_and_fails_on_a_fallback(self):
        import types

        self.runtime.stop()
        self.runtime = mock.patch.object(self.plan, "configured_runtime", self.plan.configured_runtime)  # the real one
        self.runtime.start()

        def fake_config(cfg):
            module = types.ModuleType("hermes_cli.config")
            module.load_config_readonly = lambda: cfg
            return mock.patch.dict(sys.modules, {"hermes_cli": types.ModuleType("hermes_cli"), "hermes_cli.config": module})

        for cfg, expected in (({"model": {"openai_runtime": "codex_app_server"}}, "codex_app_server"),
                              ({"model": {"openai_runtime": " Codex_App_Server "}}, "codex_app_server"),
                              ({"model": {"api_mode": "codex_app_server"}}, "codex_app_server"),
                              ({"model": {"openai_runtime": "auto"}}, "auto"), ({"model": {}}, "auto"), ({}, "auto"),
                              ({"model": "gpt-5"}, "auto"), ({"model": {"openai_runtime": None}}, "auto")):
            with fake_config(cfg):
                self.assertEqual(self.plan.configured_runtime(), expected, cfg)

        class Failed(dict):
            read_error = OSError("EIO")

        with fake_config(Failed()):
            with self.assertRaises(RuntimeError):
                self.plan.configured_runtime()


class StoredRouteTest(SafetyTest):
    """🟡1 of round 2 (QA on e2d345a). A chat that ran on Codex keeps ``api_mode=codex_app_server`` on its session row; after ``/codex-runtime auto``
    the live config says auto, but a resumed chat applies the stored route (tui_gateway/agent_factory.py:146,181,603; a gateway /model override is
    written to the same row, gateway/slash_commands_model.py:229-233). The stored route counts as well as the config. 🟢2: the turn veto asks the
    conversation id (and the parent session id, the lineage id stock's pre_llm_call carries) like the tool hook."""

    def codex_row(self):
        self.set_runtime("auto")
        self.set_stored("codex_app_server")

    def test_on_is_refused_with_409_when_the_stored_route_is_codex_and_the_config_is_auto(self):
        self.codex_row()
        response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "plan_mode_unsupported_runtime")
        self.assertIn("stored route", response.json()["detail"])
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"on": False, "since": None})
        self.assertEqual(self.marker_files(), [])

    def test_the_409_reads_the_stored_route_of_the_chat_that_is_put_on(self):
        self.set_runtime("auto")
        self.set_stored("auto")
        with mock.patch.object(self.plan, "stored_runtime", create=True, return_value="auto") as read:
            self.assertEqual(self.http.put(f"{self.base}/sess-1", json={"on": True}).status_code, 200)
        read.assert_called_once_with("sess-1")

    def test_a_chat_in_plan_mode_whose_stored_route_is_codex_gets_its_turn_vetoed_with_no_planning_line(self):
        self.plan.set_mode("sess-1", True)  # switched on, then the chat was resumed on its Codex route
        self.codex_row()
        answer = self.llm()
        self.assertEqual(answer["action"], "block")
        self.assertIn("stored route", answer["message"])
        self.assertNotIn("context", answer, "never tell the model 'PLAN MODE is on' when nothing blocks")

    def test_a_stored_route_read_failure_in_a_plan_mode_chat_vetoes(self):
        self.plan.set_mode("sess-1", True)
        self.set_runtime("auto")
        self.set_stored(error=sqlite3.OperationalError("database is locked"))
        answer = self.llm()
        self.assertEqual(answer["action"], "block")
        self.assertIn("could not be read", answer["message"])
        self.assertNotIn("context", answer)

    def test_a_chat_that_is_not_in_plan_mode_reads_no_stored_route(self):
        self.set_runtime("auto")
        self.set_stored(error=AssertionError("stored route read"))
        self.assertIsNone(self.llm(session_id="never-on"))
        self.assertIsNone(self.llm(session_id="never-on", conversation_id="also-never-on", parent_session_id="nor-this"))
        self.assertIsNone(self.llm(session_id=""))

    def test_the_veto_reads_the_stored_route_of_every_id_it_was_given(self):
        self.plan.set_mode("sess-1", True)
        self.set_runtime("auto")
        with mock.patch.object(self.plan, "stored_runtime", create=True, return_value="auto") as read:
            self.assertEqual(self.llm(), {"context": self.plan.PLAN_CONTEXT})
        read.assert_called_once_with("sess-1", "", "")

    def test_a_stored_codex_route_on_the_lineage_id_vetoes_the_compacted_chat(self):
        self.plan.set_mode("old", True)
        self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.set_runtime("auto")
        self.stored.stop()
        self.stored = mock.patch.object(self.plan, "stored_runtime", create=True, side_effect=lambda *ids: "codex_app_server" if "old" in ids else "auto")
        self.stored.start()
        self.assertEqual(self.llm(session_id="new", parent_session_id="old")["action"], "block")

    def test_the_default_route_keeps_the_planning_line(self):
        self.plan.set_mode("sess-1", True)
        self.set_runtime("auto")
        self.set_stored("auto")
        self.assertEqual(self.llm(), {"context": self.plan.PLAN_CONTEXT})

    # -- 🟢2: the conversation id -------------------------------------------------------------------------------------
    def test_the_turn_veto_matches_the_conversation_id_like_the_tool_hook(self):
        self.plan.set_mode("root", True)
        self.set_runtime("codex_app_server")
        answer = self.llm(session_id="child-after-compaction", conversation_id="root")
        self.assertEqual(answer["action"], "block", "only the conversation id is on")

    def test_the_turn_veto_matches_the_parent_session_id_stock_sends(self):
        self.plan.set_mode("old", True)
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="new", parent_session_id="old")["action"], "block")

    def test_with_a_failed_compaction_marker_and_a_broken_database_the_new_id_is_still_vetoed_through_its_marked_parent(self):
        self.plan.set_mode("old", True)
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError("disk full")):
            self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.corrupt_database()
        self.set_runtime("codex_app_server")
        self.assertEqual(self.llm(session_id="new", parent_session_id="old")["action"], "block")
        self.assertEqual(self.llm(session_id="new", conversation_id="old")["action"], "block")

    # -- the reader itself, against stock's real SessionDB ------------------------------------------------------------
    def real_session_db(self):
        stock = pathlib.Path(os.environ.get("HERMES_AGENT_DIR", os.path.expanduser("~/.hermes/hermes-agent")))
        if not (stock / "hermes_state.py").exists():
            self.skipTest("stock Hermes is not on this machine")
        sys.path.insert(0, str(stock))
        self.addCleanup(sys.path.remove, str(stock))
        from hermes_state import SessionDB  # noqa: PLC0415 - stock's own writer, used here only to build a fixture in the TEMP home

        self.assertTrue(os.path.realpath(os.environ["HERMES_HOME"]).startswith(os.path.realpath(self.home)))
        return SessionDB

    def test_stored_runtime_reads_both_stored_shapes_with_stock_session_db_and_never_writes(self):
        self.stored.stop()
        self.stored = mock.patch.object(self.plan, "stored_runtime", self.plan.stored_runtime)  # the real one
        self.stored.start()
        SessionDB = self.real_session_db()
        db = SessionDB(db_path=pathlib.Path(self.home) / "state.db")
        db.create_session("tui", "cli", model="m", model_config={"api_mode": "codex_app_server"})
        db.create_session("gw", "cli", model="m", model_config={"gateway_runtime": {"provider": "openai", "api_mode": "codex_app_server"}})
        db.create_session("plain", "cli", model="m", model_config={"provider": "openai", "api_mode": "chat_completions"})
        db.create_session("bare", "cli", model="m")
        db.close()
        home = pathlib.Path(self.home)
        snapshot = lambda: (home / "state.db").read_bytes()  # noqa: E731  (a -shm/-wal sidecar may appear: that is SQLite's own reader housekeeping)
        before = snapshot()
        for ids, expected in ((("tui",), "codex_app_server"), (("gw",), "codex_app_server"), (("plain",), "auto"), (("bare",), "auto"),
                              (("no-such-row",), "auto"), (("plain", "tui"), "codex_app_server"), (("", None), "auto"), ((), "auto")):
            with self.subTest(ids=ids):
                self.assertEqual(self.plan.stored_runtime(*ids), expected)
        self.assertEqual(snapshot(), before, "reading a stored route writes nothing: state.db has the same bytes")

    def test_stored_runtime_raises_when_the_database_cannot_be_opened(self):
        self.stored.stop()
        self.stored = mock.patch.object(self.plan, "stored_runtime", self.plan.stored_runtime)
        self.stored.start()
        self.real_session_db()
        (pathlib.Path(self.home) / "state.db").unlink(missing_ok=True)
        with self.assertRaises(Exception):
            self.plan.stored_runtime("sess-1")
        self.assertFalse((pathlib.Path(self.home) / "state.db").exists(), "a read-only open creates nothing")


class IdLessCallTest(SafetyTest):
    def test_an_id_less_tool_call_is_allowed_while_a_chat_is_on_so_other_bots_are_not_stopped(self):
        """Pins the README limit: the Codex MCP bridge and execute_code kernels call with no ids; the turn veto, not this hook, covers Codex."""
        self.plan.set_mode("sess-1", True)
        self.assertIsNone(self.pre_tool("write_file"))
        self.assertIsNone(self.pre_tool("write_file", session_id="", conversation_id=""))
        self.assertIsNotNone(self.pre_tool("write_file", session_id="sess-1"))


class MarkerTest(SafetyTest):
    """🟡2 / P6. A broken database blocks only a chat that has a marker."""

    def test_on_writes_a_marker_and_off_removes_it(self):
        self.plan.set_mode("sess-1", True)
        self.assertEqual(len(self.marker_files()), 1)
        self.assertTrue(self.plan.marker_exists("sess-1"))
        self.assertFalse(self.plan.marker_exists("sess-2"))
        self.plan.set_mode("sess-1", False)
        self.assertEqual(self.marker_files(), [])

    def test_a_second_on_keeps_one_marker(self):
        self.plan.set_mode("sess-1", True)
        self.plan.set_mode("sess-1", True)
        self.assertEqual(len(self.marker_files()), 1)

    def test_any_id_the_route_accepts_is_a_safe_marker_name(self):
        for odd in ("..", ".", "a:b", "A" * 128, "a.b_c-d"):
            self.plan.set_mode(odd, True)
            self.assertTrue(self.plan.marker_exists(odd), odd)
            self.assertEqual(self.plan.marker_dir(), pathlib.Path(self.plan.marker_dir()))
        self.assertEqual(len(self.marker_files()), 5)
        self.assertEqual([p.name for p in self.plan.marker_dir().parent.iterdir() if p.is_file() and p.name.endswith(".on")], [])

    def test_ids_that_differ_only_by_case_get_two_markers(self):
        self.plan.set_mode("abc", True)
        self.assertFalse(self.plan.marker_exists("ABC"))

    def test_off_removes_every_marker_of_the_lineage_and_only_those(self):
        self.plan.set_mode("A", True)
        self.plan.set_mode("Z", True)
        self.plugin.on_post_compaction(session_id="B", old_session_id="A")
        self.assertEqual(len(self.marker_files()), 3, "A, B and the other chat Z")
        self.plan.set_mode("B", False)
        self.assertFalse(self.plan.marker_exists("A"))
        self.assertFalse(self.plan.marker_exists("B"))
        self.assertTrue(self.plan.marker_exists("Z"))

    def test_compaction_writes_the_marker_of_the_new_id(self):
        self.plan.set_mode("A", True)
        self.plugin.on_post_compaction(session_id="B", old_session_id="A")
        self.assertTrue(self.plan.marker_exists("B"))
        self.corrupt_database()
        self.assertIsNotNone(self.pre_tool("terminal", session_id="B", conversation_id="B"))

    def test_a_compaction_of_a_chat_that_is_off_writes_no_marker(self):
        self.plugin.on_post_compaction(session_id="B", old_session_id="A")
        self.assertEqual(self.marker_files(), [])

    # -- the review's P6 ----------------------------------------------------------------------------------------------
    def test_p6_a_corrupt_database_and_a_chat_that_was_never_in_plan_mode_means_allowed(self):
        self.plan.set_mode("planning-chat", True)
        self.corrupt_database()
        for tool in TOOLS_WITH_EFFECTS:
            self.assertIsNone(self.pre_tool(tool, session_id="telegram-bot", conversation_id="telegram-bot"), tool)

    def test_p6_a_corrupt_database_and_a_marked_chat_means_blocked(self):
        self.plan.set_mode("planning-chat", True)
        self.corrupt_database()
        for tool in TOOLS_WITH_EFFECTS:
            message = self.pre_tool(tool, session_id="planning-chat", conversation_id="planning-chat")
            self.assertIsNotNone(message, tool)
            self.assertIn("not run", message)

    def test_a_marked_conversation_id_alone_blocks_and_so_does_a_marked_session_id_alone(self):
        self.plan.set_mode("root", True)
        self.plan.set_mode("tip", True)
        self.corrupt_database()
        self.assertIsNotNone(self.pre_tool("terminal", session_id="child", conversation_id="root"))
        self.assertIsNotNone(self.pre_tool("terminal", session_id="tip", conversation_id="other"))

    def test_a_locked_database_error_is_handled_like_a_corrupt_one(self):
        self.plan.set_mode("sess-1", True)
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertIsNotNone(self.pre_tool("terminal", session_id="sess-1"))
            self.assertIsNone(self.pre_tool("terminal", session_id="sess-2"))

    def test_a_chat_with_no_ids_and_a_broken_database_is_allowed(self):
        self.plan.set_mode("sess-1", True)
        self.corrupt_database()
        self.assertIsNone(self.pre_tool("terminal"))
        self.assertIsNone(self.pre_tool("terminal", session_id="", conversation_id=""))

    def test_an_off_chat_has_no_marker_so_a_broken_database_no_longer_blocks_it(self):
        self.plan.set_mode("sess-1", True)
        self.plan.set_mode("sess-1", False)
        self.corrupt_database()
        self.assertIsNone(self.pre_tool("terminal", session_id="sess-1"))

    def test_both_reads_failing_means_blocked(self):
        """The database is corrupt AND the marker directory cannot be read (a real permission error, not a mock)."""
        self.plan.set_mode("sess-1", True)
        self.corrupt_database()
        directory = self.plan.marker_dir()
        directory.chmod(0o000)
        self.addCleanup(self.restore_mode, directory)
        for chat in ("sess-1", "never-on"):
            message = self.pre_tool("terminal", session_id=chat, conversation_id=chat)
            self.assertIsNotNone(message, f"{chat}: nothing could be read, so nothing is known")
            self.assertIn("not run", message)

    def test_both_reads_failing_with_mocks(self):
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")), \
                mock.patch.object(self.plan.os, "stat", side_effect=PermissionError("denied")):
            self.assertIsNotNone(self.pre_tool("terminal", session_id="never-on"))

    def test_allowlisted_tools_never_read_the_database_or_the_marker(self):
        self.plan.set_mode("sess-1", True)
        self.corrupt_database()
        with mock.patch.object(self.plan.os, "stat", side_effect=AssertionError("marker read")):
            for tool in sorted(self.plan.ALLOWED_TOOLS):
                self.assertIsNone(self.pre_tool(tool, session_id="sess-1"), tool)

    def test_a_database_that_reads_fine_still_decides_alone(self):
        """A stray marker (a crash between the two writes of an off) must not block a chat whose database row says off."""
        self.plan.set_mode("sess-1", True)
        with self.meta.connect() as conn:
            conn.execute("DELETE FROM plan_mode")
        self.assertTrue(self.plan.marker_exists("sess-1"))
        self.assertIsNone(self.pre_tool("terminal", session_id="sess-1"))

    # -- the PUT --------------------------------------------------------------------------------------------------------
    def test_a_marker_write_failure_on_on_fails_the_put_with_503_and_leaves_plan_mode_off(self):
        marker_dir = self.plan.marker_dir()
        marker_dir.parent.mkdir(parents=True, exist_ok=True)
        marker_dir.write_text("a file where the marker directory should be")
        response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "store_unavailable")
        with closing(self.meta.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM plan_mode").fetchone()[0], 0, "no row without its marker")
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"on": False, "since": None})

    def test_a_failing_marker_write_alone_fails_the_put_and_writes_no_row(self):
        """The write itself fails (disk full), the directory is fine: the PUT is 503 and no row is written."""
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError(28, "No space left on device")):
            response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "store_unavailable")
        self.assertFalse(self.plan.is_on("sess-1"))
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"on": False, "since": None})

    def test_a_database_failure_on_on_removes_the_marker_it_just_wrote(self):
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            response = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.marker_files(), [])

    def test_a_database_failure_on_a_repeated_on_keeps_the_marker_of_the_chat_that_is_on(self):
        self.plan.set_mode("sess-1", True)
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self.http.put(f"{self.base}/sess-1", json={"on": True}).status_code, 503)
        self.assertTrue(self.plan.marker_exists("sess-1"))

    def test_a_marker_removal_failure_on_off_is_503_and_a_retry_clears_it(self):
        self.plan.set_mode("sess-1", True)
        directory = self.plan.marker_dir()
        directory.chmod(0o500)  # readable, not writable: the unlink fails
        self.addCleanup(self.restore_mode, directory)
        response = self.http.put(f"{self.base}/sess-1", json={"on": False})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"], "store_unavailable")
        directory.chmod(0o700)
        again = self.http.put(f"{self.base}/sess-1", json={"on": False})
        self.assertEqual(again.status_code, 200, "the retry finds the stray marker and clears it")
        self.assertEqual(self.marker_files(), [])

    def test_a_failing_marker_write_on_compaction_never_raises_and_the_row_is_still_copied(self):
        self.plan.set_mode("A", True)
        with mock.patch.object(self.plan, "_write_marker", side_effect=OSError("disk full")):
            self.plugin.on_post_compaction(session_id="B", old_session_id="A")
        self.assertTrue(self.plan.is_on("B"))


class UnrelatedOffTest(SafetyTest):
    """🔵4 / P2. An off that clears nothing is a 404, so the app can see its id does not match."""

    def off(self, session_id):
        return self.http.put(f"{self.base}/{session_id}", json={"on": False})

    def test_an_off_for_a_chat_that_was_never_in_plan_mode_is_404_not_in_plan_mode(self):
        response = self.off("never-on")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "not_in_plan_mode")

    def test_p2_the_review_probe_compaction_while_off_then_on_via_r_then_off_via_t_is_404_and_r_stays_on(self):
        compact = lambda old, new: self.plugin.on_post_compaction(session_id=new, old_session_id=old)  # noqa: E731
        compact("R", "S")  # while off: no link
        self.assertEqual(self.http.put(f"{self.base}/R", json={"on": True}).status_code, 200)
        compact("S", "T")  # S is not on: no link
        response = self.off("T")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "not_in_plan_mode")
        self.assertIsNotNone(self.pre_tool("write_file", session_id="T", conversation_id="R"), "the lock is still there, and now the app can see why")
        self.assertEqual(self.off("R").status_code, 200)
        self.assertIsNone(self.pre_tool("write_file", session_id="T", conversation_id="R"))

    def test_an_off_for_another_chat_leaves_this_one_on(self):
        self.plan.set_mode("sess-1", True)
        self.assertEqual(self.off("sess-2").status_code, 404)
        self.assertTrue(self.plan.is_on("sess-1"))

    def test_off_via_any_lineage_id_still_works(self):
        for via in ("A", "B", "C"):
            self.plan.set_mode("A", True)
            self.plugin.on_post_compaction(session_id="B", old_session_id="A")
            self.plugin.on_post_compaction(session_id="C", old_session_id="B")
            response = self.off(via)
            self.assertEqual(response.status_code, 200, via)
            self.assertEqual(response.json(), {"on": False, "since": None})
            self.assertFalse(self.plan.is_on("A", "B", "C"), via)

    def test_a_second_off_after_a_real_off_is_404_because_nothing_is_on(self):
        self.plan.set_mode("sess-1", True)
        self.assertEqual(self.off("sess-1").status_code, 200)
        self.assertEqual(self.off("sess-1").status_code, 404)

    def test_a_stray_marker_counts_as_on_so_an_off_clears_it_with_200(self):
        self.plan.set_mode("sess-1", True)
        with self.meta.connect() as conn:
            conn.execute("DELETE FROM plan_mode")
        self.assertEqual(self.off("sess-1").status_code, 200)
        self.assertEqual(self.plan.marker_dir().exists() and self.marker_files(), [])

    def test_a_bad_id_is_still_400_and_a_database_error_is_503_not_404(self):
        self.assertEqual(self.off("a b").status_code, 400)
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self.off("sess-1").status_code, 503)

    def test_turn_off_returns_whether_anything_was_on(self):
        self.assertFalse(self.plan.turn_off("sess-1"))
        self.plan.set_mode("sess-1", True)
        self.assertTrue(self.plan.turn_off("sess-1"))
        self.assertFalse(self.plan.turn_off("sess-1"))


if __name__ == "__main__":
    unittest.main()
