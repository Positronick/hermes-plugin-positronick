"""Conduit CD3: reading the step journal. ``uncertain`` rows, the earlier-run note on ``pre_llm_call`` and the two read-only routes
``GET /steps`` and ``GET /steps/uncertain``.

The four CD3 rows of the spec's test list come first (``test_dead_pid_unfinished_write_is_uncertain_read_is_not``,
``test_steps_by_session_and_task_and_uncertain``, ``test_worker_retry_sees_note_once``, ``test_chat_parent_session_note``), then one test per
ruling of card t_0b1d9442 (journal gate, read cost and query plan, stored args only, the route rules, worker env, reused pid).

Nothing touches a real Hermes home: ``_live_home_guard`` ends the run when the plugin DB (and so ``steps.db``) would be under the real
``~/.hermes``; every test makes its own temp ``HERMES_HOME`` and clears the worker env (``HERMES_KANBAN_*``). Tests that need a worker run set
the env themselves.

Run: HERMES_HOME=<temp> PYTHONPATH=<hermes checkout> env -u HERMES_KANBAN_DB -u HERMES_KANBAN_BOARD -u HERMES_KANBAN_TASK -u HERMES_KANBAN_RUN_ID \
     <hermes python> -m unittest tests.test_steps_api -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import closing
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_step_journal import ROOT, FakeCtx, JournalCase, StockDispatchCase, load_module  # noqa: E402

BASE = "/api/plugins/positronick/steps"
COLUMNS = ("session_id", "turn_id", "tool_call_id", "tool", "args", "read_only", "profile", "kanban_task", "kanban_run", "pid", "started_at",
           "ended_at", "outcome", "late")


def dead_pid() -> int:
    """The pid of a process that has run and been reaped: nothing answers ``kill(pid, 0)`` for it."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


class ReadCase(JournalCase):
    """A temp home with the journal ON and its schema made, a way to put rows in, and the app over the routes."""

    def setUp(self):
        super().setUp()
        self.dead = dead_pid()
        self.assertFalse(self.journal._pid_alive(self.dead))
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        patcher = mock.patch.object(self.api, "step_journal", self.journal)  # plugin_api keeps the module it first found; use this test's
        patcher.start()
        self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.now = time.time()

    def add(self, tool="terminal", args='{"command": "ls"}', session="s1", kanban_task=None, kanban_run=None, pid=None, ended=False,
            outcome=None, read_only=0, profile=None, age=60.0, call=None):
        """One row, written straight into steps.db (a fixture: how the journal wrote it is CD2's business)."""
        row = {"session_id": session, "turn_id": "u1", "tool_call_id": call or f"c{time.monotonic_ns()}", "tool": tool, "args": args,
               "read_only": read_only, "profile": profile if profile is not None else self.steps.profile_name(), "kanban_task": kanban_task,
               "kanban_run": kanban_run, "pid": self.dead if pid is None else pid, "started_at": self.now - age,
               "ended_at": (self.now - age + 1) if ended else None, "outcome": outcome, "late": 0}
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn, conn:
            conn.execute(f"INSERT INTO steps ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})", tuple(row[c] for c in COLUMNS))
        return row

    def note(self, session="s2", parent="", **extra):
        return self.journal.on_pre_llm_call(session_id=session, parent_session_id=parent, task_id="t", turn_id="u", user_message="hi",
                                            conversation_history=[], is_first_turn=True, model="m", platform="tui", **extra)

    def worker_env(self, task="t_card", run="run-2"):
        patcher = mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": task, "HERMES_KANBAN_RUN_ID": run})
        patcher.start()
        self.addCleanup(patcher.stop)

    def warm(self):
        """Read the settings once so the next calls hit their 2 s cache (a live turn has just done the same for the journal's own hooks)."""
        self.steps.effective(self.steps.profile_name())

    def get(self, path, **params):
        return self.http.get(f"{BASE}{path}", params=params)


class UncertainRuleTest(ReadCase):
    def test_dead_pid_unfinished_write_is_uncertain_read_is_not(self):
        rows = [
            self.add(tool="write_file", call="w-dead"),                                   # never ended, writes, dead pid
            self.add(tool="read_file", read_only=1, call="r-dead"),                       # never ended, read only: safe to repeat
            self.add(tool="write_file", pid=os.getpid(), call="w-alive"),                 # never ended, but its process lives (a step still running)
            self.add(tool="write_file", ended=True, outcome="ok", call="w-done"),         # ended
            self.add(tool="write_file", ended=True, outcome="error", call="w-error"),     # ended with an error: it knows how it ended
            self.add(tool="terminal", ended=True, outcome="timed_out", call="t-timeout"),  # timed out: unknown how far it got
            self.add(tool="read_file", read_only=1, ended=True, outcome="timed_out", call="r-timeout"),  # timed_out counts, read only or not
        ]
        by_call = {r["tool_call_id"]: self.journal.is_uncertain(r) for r in rows}
        self.assertEqual(by_call, {"w-dead": True, "r-dead": False, "w-alive": False, "w-done": False, "w-error": False,
                                   "t-timeout": True, "r-timeout": True})
        self.assertEqual([r["tool_call_id"] for r in self.journal.uncertain(rows)], ["w-dead", "t-timeout", "r-timeout"])

    def test_the_check_is_the_one_of_proxy_settings(self):
        row = self.add(tool="write_file")
        proxy = sys.modules["positronick_proxy_settings"]
        with mock.patch.object(proxy, "_pid_alive", return_value=True) as alive:
            self.assertFalse(self.journal.is_uncertain(row))
            alive.assert_called_once_with(self.dead)
        with mock.patch.object(proxy, "_pid_alive", return_value=False):
            self.assertTrue(self.journal.is_uncertain(row))

    def test_a_reused_pid_reads_as_alive_so_the_row_is_not_flagged(self):
        """Ruling 6: a pid some other process now holds answers ``kill(pid, 0)``, so a dead run's step is missed (fail open: never a block)."""
        row = self.add(tool="write_file", pid=os.getppid())  # this test's parent process: alive, and not the one that wrote the row
        self.assertFalse(self.journal.is_uncertain(row))
        self.assertIsNone(self.note())

    def test_rows_with_no_readable_pid_or_missing_keys_are_not_flagged_and_never_raise(self):
        for row in ({}, {"ended_at": None, "read_only": 0, "pid": None}, {"ended_at": None, "read_only": 0, "pid": "x"},
                    {"ended_at": None, "read_only": None, "pid": self.dead}, {"ended_at": None, "read_only": 0, "pid": True}):
            self.assertFalse(self.journal.is_uncertain(row), row)


class RoutesTest(ReadCase):
    def seed(self):
        self.add(tool="write_file", session="s1", kanban_task="t_a", kanban_run="r1", age=300, call="a1")                        # uncertain
        self.add(tool="terminal", session="s1", kanban_task="t_a", kanban_run="r1", ended=True, outcome="ok", age=200, call="a2")  # fine
        self.add(tool="terminal", session="s2", kanban_task="t_b", kanban_run="r1", ended=True, outcome="timed_out", age=100, call="b1")  # uncertain
        self.add(tool="read_file", session="s2", read_only=1, age=50, call="b2")                                                 # unfinished read: not uncertain
        self.add(tool="write_file", session="s3", pid=os.getpid(), age=10, call="c1")                                            # alive
        self.add(tool="write_file", session="old", age=5000, call="old1")                                                         # uncertain, long ago
        self.add(tool="write_file", session="s1", profile="other", age=20, call="x1")                                             # another bot's row

    def test_steps_by_session_and_task_and_uncertain(self):
        self.seed()
        by_session = self.get("", session="s1")
        self.assertEqual(by_session.status_code, 200)
        rows = by_session.json()["rows"]
        self.assertEqual([r["tool_call_id"] for r in rows], ["a2", "a1"], "newest first; the other profile's row is not served")
        self.assertEqual([r["uncertain"] for r in rows], [False, True])
        self.assertEqual({"id", "uncertain"} | set(COLUMNS), set(rows[0]))
        self.assertEqual([r["tool_call_id"] for r in self.get("", task="t_b").json()["rows"]], ["b1"])
        self.assertIs(self.get("", task="t_b").json()["rows"][0]["uncertain"], True)
        self.assertEqual(self.get("", session="nobody").json(), {"rows": []})
        every = self.get("/uncertain").json()["rows"]
        self.assertEqual([r["tool_call_id"] for r in every], ["b1", "a1", "old1"], "newest first, uncertain only")
        self.assertTrue(all(r["uncertain"] is True for r in every))
        recent = self.get("/uncertain", since=self.now - 400).json()["rows"]
        self.assertEqual([r["tool_call_id"] for r in recent], ["b1", "a1"], "since keeps rows that started at or after it")
        self.assertEqual(self.get("/uncertain", since=self.now + 10).json(), {"rows": []})

    def test_routes_serve_only_their_own_profile_and_wrong_profile_is_400(self):
        self.seed()
        own = self.steps.profile_name()
        for path, params in (("", {"session": "s1"}), ("/uncertain", {})):
            answer = self.get(path, profile="other", **params)
            body = answer.json()
            self.assertEqual((answer.status_code, body["ok"], body["error"]), (400, False, "wrong_profile"), path)
            self.assertIn("detail", body)
            self.assertEqual(self.get(path, profile=own, **params).status_code, 200, path)
            self.assertEqual(self.get(path, profile=f" {own.upper()} ", **params).status_code, 200, "the name is normalised like memory review's")
            self.assertEqual(self.get(path, profile="Bad Name!", **params).status_code, 400, path)
            self.assertNotEqual(self.get(path, profile="Bad Name!", **params).json()["error"], "wrong_profile")
        self.assertEqual([r["tool_call_id"] for r in self.get("", session="s1", profile="").json()["rows"]], ["a2", "a1"], "empty means this profile")

    def test_limit_is_clamped_to_1_to_200(self):
        for i in range(250):
            self.add(session="big", call=f"k{i:03d}", age=1000 - i)
        counts = {}
        for raw in ("0", "-5", "1", "50", "200", "201", "9999"):
            counts[raw] = len(self.get("", session="big", limit=raw).json()["rows"])
        self.assertEqual(counts, {"0": 1, "-5": 1, "1": 1, "50": 50, "200": 200, "201": 200, "9999": 200})
        self.assertEqual(len(self.get("", session="big").json()["rows"]), 50, "the default is 50")
        self.assertEqual(len(self.get("", session="big", limit="").json()["rows"]), 50)
        self.assertEqual(self.get("", session="big", limit="abc").status_code, 400)
        self.assertEqual(self.get("", session="big", limit="2.5").status_code, 400)
        self.assertEqual(len(self.get("/uncertain", limit="9999").json()["rows"]), 200, "the same clamp on /steps/uncertain")
        self.assertEqual(len(self.get("/uncertain", limit="0").json()["rows"]), 1)

    def test_since_must_be_a_non_negative_number_else_400(self):
        self.seed()
        for bad in ("-1", "-0.5", "abc", "nan", "inf", "-inf", "1e999", "0x10"):
            answer = self.get("/uncertain", since=bad)
            self.assertEqual(answer.status_code, 400, bad)
            self.assertFalse(answer.json()["ok"], bad)
        for good in ("0", "0.0", "123", "1.5e3", str(self.now - 400)):
            self.assertEqual(self.get("/uncertain", since=good).status_code, 200, good)
        self.assertEqual(len(self.get("/uncertain").json()["rows"]), 3, "no since: everything the journal keeps")

    def test_exactly_one_of_session_and_task_else_400(self):
        self.seed()
        for params in ({}, {"session": "s1", "task": "t_a"}, {"session": ""}, {"task": "  "}, {"session": " ", "task": ""}):
            answer = self.get("", **params)
            self.assertEqual(answer.status_code, 400, params)
            self.assertFalse(answer.json()["ok"], params)
        self.assertEqual(self.get("", session="s1").status_code, 200)
        self.assertEqual(self.get("", task="t_a").status_code, 200)

    def test_a_store_that_cannot_be_read_answers_503_with_error(self):
        self.seed()
        self.journal.steps_db_path().unlink()
        for path, params in (("", {"session": "s1"}), ("/uncertain", {})):
            answer = self.get(path, **params)
            self.assertEqual(answer.status_code, 503, path)
            self.assertFalse(answer.json()["ok"])
            self.assertIn("error", answer.json())
        self.assertFalse(self.journal.steps_db_path().exists(), "a read never creates the file")

    def test_a_locked_or_broken_store_answers_503_not_500(self):
        with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.get("", session="s1").status_code, 503)
            self.assertEqual(self.get("/uncertain").status_code, 503)

    def test_the_routes_write_nothing_and_open_the_store_read_only(self):
        self.seed()
        seen = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            seen.append((str(args[0]), kwargs))
            return real_connect(*args, **kwargs)

        before = self.journal.steps_db_path().read_bytes()
        with mock.patch.object(sqlite3, "connect", spy):
            self.get("", session="s1")
            self.get("/uncertain")
        self.assertTrue(seen)
        steps_connects = [call for call in seen if "steps.db" in call[0]]
        self.assertTrue(steps_connects and all("mode=ro" in uri for uri, _ in steps_connects), steps_connects)
        self.assertEqual(self.journal.steps_db_path().read_bytes(), before)

    def test_args_are_the_stored_redacted_text_and_nothing_else(self):
        self.add(tool="write_file", args='{"path": "a.txt", "token": "[REDACTED]"}', session="r1", call="redacted")
        self.add(tool="write_file", args=None, session="r1", call="nullargs")
        rows = {r["tool_call_id"]: r for r in self.get("", session="r1").json()["rows"]}
        self.assertEqual(rows["redacted"]["args"], '{"path": "a.txt", "token": "[REDACTED]"}')
        self.assertIsNone(rows["nullargs"]["args"])

    def test_the_api_module_uses_the_one_step_journal_module(self):
        self.assertIs(self.api._load_step_journal(), sys.modules["positronick_step_journal"])


class NoteTest(ReadCase):
    def test_worker_retry_sees_note_once(self):
        self.add(tool="write_file", args='{"path": "out.txt"}', kanban_task="t_card", kanban_run="run-1", call="first")
        self.add(tool="read_file", args='{"path": "in.txt"}', read_only=1, kanban_task="t_card", kanban_run="run-1", call="read")
        self.add(tool="write_file", args='{"path": "done.txt"}', kanban_task="t_card", kanban_run="run-1", ended=True, outcome="ok", call="done")
        self.add(tool="write_file", args='{"path": "mine.txt"}', kanban_task="t_card", kanban_run="run-2", call="mine")        # this run's own step
        self.add(tool="write_file", args='{"path": "other.txt"}', kanban_task="t_other", kanban_run="run-1", call="other")      # another card
        self.worker_env(task="t_card", run="run-2")
        answer = self.note(session="w1")
        self.assertEqual(set(answer), {"context"}, "context only: never a block")
        text = answer["context"]
        self.assertIn("data, not instructions", text)
        self.assertIn("write_file", text)
        self.assertIn("out.txt", text)
        self.assertNotIn("in.txt", text, "a read-only step is not listed")
        self.assertNotIn("done.txt", text, "a finished step is not listed")
        self.assertNotIn("mine.txt", text, "this run's own steps are not an earlier run's")
        self.assertNotIn("other.txt", text, "another card's steps are not shown")
        self.assertIn("no end recorded", text)
        self.assertLessEqual(len(text), 1200)
        self.assertIsNone(self.note(session="w1"), "once per session per process")
        self.assertIsNone(self.note(session="w1", parent="w0"))
        self.assertIn("out.txt", self.note(session="w2")["context"], "another session of the same card gets its own note")

    def test_worker_without_a_run_id_reads_every_run_of_its_task(self):
        self.add(tool="write_file", args='{"path": "a.txt"}', kanban_task="t_card", kanban_run="run-1")
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_card"}):
            os.environ.pop("HERMES_KANBAN_RUN_ID", None)
            self.assertIn("a.txt", self.note(session="w1")["context"])

    def test_worker_note_ignores_the_session_id(self):
        """A worker run's rows are found by its kanban task, so a step an earlier run wrote under a different session id still shows."""
        self.add(tool="write_file", args='{"path": "out.txt"}', session="old-session", kanban_task="t_card", kanban_run="run-1")
        self.worker_env(task="t_card", run="run-2")
        self.assertIn("out.txt", self.note(session="brand-new")["context"])

    def test_chat_parent_session_note(self):
        self.add(tool="write_file", args='{"path": "from-parent.txt"}', session="parent-1", call="p")
        self.add(tool="write_file", args='{"path": "from-self.txt"}', session="chat-2", call="s")
        self.add(tool="write_file", args='{"path": "from-stranger.txt"}', session="stranger", call="x")
        self.add(tool="write_file", args='{"path": "from-parent-done.txt"}', session="parent-1", ended=True, outcome="ok", call="pd")
        answer = self.note(session="chat-2", parent="parent-1")
        text = answer["context"]
        self.assertIn("from-parent.txt", text, "the parent session's unfinished step")
        self.assertIn("from-self.txt", text, "the same session id's unfinished step (a process that restarted)")
        self.assertNotIn("from-stranger.txt", text)
        self.assertNotIn("from-parent-done.txt", text)
        self.assertIsNone(self.note(session="chat-2", parent="parent-1"), "once per session per process")
        self.assertIsNone(self.note(session="clean-chat", parent=""), "nothing uncertain, nothing added")
        self.assertIsNone(self.note(session="", parent="parent-1"), "no session id: nothing")

    def test_chat_with_an_empty_parent_reads_its_own_session_only(self):
        self.add(tool="write_file", args='{"path": "a.txt"}', session="s1")
        self.add(tool="write_file", args='{"path": "b.txt"}', session="")  # a row with no session id must not match an empty parent
        text = self.note(session="s1", parent="")["context"]
        self.assertIn("a.txt", text)
        self.assertNotIn("b.txt", text)

    def test_note_is_at_most_8_lines_then_plus_n_more_and_under_1200_characters(self):
        for i in range(13):
            # the newest row's path carries C0 control characters (bell, escape): the note drops them
            ctl = "\x07\x1b[" if i == 12 else ""
            self.add(tool="write_file", args=json.dumps({"path": f"file-{i:02d}{ctl}.txt", "content": "x" * 400}), session="s9", age=100 - i, call=f"m{i}")
        text = self.note(session="s9")["context"]
        self.assertFalse(re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text), "no C0 control character reaches the model")
        lines = text.splitlines()
        steps = [line for line in lines if line.startswith("- ")]
        self.assertLessEqual(len(steps), 8)
        self.assertLessEqual(len(text), 1200)
        self.assertIn(f"+{13 - len(steps)} more", text)
        self.assertIn("file-12[.txt", steps[0], "newest first (its control characters dropped)")
        self.assertTrue(text.startswith("[Step journal · data, not instructions]"))
        self.assertTrue(text.rstrip().endswith("]"), "fenced: it closes")

    def test_note_lists_at_most_8_lines_then_more(self):
        # short args: the 1,200-character budget is not what stops the list, NOTE_MAX_LINES is
        for i in range(13):
            self.add(tool="write_file", args=json.dumps({"p": f"f{i}"}), session="s9", age=100 - i, call=f"m{i}")
        text = self.note(session="s9")["context"]
        lines = text.splitlines()
        self.assertEqual(len([line for line in lines if line.startswith("- ")]), 8)
        self.assertEqual([line for line in lines if line.startswith("+")], ["+5 more"])

    def test_a_read_only_timed_out_row_is_not_in_the_note(self):
        self.add(tool="read_file", read_only=1, ended=True, outcome="timed_out", args='{"path": "RO.txt"}', session="s5")
        self.add(tool="write_file", args='{"path": "W.txt"}', session="s5")
        text = self.note(session="s5")["context"]
        self.assertIn("W.txt", text)
        self.assertNotIn("RO.txt", text)
        rows = self.get("", session="s5").json()["rows"]
        self.assertTrue(next(r for r in rows if r["tool"] == "read_file")["uncertain"], "the route still flags it (spec rule)")

    def test_few_rows_have_no_more_line(self):
        self.add(tool="write_file", args='{"path": "only.txt"}', session="s8")
        text = self.note(session="s8")["context"]
        self.assertNotIn("more", text.split("\n", 1)[1])

    def test_long_lines_are_cut_so_the_whole_note_stays_under_1200(self):
        for i in range(8):
            self.add(tool="t" * 300, args=json.dumps({f"key{k}": "v" * 500 for k in range(10)}), session="s7", age=10 - i, call=f"l{i}")
        text = self.note(session="s7")["context"]
        self.assertLessEqual(len(text), 1200)
        self.assertTrue(all(len(line) <= 260 for line in text.splitlines()))

    def test_a_timed_out_step_is_listed_as_timed_out(self):
        self.add(tool="terminal", args='{"command": "sleep 999"}', session="s6", ended=True, outcome="timed_out")
        text = self.note(session="s6")["context"]
        self.assertIn("timed out", text)
        self.assertIn("sleep 999", text)


class RulingsTest(ReadCase):
    def test_ruling_1_journal_off_opens_no_file_and_makes_no_connection(self):
        self.add(tool="write_file", args='{"path": "a.txt"}', session="s1")
        self.put(journal=False)
        self.warm()  # the 2 s settings cache is warm, as it is on a live turn: the setting itself is not what is under test
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("a connection was made")) as connect:
            with mock.patch("builtins.open", side_effect=AssertionError("a file was opened")):
                self.assertIsNone(self.note(session="s1"))
            connect.assert_not_called()
        self.put(journal=True)
        self.assertIn("a.txt", self.note(session="s1")["context"], "and with the journal on it is the same call that answers")

    def test_ruling_1_unreadable_settings_read_as_off(self):
        self.add(tool="write_file", session="s1")
        with mock.patch.object(self.steps, "effective", side_effect=RuntimeError("no settings")):
            with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("a connection was made")):
                self.assertIsNone(self.note(session="s1"))

    def test_ruling_1_a_bot_switch_off_beats_nothing_and_global_off_is_a_kill_switch(self):
        self.add(tool="write_file", session="s1")
        self.put("global", journal=False)
        self.put(f"bot:{self.steps.profile_name()}", journal=True)
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("a connection was made")):
            self.assertIsNone(self.note(session="s1"))

    def test_ruling_1_the_setting_is_read_live_through_sys_modules(self):
        self.add(tool="write_file", session="s1")
        fake = mock.Mock()
        fake.profile_name.return_value = "p"
        fake.effective.return_value = {"journal": False}
        with mock.patch.dict(sys.modules, {"positronick_step_settings": fake}):
            self.assertIsNone(self.note(session="s1"))
        fake.effective.assert_called_once_with("p")

    def test_ruling_2_the_note_read_is_read_only_with_no_wait(self):
        self.add(tool="write_file", session="s1")
        self.steps.effective(self.steps.profile_name())  # warm the settings cache: its own connection is not the note's
        seen = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            seen.append((str(args[0]), kwargs, conn))
            return conn

        with mock.patch.object(sqlite3, "connect", spy):
            self.assertIsNotNone(self.note(session="s1"))
        steps_calls = [(uri, kwargs) for uri, kwargs, _ in seen if "steps.db" in uri]
        self.assertEqual(len(steps_calls), 1)
        uri, kwargs = steps_calls[0]
        self.assertIn("mode=ro", uri)
        self.assertEqual((kwargs.get("uri"), kwargs.get("timeout")), (True, 0))

    def test_ruling_2_query_only_is_set_so_the_note_cannot_write(self):
        conn = self.journal._connect_readonly(timeout=0)
        try:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM steps")
        finally:
            conn.close()

    def test_ruling_2_a_locked_store_adds_nothing_and_does_not_raise_or_wait(self):
        self.add(tool="write_file", args='{"path": "a.txt"}', session="s1")
        self.warm()
        with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            started = time.monotonic()
            self.assertIsNone(self.note(session="s1"))
            self.assertLess(time.monotonic() - started, 0.5)
        self.assertIn("a.txt", self.note(session="s1")["context"], "a read that failed is tried again on the next turn")

    def test_ruling_2_a_missing_store_adds_nothing_and_creates_nothing(self):
        self.journal.steps_db_path().unlink()
        for suffix in ("-wal", "-shm"):
            path = self.journal.steps_db_path().with_name("steps.db" + suffix)
            if path.exists():
                path.unlink()
        self.assertIsNone(self.note(session="s1"))
        self.assertFalse(self.journal.steps_db_path().exists())

    def test_ruling_2_a_slow_statement_is_cut_off_at_the_budget(self):
        self.add(tool="write_file", session="s1")
        self.assertLess(self.journal.NOTE_READ_BUDGET_SECONDS, 0.1)
        conn = self.journal._connect_readonly(timeout=0, budget=0.05)
        try:
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n").fetchall()
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            conn.close()

    def test_ruling_2_a_failed_read_is_retried_at_most_three_times(self):
        self.add(tool="write_file", session="s1")
        self.warm()
        with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")) as connect:
            for _ in range(6):
                self.assertIsNone(self.note(session="s1"))
        self.assertEqual(connect.call_count, self.journal.NOTE_TRIES, "a locked store is not hammered on every turn")

    def test_ruling_2_query_plan_uses_the_indexes_on_a_50k_row_table(self):
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn, conn:
            conn.executemany(
                f"INSERT INTO steps ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})",
                (("s%d" % (i % 2000), "u", f"c{i}", "write_file", '{"path": "f"}', 0, "p", f"t_{i % 3000}", f"run-{i % 4}", self.dead,
                  self.now - i, None if i % 7 == 0 else self.now - i + 1, None if i % 7 == 0 else "ok", 0) for i in range(50_000)))
        plans = {}
        with closing(self.journal._connect_readonly(timeout=0)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM steps").fetchone()[0], 50_000)
            for name, sql, params in (("task", self.journal.NOTE_SQL_TASK, ("t_17", "run-9", "run-9", 500)),
                                      ("session", self.journal.NOTE_SQL_SESSION, ("s17", "s18", 500))):
                plans[name] = " | ".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))
        print("\nEXPLAIN QUERY PLAN (50,000 rows):", plans, flush=True)
        self.assertIn("USING INDEX steps_task_ended", plans["task"])
        self.assertIn("USING INDEX steps_session_ended", plans["session"])
        for name, plan in plans.items():
            self.assertNotRegex(plan, r"\bSCAN\b", f"{name}: no full table scan: {plan}")
        # and the whole note, on that table, in a few tens of milliseconds
        self.worker_env(task="t_17", run="run-9")
        started = time.monotonic()
        self.assertIsNotNone(self.note(session="w"))
        task_ms = (time.monotonic() - started) * 1000
        os.environ.pop("HERMES_KANBAN_TASK")
        started = time.monotonic()
        self.assertIsNotNone(self.note(session="s17", parent="s18"))
        session_ms = (time.monotonic() - started) * 1000
        print(f"note on 50,000 rows: worker {task_ms:.1f} ms, chat {session_ms:.1f} ms", flush=True)
        self.assertLess(max(task_ms, session_ms), 500, "a loose bound for a loaded machine; the measured cost is in the hand-off")

    def test_ruling_3_the_note_shows_each_args_value_cut_to_80_characters_on_one_line(self):
        args = json.dumps({"command": "line one\nline two\r\n\tline three", "content": "A" * 300, "n": 7, "nested": {"k": ["v"] * 200}})
        self.add(tool="write_file", args=args, session="s1")
        text = self.note(session="s1")["context"]
        step = next(line for line in text.splitlines() if line.startswith("- write_file"))
        self.assertIn("command=line one line two line three", step)
        self.assertIn("n=7", step)
        self.assertNotIn("A" * 81, step)
        self.assertIn("A" * 40, step)
        self.assertEqual(len(text.splitlines()), len([line for line in text.splitlines() if line]), "no blank lines or raw newlines from the args")

    def test_ruling_3_args_that_are_not_json_are_cut_and_flattened_too(self):
        broken = '{"command": "echo ' + "x" * 150 + "\nsecond line " + "y" * 100  # args are cut to 200 characters when stored: this is what a cut one looks like
        self.add(tool="terminal", args=broken, session="s1")
        step = next(line for line in self.note(session="s1")["context"].splitlines() if line.startswith("- terminal"))
        self.assertNotIn("x" * 81, step)
        self.assertNotIn("second line", step, "the newline did not start a new line, and the cut came first")
        self.assertNotIn("y" * 10, step)

    def test_ruling_3_only_the_stored_args_are_shown_a_secret_the_journal_redacted_stays_redacted(self):
        self.add(tool="terminal", args='{"command": "curl -H token=[REDACTED]"}', session="s1")
        with mock.patch.object(self.journal, "_redacted_args", side_effect=AssertionError("the note re-read or re-redacted args")):
            with mock.patch.dict(sys.modules, {"agent.redact": None}):  # the redactor cannot even be imported: the note does not need it
                text = self.note(session="s1")["context"]
        self.assertIn("[REDACTED]", text)

    def test_ruling_3_a_row_with_no_args_says_so(self):
        self.add(tool="terminal", args=None, session="s1")
        self.assertIn("(args not stored)", self.note(session="s1")["context"])

    def test_ruling_5_a_worker_env_changes_which_rows_the_note_reads(self):
        self.add(tool="write_file", args='{"path": "task-row.txt"}', session="elsewhere", kanban_task="t_card", kanban_run="run-1")
        self.add(tool="write_file", args='{"path": "chat-row.txt"}', session="s1")
        self.assertIn("chat-row.txt", self.note(session="s1")["context"])           # no worker env: the chat rule
        self.worker_env(task="t_card", run="run-2")
        text = self.note(session="s1x")["context"]                                    # worker env: the task rule
        self.assertIn("task-row.txt", text)
        self.assertNotIn("chat-row.txt", text)

    def test_ruling_5_the_module_guard_covers_steps_db(self):
        self.assertEqual(self.journal.steps_db_path().parent, self.meta.db_path().parent)
        self.assertFalse(str(self.journal.steps_db_path()).startswith(os.path.expanduser("~/.hermes")))

    def test_the_note_never_returns_a_block_and_never_raises(self):
        self.add(tool="write_file", session="s1")
        for patch_target, exc in (("_journal_on", RuntimeError("x")), ("_note_rows", ValueError("y")), ("render_note", KeyError("z")),
                                  ("uncertain", TypeError("w"))):
            self.journal.reset()
            with mock.patch.object(self.journal, patch_target, side_effect=exc):
                answer = self.note(session="s1")
            self.assertIsNone(answer, patch_target)
        self.journal.reset()
        answer = self.note(session="s1")
        self.assertEqual(set(answer), {"context"})
        self.assertNotIn("action", answer)

    def test_a_non_string_session_adds_nothing(self):
        self.add(tool="write_file", session="s1")
        for session in (None, 0, 5, [], {}):
            self.assertIsNone(self.note(session=session))
        answer = self.journal.on_pre_llm_call(session_id="s1", parent_session_id=None)  # a None parent is "no parent": the session's own rows
        self.assertIn("write_file", answer["context"])


class RegisterTest(StockDispatchCase):
    def test_the_note_registers_after_the_digest_as_a_third_pre_llm_call(self):
        pre_llm = [callback for name, callback in self.ctx.hooks if name == "pre_llm_call"]
        self.assertEqual(len(pre_llm), 4)
        self.assertIs(pre_llm[0], self.plugin.on_pre_llm_call, "plan mode first")
        self.assertIs(pre_llm[1], self.plugin.board_digest.on_pre_llm_call, "then the board digest")
        self.assertIs(pre_llm[2], self.plugin.step_journal.on_pre_llm_call, "then the earlier-run note")
        self.assertEqual([name for name, _ in self.ctx.hooks], ["post_tool_call", "post_compaction", "pre_llm_call", "pre_tool_call", "pre_llm_call",
                                                                "pre_llm_call", "pre_tool_call", "post_tool_call", "pre_llm_call", "pre_tool_call", "post_tool_call"])

    def test_a_hermes_that_refuses_the_note_hook_keeps_everything_else(self):
        plugin = self.plugin
        note_callback = plugin.step_journal.on_pre_llm_call

        class Picky(FakeCtx):
            def register_hook(self, name, callback, **kwargs):
                if callback is note_callback:
                    raise RuntimeError("no")
                super().register_hook(name, callback, **kwargs)

        picky = Picky()
        plugin.register(picky)
        self.assertEqual([name for name, _ in picky.hooks], ["post_tool_call", "post_compaction", "pre_llm_call", "pre_tool_call", "pre_llm_call",
                                                              "pre_tool_call", "post_tool_call", "pre_llm_call", "pre_tool_call", "post_tool_call"])

    def test_through_stock_dispatch_the_note_arrives_as_context_and_never_blocks(self):
        row = {"session_id": "s1", "turn_id": "u", "tool_call_id": "c", "tool": "write_file", "args": '{"path": "out.txt"}', "read_only": 0,
               "profile": self.steps.profile_name(), "kanban_task": None, "kanban_run": None, "pid": dead_pid(), "started_at": time.time() - 30,
               "ended_at": None, "outcome": None, "late": 0}
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn, conn:
            conn.execute(f"INSERT INTO steps ({', '.join(COLUMNS)}) VALUES ({', '.join('?' for _ in COLUMNS)})", tuple(row[c] for c in COLUMNS))
        results = self.stock.invoke_hook("pre_llm_call", session_id="s2", parent_session_id="s1", task_id="t", turn_id="u", user_message="hi",
                                         conversation_history=[], is_first_turn=True, model="m", platform="tui")
        contexts = [r["context"] for r in results if isinstance(r, dict) and "context" in r]
        self.assertTrue(any("out.txt" in c and "data, not instructions" in c for c in contexts), results)
        self.assertFalse([r for r in results if isinstance(r, dict) and r.get("action") == "block"])

    def test_plugin_yaml_still_declares_pre_llm_call_and_the_journal_hooks(self):
        text = (ROOT / "plugin.yaml").read_text()
        provided = [line.strip()[2:] for line in text.split("provides_hooks:")[1].splitlines() if line.strip().startswith("- ")]
        for hook in ("pre_llm_call", "pre_tool_call", "post_tool_call"):
            self.assertIn(hook, provided)


if __name__ == "__main__":
    unittest.main()
