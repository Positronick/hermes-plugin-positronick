"""Plan mode (D-C2/D-C3/D-C5): the per-chat flag the app sets over REST, the pre_tool_call block, the pre_llm_call line,
propose_plan, and the post_compaction carry.

Everything runs against a TEMP HERMES_HOME.
Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_plan_mode.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest import mock

# register() applies the proxy runtime to the real Hermes modules of this process: these tests are about plan mode, so it stays off.
os.environ.setdefault("POSITRONICK_PROXY", "off")

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent

# D-C5, spelled out here on purpose: a change to the list in plan_mode.py must break a test.
D_C5 = ["read_file", "search_files", "web_search", "web_extract", "session_search", "skill_view", "skills_list",
        "vision_analyze", "todo_list", "clarify", "propose_plan", "ticket_meta_get", "pins_list"]
# Not in D-C5: stock defers plugin tools behind the Tool Search bridge, so the model needs these two to reach propose_plan (see plan_mode.BRIDGE_READ_TOOLS).
BRIDGE_READ = ["tool_search", "tool_describe"]
BLOCKED_TEXT = "Plan mode is on: {tool} can change things, so it is not run. Read and plan only, then call propose_plan."


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.hooks = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}
        return None

    def register_system_prompt_section(self, **kwargs):
        pass

    def register_hook(self, name, callback, **kwargs):
        self.hooks.append((name, callback))

    def dispatch_tool(self, *args, **kwargs):
        return "{}"


class TempHome(unittest.TestCase):
    def setUp(self):
        self._home = os.environ.get("HERMES_HOME")
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        self.meta = load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.plan = load_module("positronick_plan_mode", ROOT / "plan_mode.py")
        self.plugin = load_module("positronick_plugin", ROOT / "__init__.py")
        # Importing the plugin refreshes its helper modules when any is missing from sys.modules (a fresh process): the copies loaded above are then
        # orphans, and a test that patches ``self.plan`` would patch a module the routes and hooks no longer use. Use the live ones.
        self.meta = sys.modules["positronick_ticket_meta"]
        self.plan = sys.modules["positronick_plan_mode"]
        # The tests do not run inside Hermes (hermes_cli.config is not importable from here), so the runtime reads "auto" unless a test says otherwise.
        self.runtime = mock.patch.object(self.plan, "configured_runtime", create=True, return_value="auto")
        self.runtime.start()
        # Same for the stored route: hermes_state is not importable here, and a test without a state.db has no stored route.
        self.stored = mock.patch.object(self.plan, "stored_runtime", create=True, return_value="auto")
        self.stored.start()

    def tearDown(self):
        self.stored.stop()
        self.runtime.stop()
        if self._home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._home
        shutil.rmtree(self.home, ignore_errors=True)

    def hook(self, name):
        ctx = FakeCtx()
        self.plugin.register(ctx)
        return next(callback for hook_name, callback in ctx.hooks if hook_name == name)  # the FIRST one: plan mode's (the cards' pre_llm_call is registered after it)

    def pre_tool(self, tool, **ids):
        """What stock Hermes does with the hook's answer: a block directive's message, else None (hermes_cli/plugins.py:1139-1163)."""
        answer = self.hook("pre_tool_call")(tool_name=tool, args={}, task_id="t", tool_call_id="c", turn_id="u", api_request_id="a",
                                            middleware_trace=[], **ids)
        if isinstance(answer, dict) and answer.get("action") == "block" and answer.get("message"):
            return answer["message"]
        return None


class StoreTest(TempHome):
    def test_the_table_is_created_in_the_shared_data_db(self):
        self.plan.set_mode("sess-1", True)
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(plan_mode)")]
        self.assertEqual(columns, ["session_id", "on", "since"])

    def test_an_older_database_gains_the_table_and_keeps_its_rows(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            conn.execute("DROP TABLE plan_mode")
            conn.execute("INSERT INTO ticket_meta (board, task_id, size, updated_at) VALUES ('b', 't1', 'M', 1)")
            conn.commit()
        self.assertEqual(self.plan.get_mode("sess-1"), {"on": False, "since": None})
        self.plan.set_mode("sess-1", True)
        self.assertTrue(self.plan.is_on("sess-1"))
        self.assertEqual(self.meta.get_items("b")["t1"]["size"], "M")

    def test_no_row_is_off(self):
        self.assertEqual(self.plan.get_mode("sess-1"), {"on": False, "since": None})
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_round_trip(self):
        on = self.plan.set_mode("sess-1", True)
        self.assertTrue(on["on"])
        self.assertIsInstance(on["since"], float)
        self.assertEqual(self.plan.get_mode("sess-1"), on)
        self.assertEqual(self.plan.set_mode("sess-1", False), {"on": False, "since": None})
        self.assertEqual(self.plan.get_mode("sess-1"), {"on": False, "since": None})
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_on_twice_keeps_the_first_since(self):
        first = self.plan.set_mode("sess-1", True)
        second = self.plan.set_mode("sess-1", True)
        self.assertEqual(first["since"], second["since"])

    def test_off_then_on_starts_a_new_since(self):
        first = self.plan.set_mode("sess-1", True)
        self.plan.set_mode("sess-1", False)
        with mock.patch.object(self.plan.time, "time", return_value=first["since"] + 100):
            again = self.plan.set_mode("sess-1", True)
        self.assertEqual(again["since"], first["since"] + 100)

    def test_a_row_that_says_off_reads_as_off(self):
        with closing(self.meta.connect()) as conn:
            conn.execute('INSERT INTO plan_mode (session_id, "on", since) VALUES (?, 0, 1.0)', ("sess-1",))
            conn.commit()
        self.assertEqual(self.plan.get_mode("sess-1"), {"on": False, "since": None})
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_other_sessions_are_unaffected(self):
        self.plan.set_mode("sess-1", True)
        self.assertFalse(self.plan.is_on("sess-2"))
        self.assertEqual(self.plan.get_mode("sess-2"), {"on": False, "since": None})
        self.plan.set_mode("sess-2", False)
        self.assertTrue(self.plan.is_on("sess-1"))

    def test_is_on_ignores_empty_and_non_string_ids(self):
        self.plan.set_mode("sess-1", True)
        for ids in ((), ("",), (None,), (5,), ("", None, "nope")):
            self.assertFalse(self.plan.is_on(*ids), repr(ids))
        self.assertTrue(self.plan.is_on("", None, "sess-1"))

    def test_a_second_process_sees_it_without_a_cache(self):
        self.plan.set_mode("sess-1", True)
        code = ("import importlib.util,sys;"
                "loadmod=lambda n,p:(lambda s:(sys.modules.__setitem__(n,importlib.util.module_from_spec(s)),s.loader.exec_module(sys.modules[n]))[0])"
                "(importlib.util.spec_from_file_location(n,p));"
                f"loadmod('positronick_ticket_meta',{str(ROOT / 'ticket_meta.py')!r});"
                f"loadmod('positronick_app_chats',{str(ROOT / 'app_chats.py')!r});"
                f"loadmod('positronick_plan_mode',{str(ROOT / 'plan_mode.py')!r});"
                "m=sys.modules['positronick_plan_mode'];"
                "print(m.is_on('sess-1'), m.is_on('nope'), m.get_mode('sess-1')['on'])")
        env = {**os.environ, "HERMES_HOME": self.home}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True).stdout.strip()
        self.assertEqual(out, "True False True")
        # and the other direction: the other process turns it off, this one sees that at once
        off = code.replace("print(", "m.set_mode('sess-1', False);print(")
        subprocess.run([sys.executable, "-c", off], capture_output=True, text=True, env=env, check=True)
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_session_id_rule_is_the_app_chat_rule(self):
        for good in ("a", "20261201_101530_ab12cd", "x:y.z-1_2", "A" * 128):
            self.assertEqual(self.plan.validate_session_id(good), good)
        for bad in ("", "A" * 129, "a b", "a/b", "../x", "a\n", None, 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.plan.set_mode(bad, True)
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.plan.get_mode(bad)

    def test_on_must_be_a_boolean(self):
        for bad in (None, 1, 0, "true", "", [], {}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.plan.set_mode("sess-1", bad)
        self.assertFalse(self.plan.is_on("sess-1"))

    def test_copy_state_carries_an_on_row_and_its_since(self):
        first = self.plan.set_mode("old", True)
        self.assertTrue(self.plan.copy_state("old", "new"))
        self.assertEqual(self.plan.get_mode("new"), first)
        self.assertTrue(self.plan.is_on("old"), "the old id stays on")

    def test_copy_state_does_nothing_for_off_unknown_empty_or_equal_ids(self):
        self.assertFalse(self.plan.copy_state("old", "new"))
        self.plan.set_mode("old", True)
        self.plan.set_mode("old", False)
        self.assertFalse(self.plan.copy_state("old", "new"))
        self.plan.set_mode("old", True)
        for old, new in (("", "new"), ("old", ""), ("old", "old"), (None, "new"), ("old", None)):
            self.assertFalse(self.plan.copy_state(old, new), repr((old, new)))
        self.assertFalse(self.plan.is_on("new"))

    def test_copy_state_keeps_an_existing_row_of_the_new_id(self):
        self.plan.set_mode("old", True)
        with closing(self.meta.connect()) as conn:
            conn.execute('INSERT INTO plan_mode (session_id, "on", since) VALUES (?, 0, 5.0)', ("new",))
            conn.commit()
        self.assertFalse(self.plan.copy_state("old", "new"))
        self.assertFalse(self.plan.is_on("new"), "an explicit off on the new id is not overwritten")


class RouteTest(TempHome):
    def setUp(self):
        super().setUp()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick/plan-mode"

    def test_get_without_a_row_is_off(self):
        response = self.http.get(f"{self.base}/sess-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"on": False, "since": None})

    def test_put_then_get_round_trip(self):
        put = self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertEqual(put.status_code, 200)
        body = put.json()
        self.assertEqual(set(body), {"on", "since"})
        self.assertTrue(body["on"])
        self.assertIsInstance(body["since"], float)
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), body)
        off = self.http.put(f"{self.base}/sess-1", json={"on": False})
        self.assertEqual(off.json(), {"on": False, "since": None})
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"on": False, "since": None})

    def test_the_route_and_the_hook_agree(self):
        self.http.put(f"{self.base}/sess-1", json={"on": True})
        self.assertIn("Plan mode is on", self.pre_tool("terminal", session_id="sess-1"))
        self.http.put(f"{self.base}/sess-1", json={"on": False})
        self.assertIsNone(self.pre_tool("terminal", session_id="sess-1"))

    def test_a_bad_id_is_400_bad_session_id_on_both_verbs(self):
        for bad in ("a b", "A" * 129, "a%0Ab", "a$"):
            put = self.http.put(f"{self.base}/{bad}", json={"on": True})
            self.assertEqual(put.status_code, 400, bad)
            self.assertEqual(put.json()["error"], "bad_session_id", bad)
            get = self.http.get(f"{self.base}/{bad}")
            self.assertEqual(get.status_code, 400, bad)
            self.assertEqual(get.json()["error"], "bad_session_id", bad)
        with closing(self.meta.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM plan_mode").fetchone()[0], 0)

    def test_a_missing_or_non_boolean_on_is_400_and_changes_nothing(self):
        self.http.put(f"{self.base}/sess-1", json={"on": True})
        for body in ({}, {"on": "yes"}, {"on": 1}, {"on": None}, {"off": True}):
            response = self.http.put(f"{self.base}/sess-1", json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.json()["error"], "bad_on", body)
        self.assertTrue(self.http.get(f"{self.base}/sess-1").json()["on"], "a refused PUT must not turn plan mode off")

    def test_a_database_error_is_503_never_off(self):
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            put = self.http.put(f"{self.base}/sess-1", json={"on": True})
            get = self.http.get(f"{self.base}/sess-1")
        self.assertEqual(put.status_code, 503)
        self.assertEqual(put.json()["error"], "store_unavailable")
        self.assertEqual(get.status_code, 503)
        self.assertNotIn("on", get.json())


class PreToolCallTest(TempHome):
    def test_register_hooks_both_plan_mode_hooks_and_the_tool(self):
        ctx = FakeCtx()
        self.plugin.register(ctx)
        names = [name for name, _ in ctx.hooks]
        self.assertIn("pre_tool_call", names)
        self.assertIn("pre_llm_call", names)
        self.assertIn("post_compaction", names)
        self.assertEqual(ctx.tools["propose_plan"]["toolset"], "positronick")

    def test_off_everything_runs(self):
        for tool in ("terminal", "write_file", "delegate_task", "mcp_x", "read_file"):
            self.assertIsNone(self.pre_tool(tool, session_id="sess-1", conversation_id="conv-1"), tool)

    def test_on_blocks_the_shell_files_delegation_and_an_unknown_tool(self):
        self.plan.set_mode("sess-1", True)
        for tool in ("terminal", "write_file", "patch", "delegate_task", "execute_code", "mcp_x", "mcp_github_create_issue",
                     "ticket_meta_set", "browser_click", "send_message", "cronjob", "memory", "skill_manage", "never_heard_of_it"):
            self.assertEqual(self.pre_tool(tool, session_id="sess-1"), BLOCKED_TEXT.format(tool=tool), tool)

    def test_on_allows_every_d_c5_tool(self):
        self.plan.set_mode("sess-1", True)
        for tool in D_C5:
            self.assertIsNone(self.pre_tool(tool, session_id="sess-1"), tool)

    def test_the_allowlist_is_d_c5_plus_the_two_bridge_reads_plus_reading_cards_and_nothing_else(self):
        self.assertEqual(sorted(self.plan.D_C5_TOOLS), sorted(D_C5))
        self.assertEqual(sorted(self.plan.ALLOWED_TOOLS), sorted(D_C5 + BRIDGE_READ + ["positronick_cards"]))

    def test_the_tool_search_bridge_reads_are_allowed_so_propose_plan_can_be_found_but_tool_call_is_not(self):
        self.plan.set_mode("sess-1", True)
        for tool in BRIDGE_READ:
            self.assertIsNone(self.pre_tool(tool, session_id="sess-1"), tool)
        # stock unwraps tool_call before the hook, so the hook sees the real tool; a tool_call that arrives as itself stays blocked
        self.assertEqual(self.pre_tool("tool_call", session_id="sess-1"), BLOCKED_TEXT.format(tool="tool_call"))
        self.assertIsNotNone(self.pre_tool("write_file", session_id="sess-1"), "the wrapped tool is what gets checked")

    def test_a_tool_name_is_matched_whole_never_by_prefix_case_or_padding(self):
        self.plan.set_mode("sess-1", True)
        for tool in ("read_file_and_write", "Read_File", "read_file ", " read_file", "read_file\n", "search_files2", "todo", "propose_plan_x",
                     "mcp_read_file", "", None, 5):
            self.assertIsNotNone(self.pre_tool(tool, session_id="sess-1"), repr(tool))

    def test_other_sessions_are_unaffected(self):
        self.plan.set_mode("sess-1", True)
        self.assertIsNone(self.pre_tool("terminal", session_id="sess-2", conversation_id="conv-2"))
        self.assertIsNone(self.pre_tool("terminal", session_id="", conversation_id=""))
        self.assertIsNone(self.pre_tool("terminal"))

    def test_on_for_the_conversation_id_blocks_too(self):
        # a delegated child reports its parent's conversation id (agent/prompt_cache_scope.py:40-47)
        self.plan.set_mode("conv-1", True)
        self.assertIsNotNone(self.pre_tool("terminal", session_id="child-session", conversation_id="conv-1"))
        self.assertIsNone(self.pre_tool("terminal", session_id="child-session", conversation_id="conv-2"))

    def test_the_block_is_a_directive_stock_hermes_accepts(self):
        self.plan.set_mode("sess-1", True)
        answer = self.hook("pre_tool_call")(tool_name="terminal", args={"command": "ls"}, session_id="sess-1")
        self.assertEqual(answer["action"], "block")
        self.assertTrue(answer["message"])
        self.assertIsNone(self.hook("pre_tool_call")(tool_name="read_file", args={}, session_id="sess-1"))

    def test_a_database_error_while_unknown_blocks(self):
        self.plan.set_mode("sess-1", True)
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            message = self.pre_tool("terminal", session_id="sess-1")
            self.assertIsNotNone(message, "an unreadable store is not 'off'")
            self.assertIn("terminal", message)
            self.assertIn("not run", message)
            self.assertIsNone(self.pre_tool("write_file", session_id="sess-2"), "a chat that was never in plan mode has no marker: it runs (SafetyTest has the rest)")
            for tool in D_C5 + BRIDGE_READ:
                self.assertIsNone(self.pre_tool(tool, session_id="sess-1"), f"{tool} is read-only and needs no lookup")

    def test_a_corrupt_database_file_blocks(self):
        self.plan.set_mode("sess-1", True)
        pathlib.Path(self.meta.db_path()).write_bytes(b"this is not a sqlite file" * 100)
        for sidecar in ("-wal", "-shm"):
            pathlib.Path(str(self.meta.db_path()) + sidecar).unlink(missing_ok=True)
        self.assertIsNotNone(self.pre_tool("terminal", session_id="sess-1"))

    def test_an_error_that_is_not_sqlite_blocks_too(self):
        self.plan.set_mode("sess-1", True)
        with mock.patch.object(self.plan, "is_on", side_effect=RuntimeError("boom")):
            self.assertIsNotNone(self.pre_tool("terminal", session_id="sess-1"))

    def test_the_hook_accepts_the_keywords_stock_hermes_sends_and_new_ones(self):
        self.plan.set_mode("sess-1", True)
        answer = self.hook("pre_tool_call")(tool_name="terminal", args={}, task_id="t", session_id="sess-1", tool_call_id="c", turn_id="u",
                                            api_request_id="a", middleware_trace=[], conversation_id="conv", telemetry_schema_version=3,
                                            something_new=1)
        self.assertEqual(answer["action"], "block")


class PreLlmCallTest(TempHome):
    def call(self, **kwargs):
        return self.hook("pre_llm_call")(**{"session_id": "sess-1", "task_id": "t", "turn_id": "u", "user_message": "hi",
                                            "conversation_history": [], "is_first_turn": True, "model": "m", "platform": "tui", **kwargs})

    def test_on_adds_the_planning_line(self):
        self.plan.set_mode("sess-1", True)
        self.assertEqual(self.call(), {"context": "PLAN MODE is on. Read and investigate only; change nothing. Finish with propose_plan, then stop."})

    def test_off_and_other_sessions_add_nothing(self):
        self.assertIsNone(self.call())
        self.plan.set_mode("sess-1", True)
        self.assertIsNone(self.call(session_id="sess-2"))
        self.assertIsNone(self.call(session_id=""))
        self.plan.set_mode("sess-1", False)
        self.assertIsNone(self.call())

    def test_a_database_error_adds_nothing_and_does_not_raise(self):
        self.plan.set_mode("sess-1", True)
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.assertIsNone(self.call())


class ProposePlanTest(TempHome):
    def setUp(self):
        super().setUp()
        ctx = FakeCtx()
        self.plugin.register(ctx)
        self.tool = ctx.tools["propose_plan"]
        self.handler = self.tool["handler"]

    def plan_args(self, **overrides):
        base = {"title": "Fix the bug", "steps": [{"id": "1", "content": "Read the code"}, {"id": "1a", "content": "Find it", "parent": "1"}]}
        base.update(overrides)
        return base

    def assertRefused(self, args, needle):
        answer = json.loads(self.handler(args))
        self.assertFalse(answer["ok"], args)
        self.assertIn(needle, answer["error"])

    def test_a_good_plan_gets_the_stop_text(self):
        self.assertEqual(self.handler(self.plan_args()),
                         "Plan shown to the person. Stop here and wait for their reply; do not start the work.")

    def test_every_optional_field_is_accepted_at_its_cap(self):
        args = self.plan_args(title="t" * 120, summary="s" * 1000, plan_markdown="m" * 12000, questions=["q" * 400] * 5,
                              steps=[{"id": str(i), "content": "c" * 400} for i in range(40)])
        self.assertTrue(self.handler(args).startswith("Plan shown"))

    def test_title_caps(self):
        self.assertRefused(self.plan_args(title="t" * 121), "title")
        self.assertRefused(self.plan_args(title=""), "title")
        self.assertRefused(self.plan_args(title="   "), "title")
        self.assertRefused({"steps": self.plan_args()["steps"]}, "title")
        self.assertRefused(self.plan_args(title=5), "title")

    def test_summary_cap(self):
        self.assertRefused(self.plan_args(summary="s" * 1001), "summary")
        self.assertRefused(self.plan_args(summary=5), "summary")

    def test_step_count_caps(self):
        self.assertRefused(self.plan_args(steps=[]), "steps")
        self.assertRefused({"title": "x"}, "steps")
        self.assertRefused(self.plan_args(steps="1. do it"), "steps")
        self.assertRefused(self.plan_args(steps=[{"id": str(i), "content": "c"} for i in range(41)]), "steps")

    def test_step_field_caps(self):
        self.assertRefused(self.plan_args(steps=[{"id": "1", "content": "c" * 401}]), "content")
        self.assertRefused(self.plan_args(steps=[{"id": "1", "content": ""}]), "content")
        self.assertRefused(self.plan_args(steps=[{"id": "", "content": "c"}]), "id")
        self.assertRefused(self.plan_args(steps=[{"content": "c"}]), "id")
        self.assertRefused(self.plan_args(steps=[{"id": "1"}]), "content")
        self.assertRefused(self.plan_args(steps=[{"id": "1", "content": "c", "parent": 5}]), "parent")
        self.assertRefused(self.plan_args(steps=["do it"]), "object")
        self.assertRefused(self.plan_args(steps=[{"id": "1", "content": "c", "extra": 1}]), "extra")

    def test_markdown_cap(self):
        self.assertRefused(self.plan_args(plan_markdown="m" * 12001), "plan_markdown")

    def test_question_caps(self):
        self.assertRefused(self.plan_args(questions=["q"] * 6), "questions")
        self.assertRefused(self.plan_args(questions="why?"), "questions")
        self.assertRefused(self.plan_args(questions=["q" * 401]), "question 1")
        self.assertRefused(self.plan_args(questions=[5]), "question 1")
        self.assertTrue(self.handler(self.plan_args(questions=[])).startswith("Plan shown"))

    def test_unknown_arguments_and_non_objects_are_refused(self):
        self.assertRefused(self.plan_args(color="red"), "color")
        self.assertRefused(["not", "an", "object"], "object")
        self.assertRefused(None, "object")

    def test_the_schema_names_the_same_caps_the_handler_enforces(self):
        schema = self.tool["schema"]
        self.assertEqual(schema["name"], "propose_plan")
        props = schema["parameters"]["properties"]
        self.assertEqual(schema["parameters"]["required"], ["title", "steps"])
        self.assertEqual(sorted(props), ["plan_markdown", "questions", "steps", "summary", "title"])
        self.assertEqual((props["steps"]["minItems"], props["steps"]["maxItems"], props["questions"]["maxItems"]), (1, 40, 5))
        self.assertEqual(sorted(props["steps"]["items"]["properties"]), ["content", "id", "parent"])

    def test_it_changes_nothing_and_never_raises(self):
        self.plan.set_mode("sess-1", True)
        self.handler(self.plan_args(), session_id="sess-1", task_id="t")
        self.assertTrue(self.plan.is_on("sess-1"), "propose_plan leaves plan mode to the app's Approve (D-C4)")


class CompactionTest(TempHome):
    def test_compaction_keeps_plan_mode_on_for_the_new_session_id(self):
        first = self.plan.set_mode("old", True)
        # the keyword names stock Hermes passes (agent/compaction_events.py:246-249)
        self.plugin.on_post_compaction(session_id="new", old_session_id="old", kind="summarize", reason="auto",
                                       before_tokens=10, after_tokens=5, messages_removed=3)
        self.assertEqual(self.plan.get_mode("new"), first)
        self.assertIsNotNone(self.pre_tool("terminal", session_id="new"))

    def test_the_registered_hook_does_the_same_and_keeps_the_app_chat_mark(self):
        app_chats = sys.modules["positronick_app_chats"]
        app_chats.mark("old")
        self.plan.set_mode("old", True)
        self.hook("post_compaction")(session_id="new", old_session_id="old")
        self.assertTrue(self.plan.is_on("new"))
        self.assertTrue(app_chats.is_app_chat("new"))

    def test_a_chat_that_was_off_stays_off_after_compaction(self):
        self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.assertFalse(self.plan.is_on("new"))
        self.assertIsNone(self.pre_tool("terminal", session_id="new"))

    def test_a_failing_plan_mode_copy_never_raises_and_still_copies_the_app_chat_mark(self):
        app_chats = sys.modules["positronick_app_chats"]
        app_chats.mark("old")
        with mock.patch.object(self.plugin.plan_mode, "copy_state", side_effect=sqlite3.OperationalError("locked")):
            self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.assertTrue(app_chats.is_app_chat("new"))

    def test_a_failing_app_chat_copy_still_copies_plan_mode(self):
        self.plan.set_mode("old", True)
        with mock.patch.object(self.plugin.app_chats, "copy_mark", side_effect=sqlite3.OperationalError("locked")):
            self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.assertTrue(self.plan.is_on("new"))


class LineageOffTest(TempHome):
    """After a compaction there are two ``on`` rows (old id, new id) and the hook matches session_id OR conversation_id
    (the lineage root), so an off for one id left the other blocking while GET said off. Off must clear the whole lineage, whichever id the app sends."""

    def compact(self, old, new):
        """The call stock Hermes makes (agent/compaction_events.py:253-259): session_id is the NEW id, old_session_id the old one."""
        self.plugin.on_post_compaction(session_id=new, old_session_id=old, kind="summarize", reason="auto",
                                       before_tokens=10, after_tokens=5, messages_removed=3)

    def writes(self, session_id, conversation_id):
        return self.pre_tool("write_file", session_id=session_id, conversation_id=conversation_id)

    def test_after_a_compaction_the_hook_still_blocks_until_off(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.assertIsNotNone(self.writes("B", "A"))

    def test_off_via_the_old_id_clears_the_new_id_too(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.assertEqual(self.plan.set_mode("A", False), {"on": False, "since": None})
        self.assertEqual(self.plan.get_mode("A"), {"on": False, "since": None})
        self.assertEqual(self.plan.get_mode("B"), {"on": False, "since": None})
        self.assertIsNone(self.writes("B", "A"))
        self.assertIsNone(self.pre_tool("terminal", session_id="B"))

    def test_off_via_the_new_id_clears_the_old_id_too(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.plan.set_mode("B", False)
        self.assertFalse(self.plan.get_mode("A")["on"])
        self.assertFalse(self.plan.get_mode("B")["on"])
        self.assertIsNone(self.writes("B", "A"), "the hook's conversation_id is the old lineage root")

    def test_a_two_compaction_chain_is_cleared_by_off_via_the_last_id(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.compact("B", "C")
        for sid in ("A", "B", "C"):
            self.assertTrue(self.plan.get_mode(sid)["on"], sid)
        self.plan.set_mode("C", False)
        for sid in ("A", "B", "C"):
            self.assertFalse(self.plan.get_mode(sid)["on"], sid)
        self.assertIsNone(self.writes("C", "A"))
        self.assertIsNone(self.writes("B", "A"))

    def test_off_via_the_middle_id_clears_both_ends(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.compact("B", "C")
        self.plan.set_mode("B", False)
        for sid in ("A", "B", "C"):
            self.assertFalse(self.plan.get_mode(sid)["on"], sid)

    def test_off_via_the_http_route_clears_the_lineage(self):
        api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(api.router, prefix="/api/plugins/positronick")
        http = TestClient(app)
        base = "/api/plugins/positronick/plan-mode"
        self.assertEqual(http.put(f"{base}/A", json={"on": True}).status_code, 200)
        self.compact("A", "B")
        self.assertTrue(http.get(f"{base}/B").json()["on"])
        self.assertEqual(http.put(f"{base}/B", json={"on": False}).json()["on"], False)
        self.assertFalse(http.get(f"{base}/A").json()["on"])
        self.assertFalse(http.get(f"{base}/B").json()["on"])

    def test_another_lineage_stays_on(self):
        self.plan.set_mode("A", True)
        self.plan.set_mode("X", True)
        self.compact("A", "B")
        self.compact("X", "Y")
        self.plan.set_mode("B", False)
        for sid in ("A", "B"):
            self.assertFalse(self.plan.get_mode(sid)["on"], sid)
        for sid in ("X", "Y"):
            self.assertTrue(self.plan.get_mode(sid)["on"], sid)
        self.assertIsNotNone(self.writes("Y", "X"))

    def test_an_unrelated_chat_that_was_never_compacted_stays_on(self):
        self.plan.set_mode("A", True)
        self.plan.set_mode("Z", True)
        self.compact("A", "B")
        self.plan.set_mode("A", False)
        self.assertTrue(self.plan.get_mode("Z")["on"])

    def test_off_then_on_again_works_and_off_again_clears_everything(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.plan.set_mode("A", False)
        self.plan.set_mode("A", True)  # the chat is planning again; B is the live session id
        self.assertIsNotNone(self.writes("B", "A"))
        self.plan.set_mode("B", False)
        self.assertIsNone(self.writes("B", "A"))
        self.assertFalse(self.plan.is_on("A", "B"))

    def test_on_via_the_new_id_alone_after_an_off_is_cleared_by_off_via_the_old_id(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.plan.set_mode("A", False)
        self.plan.set_mode("B", True)
        self.plan.set_mode("A", False)
        self.assertFalse(self.plan.is_on("B"))

    def test_a_compaction_of_a_chat_that_is_off_records_no_link(self):
        self.compact("A", "B")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM plan_mode_links").fetchone()[0], 0)
        self.plan.set_mode("B", True)
        self.plan.set_mode("A", False)
        self.assertTrue(self.plan.is_on("B"), "A and B were never linked: an off for A must not reach B")

    def test_a_repeated_compaction_call_is_harmless(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.compact("A", "B")
        self.plan.set_mode("B", False)
        self.assertFalse(self.plan.is_on("A", "B"))

    def test_a_cycle_in_the_links_ends(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.plan.set_mode("B", True)
        self.compact("B", "A")
        self.plan.set_mode("A", False)
        self.assertFalse(self.plan.is_on("A", "B"))

    def test_an_older_database_gains_the_links_table(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            conn.execute("DROP TABLE plan_mode_links")
            conn.commit()
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        self.plan.set_mode("B", False)
        self.assertFalse(self.plan.is_on("A"))

    def test_a_failing_off_raises_and_leaves_the_flag_on(self):
        self.plan.set_mode("A", True)
        self.compact("A", "B")
        with mock.patch.object(self.plan.ticket_meta, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.plan.set_mode("B", False)
        self.assertTrue(self.plan.is_on("A", "B"))
        self.assertIsNotNone(self.writes("B", "A"))


if __name__ == "__main__":
    unittest.main()
