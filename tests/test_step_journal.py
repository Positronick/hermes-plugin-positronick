"""Conduit CD2: the step journal (``step_journal.py``): one row per tool call in ``steps.db``, written by ``pre_tool_call`` / ``post_tool_call``.

The ruling tests go through STOCK Hermes' own dispatch (``hermes_cli.plugins._dispatch_pre_tool_call_hooks`` and ``invoke_hook``) with the plugin's
real ``register()``, on a throwaway ``PluginManager``: a callback that raised or overran there would block the tool on every profile. The stock
checkout must be on PYTHONPATH (``scripts/run_shuffled.sh`` does that).

Nothing touches a real Hermes home: ``_live_home_guard`` ends the run when the plugin DB (and so ``steps.db``, which sits beside it) would be
under the real ``~/.hermes``, every test makes its own temp ``HERMES_HOME``, and the worker env (``HERMES_KANBAN_*``) is cleared for each test.

Run: HERMES_HOME=<temp> PYTHONPATH=<hermes checkout> <hermes python> -m unittest tests.test_step_journal -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import logging
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from unittest import mock

os.environ.setdefault("POSITRONICK_PROXY", "off")  # register() would otherwise wrap stock functions of this process

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_SESSION_SOURCE",
            "HERMES_CRON_SESSION", "HERMES_PROFILE_NAME", "HERMES_PROFILE")
FAKE_KEY = "sk-ant-api03-ZZZZsecretMIDDLEpart0123456789abcdef"


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def import_plugin_init():
    name = f"positronick_journal_plugin_{time.monotonic_ns()}"
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeCtx:
    def __init__(self):
        self.hooks = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        return None

    def register_system_prompt_section(self, **kwargs):
        pass

    def register_hook(self, name, callback, **kwargs):
        self.hooks.append((name, callback))


class StockCtx(FakeCtx):
    """A context whose hooks land in a real stock ``PluginManager`` (as a loaded plugin's would), so stock's own dispatch runs them."""

    def __init__(self, manager):
        super().__init__()
        from hermes_cli.plugins_context import PluginContext
        from hermes_cli.plugins_manifest import PluginManifest
        self._real = PluginContext(PluginManifest(name="positronick"), manager)

    def register_hook(self, name, callback, **kwargs):
        self.hooks.append((name, callback))
        return self._real.register_hook(name, callback, **kwargs)


class JournalCase(unittest.TestCase):
    """A temp home, the helper modules loaded, the journal switched ON, the schema made. ``self.journal_on = False`` before ``setUp`` finishes is
    not needed: tests that want it off call ``self.put(journal=False)``."""

    switch_on = True

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        for key in ENV_KEYS[1:]:
            os.environ.pop(key, None)
        self.plugin = import_plugin_init()
        self.steps = sys.modules["positronick_step_settings"]
        self.journal = sys.modules["positronick_step_journal"]
        self.plan = sys.modules["positronick_plan_mode"]
        self.meta = sys.modules["positronick_ticket_meta"]
        self.steps.reset_cache()
        self.journal.reset()
        path = self.journal.steps_db_path()
        self.assertTrue(str(path).startswith((self.home, os.path.realpath(self.home))), f"steps.db would be at {path}")
        self.assertFalse(str(path).startswith(os.path.expanduser("~/.hermes")), str(path))
        if self.switch_on:
            self.put(journal=True)
        self.journal.init_db()

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.steps.reset_cache()
        self.journal.reset()
        shutil.rmtree(self.home, ignore_errors=True)

    # -- fixtures
    def put(self, scope="global", **updates):
        self.steps.put_settings(scope, updates)
        self.steps.reset_cache()

    def rows(self):
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("SELECT * FROM steps ORDER BY id")]

    def pre(self, tool="terminal", args=None, session="s1", call="c1", turn="u1", **extra):
        return self.journal.on_pre_tool_call(tool_name=tool, args={"command": "ls"} if args is None else args, task_id="t", session_id=session,
                                             tool_call_id=call, turn_id=turn, api_request_id="a", middleware_trace=[], conversation_id=session,
                                             **extra)

    def post(self, tool="terminal", session="s1", call="c1", status="ok", **extra):
        return self.journal.on_post_tool_call(tool_name=tool, args={}, result="OUTPUT-NEVER-STORED", task_id="t", session_id=session,
                                              tool_call_id=call, turn_id="u1", api_request_id="a", duration_ms=5, status=status,
                                              error_type=None, error_message=None, middleware_trace=[], conversation_id=session, **extra)

    def lock_db(self):
        """Another connection that holds the write lock (BEGIN EXCLUSIVE) until the returned function is called."""
        conn = sqlite3.connect(self.journal.steps_db_path(), timeout=1.0, isolation_level=None)
        conn.execute("BEGIN EXCLUSIVE")

        def release():
            conn.execute("ROLLBACK")
            conn.close()
        return release


class StockDispatchCase(JournalCase):
    """The plugin registered through its real ``register()`` into a throwaway stock manager, called through stock's dispatch."""

    def setUp(self):
        super().setUp()
        from hermes_cli import plugins as stock
        self.stock = stock
        self.manager = stock.PluginManager()
        self.manager._discovered = True
        self.ctx = StockCtx(self.manager)
        self.plugin.register(self.ctx)
        self._saved_manager = stock._plugin_manager
        stock._plugin_manager = self.manager
        self.addCleanup(self._unregister)

    def _unregister(self):
        self.stock._plugin_manager = self._saved_manager
        with self.stock._plugin_managers_lock:
            for key in [k for k, v in self.stock._plugin_managers_by_home.items() if v is self.manager]:
                del self.stock._plugin_managers_by_home[key]

    def dispatch_pre(self, tool="terminal", args=None, session="s1", call="c1", turn="u1"):
        return self.stock._dispatch_pre_tool_call_hooks(tool, {"command": "ls"} if args is None else args, task_id="t", session_id=session,
                                                        tool_call_id=call, turn_id=turn, api_request_id="a", conversation_id=session)

    def dispatch_post(self, tool="terminal", session="s1", call="c1", status="ok"):
        return self.stock.invoke_hook("post_tool_call", tool_name=tool, args={}, result="OUTPUT-NEVER-STORED", task_id="t", session_id=session,
                                      tool_call_id=call, turn_id="u1", api_request_id="a", duration_ms=5, status=status, error_type=None,
                                      error_message=None, middleware_trace=[], conversation_id=session)


class LocationAndSchemaTest(JournalCase):
    def test_steps_db_beside_plugin_db(self):
        self.assertEqual(self.journal.steps_db_path(), self.meta.db_path().parent / "steps.db")
        self.assertTrue(self.journal.steps_db_path().exists())

    def test_schema_user_version_columns_and_indexes(self):
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            columns = [row[1] for row in conn.execute("PRAGMA table_info(steps)")]
            indexes = {tuple(r[2] for r in conn.execute(f"PRAGMA index_info({row[1]})")) for row in conn.execute("PRAGMA index_list(steps)")}
        self.assertEqual(columns, ["id", "session_id", "turn_id", "tool_call_id", "tool", "args", "read_only", "profile", "kanban_task",
                                   "kanban_run", "pid", "started_at", "ended_at", "outcome", "late"])
        self.assertEqual(indexes, {("session_id", "ended_at"), ("kanban_task", "ended_at")})

    def test_init_db_twice_keeps_rows(self):
        self.pre()
        self.journal.init_db()
        self.assertEqual(len(self.rows()), 1)

    def test_every_connection_has_20ms_busy_timeout_wal_and_normal_sync(self):
        self.steps.effective(self.steps.profile_name())  # warm the settings cache: its own read-only connection (0.25 s) is not the journal's
        seen = []
        real_connect = sqlite3.connect

        def spy(*args, **kwargs):
            seen.append((str(args[0]), kwargs))
            return real_connect(*args, **kwargs)

        with mock.patch.object(sqlite3, "connect", spy):
            self.pre()
            self.post()
            conn = self.journal._connect()
        try:
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 20)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL
        finally:
            conn.close()
        self.assertEqual(len(seen), 3, seen)  # pre, post and the direct call: one connection each
        for target, kwargs in seen:
            self.assertIn("steps.db", target)
            self.assertEqual(kwargs.get("timeout"), 0.02, (target, kwargs))

    def test_hot_path_never_creates_the_file(self):
        self.journal.steps_db_path().unlink()
        for suffix in ("-wal", "-shm"):
            pathlib.Path(str(self.journal.steps_db_path()) + suffix).unlink(missing_ok=True)
        self.assertIsNone(self.pre())
        self.assertFalse(self.journal.steps_db_path().exists())
        self.assertEqual(len(self.journal.unjournaled), 1)  # the missing table is an ordinary write failure


class PairingTest(JournalCase):
    def test_pre_then_post_closes_by_tool_call_id(self):
        self.assertIsNone(self.pre(call="c1"))
        self.assertIsNone(self.pre(call="c2", args={"command": "pwd"}))
        before = self.rows()
        self.assertEqual([r["tool_call_id"] for r in before], ["c1", "c2"])
        self.assertTrue(all(r["ended_at"] is None and r["outcome"] is None and r["late"] == 0 for r in before))
        self.assertIsNone(self.post(call="c2", status="error"))
        rows = {r["tool_call_id"]: r for r in self.rows()}
        self.assertIsNone(rows["c1"]["ended_at"])
        self.assertIsNotNone(rows["c2"]["ended_at"])
        self.assertEqual(rows["c2"]["outcome"], "error")
        self.assertGreaterEqual(rows["c2"]["ended_at"], rows["c2"]["started_at"])
        self.assertEqual((rows["c2"]["session_id"], rows["c2"]["turn_id"], rows["c2"]["tool"], rows["c2"]["pid"]), ("s1", "u1", "terminal", os.getpid()))
        self.assertEqual(rows["c2"]["read_only"], 0)
        self.assertEqual(rows["c2"]["late"], 0)
        self.assertEqual(json.loads(rows["c2"]["args"]), {"command": "pwd"})

    def test_a_row_is_closed_once(self):
        self.pre()
        self.post(status="ok")
        first = self.rows()[0]["ended_at"]
        self.post(status="error")
        again = self.rows()[0]
        self.assertEqual((again["ended_at"], again["outcome"]), (first, "ok"))

    def test_no_tool_call_id_closes_the_oldest_open_row_of_the_same_session_and_tool(self):
        self.pre(call="", tool="terminal")
        self.pre(call="", tool="terminal")
        self.pre(call="", tool="read_file")
        self.pre(call="", tool="terminal", session="s2")
        self.post(call="", tool="terminal")
        ended = [(r["id"], r["session_id"], r["tool"]) for r in self.rows() if r["ended_at"] is not None]
        self.assertEqual(ended, [(1, "s1", "terminal")])
        self.post(call="", tool="terminal")
        self.assertEqual(sorted(r["id"] for r in self.rows() if r["ended_at"] is not None), [1, 2])

    def test_a_post_whose_id_matches_no_open_row_closes_nothing(self):
        """QA's probe2: pre c2 (still running), then a post for c1 whose row was never written. c2 must stay open: a wrong "ended" on a
        running write would hide a half-done step from the reader of the journal."""
        self.pre(call="c2")
        self.post(call="c1")
        row = self.rows()[0]
        self.assertEqual(row["tool_call_id"], "c2")
        self.assertIsNone(row["ended_at"])
        self.assertIsNone(row["outcome"])
        self.post(call="c2", status="ok")
        self.assertIsNotNone(self.rows()[0]["ended_at"])

    def test_a_post_with_an_unknown_id_does_not_take_an_idless_unjournaled_step(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.pre(call="")
        self.assertEqual(len(self.journal.unjournaled), 1)
        self.post(call="other-id")
        self.assertEqual(len(self.journal.unjournaled), 1)
        self.assertEqual(self.rows(), [])

    def test_post_without_a_row_writes_nothing(self):
        self.post(call="never-seen")
        self.assertEqual(self.rows(), [])

    def test_read_only_follows_plan_mode_allowlist(self):
        for tool in sorted(self.plan.ALLOWED_TOOLS):
            self.assertTrue(self.journal.is_read_only(tool), tool)
        for tool in ("terminal", "write_file", "patch", "tool_call", "", "kanban_create"):
            self.assertFalse(self.journal.is_read_only(tool), tool)
        self.assertFalse(self.journal.is_read_only(None))
        self.pre(tool="read_file", call="r")
        self.pre(tool="terminal", call="w")
        self.assertEqual({r["tool"]: r["read_only"] for r in self.rows()}, {"read_file": 1, "terminal": 0})

    def test_worker_env_lands_in_the_row_and_the_profile_name(self):
        os.environ.update({"HERMES_KANBAN_TASK": "t_abc", "HERMES_KANBAN_RUN_ID": "77", "HERMES_PROFILE_NAME": "scout"})
        self.pre()
        row = self.rows()[0]
        self.assertEqual((row["kanban_task"], row["kanban_run"], row["profile"]), ("t_abc", "77", "scout"))

    def test_chat_row_has_no_kanban_ids(self):
        self.pre()
        row = self.rows()[0]
        self.assertEqual((row["kanban_task"], row["kanban_run"]), (None, None))

    def test_tool_output_is_never_stored(self):
        self.pre()
        self.post()
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            dump = "\n".join(conn.iterdump())
        self.assertNotIn("OUTPUT-NEVER-STORED", dump)

    def test_odd_inputs_do_not_raise(self):
        for tool, session, call, turn in (("", "", "", ""), (None, None, None, None), (5, 6, 7, 8)):
            self.assertIsNone(self.journal.on_pre_tool_call(tool_name=tool, args=None, session_id=session, tool_call_id=call, turn_id=turn))
            self.assertIsNone(self.journal.on_post_tool_call(tool_name=tool, session_id=session, tool_call_id=call, status=None))
        self.assertIsNone(self.journal.on_pre_tool_call())
        self.assertIsNone(self.journal.on_post_tool_call())
        self.assertIsNone(self.journal.on_pre_tool_call(tool_name="terminal", args=object(), session_id="s", tool_call_id="x"))


class OffByDefaultTest(JournalCase):
    switch_on = False

    def test_journal_off_writes_nothing(self):
        # No row was ever set: the default is journal OFF.
        self.assertIs(self.steps.effective("default")["journal"], False)
        self.assertIsNone(self.pre())
        self.assertIsNone(self.post())
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.journal.unjournaled), 0)

    def test_journal_off_does_not_call_sqlite_connect_at_all(self):
        self.steps.effective(self.steps.profile_name())  # warm the 2 s settings cache: the hook's settings read is then a dict lookup
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("sqlite3.connect called with the journal off")) as connect:
            self.assertIsNone(self.pre())
            self.assertIsNone(self.post())
        self.assertEqual(connect.call_count, 0)

    def test_journal_off_opens_no_file(self):
        self.steps.effective(self.steps.profile_name())
        with mock.patch("builtins.open", side_effect=AssertionError("open() called with the journal off")), \
                mock.patch.object(sqlite3, "connect", side_effect=AssertionError("connect")):
            self.assertIsNone(self.pre())
            self.assertIsNone(self.post())

    def test_global_false_beats_a_bot_row_that_says_true(self):
        os.environ["HERMES_PROFILE_NAME"] = "scout"
        self.put("global", journal=False)
        self.put("bot:scout", journal=True)
        self.assertIsNone(self.pre())
        self.assertEqual(self.rows(), [])

    def test_a_bot_row_can_switch_it_on(self):
        os.environ["HERMES_PROFILE_NAME"] = "scout"
        self.put("bot:scout", journal=True)
        self.pre()
        self.assertEqual(len(self.rows()), 1)
        os.environ["HERMES_PROFILE_NAME"] = "other"
        self.pre(call="c2")
        self.assertEqual(len(self.rows()), 1)  # another bot has no row: default off

    def test_unreadable_settings_mean_off(self):
        self.put("global", journal=True)
        with mock.patch.object(self.steps, "_read_rows", side_effect=sqlite3.OperationalError("database is locked")):
            self.steps.reset_cache()
            self.assertIsNone(self.pre())
        self.assertEqual(self.rows(), [])

    def test_settings_are_read_live_through_sys_modules(self):
        """A helper reload replaces ``positronick_step_settings`` in sys.modules; the journal must follow it, not keep the one it imported."""
        stub = types.SimpleNamespace(profile_name=lambda: "x", effective=lambda profile=None: {"journal": True})
        with mock.patch.dict(sys.modules, {"positronick_step_settings": stub}):
            self.pre()
        self.assertEqual(len(self.rows()), 1)
        stub_off = types.SimpleNamespace(profile_name=lambda: "x", effective=lambda profile=None: {"journal": False})
        with mock.patch.dict(sys.modules, {"positronick_step_settings": stub_off}):
            self.pre(call="c2")
        self.assertEqual(len(self.rows()), 1)

    def test_a_truthy_non_bool_does_not_switch_it_on(self):
        stub = types.SimpleNamespace(profile_name=lambda: "x", effective=lambda profile=None: {"journal": "yes"})
        with mock.patch.dict(sys.modules, {"positronick_step_settings": stub}):
            self.pre()
        self.assertEqual(self.rows(), [])


class RedactionTest(JournalCase):
    def test_args_redacted_or_null(self):
        args = {"command": f"curl -H 'x-api-key: {FAKE_KEY}' https://example.com", "password": "hunter2hunter2xyz", "note": "kept"}
        self.pre(args=args)
        stored = self.rows()[0]["args"]
        self.assertIsNotNone(stored)
        self.assertNotIn(FAKE_KEY, stored)
        self.assertNotIn("ZZZZsecretMIDDLEpart", stored)
        self.assertNotIn("hunter2", stored)
        self.assertIn("kept", stored)

    def test_args_cut_to_200_characters(self):
        self.pre(args={"text": "x" * 5000})
        stored = self.rows()[0]["args"]
        self.assertEqual(len(stored), 200)

    def test_a_secret_after_the_cut_is_redacted_before_the_cut_not_after(self):
        """Redaction runs before the cut. A ``password`` value that starts before character 200 and ends after it has no closing quote
        in a cut-first text, so stock's pair pattern misses it (a cut sk-ant prefix is masked either way: it pinned nothing).
        About 160 characters of padding put the value across character 200; the pad widths 150-199 cover every offset. The value is
        short on purpose: stock keeps six characters of a long token (``Zq9kLm...k4mW``), a short one becomes ``***``."""
        for pad in range(150, 200):
            with self.subTest(pad=pad):
                self.journal.reset()
                self.pre(call=f"c{pad}", args={"pad": "p" * pad, "password": "Zq9kLmX7pRt2"})
        rows = self.rows()
        self.assertEqual(len(rows), 50)
        for row in rows:
            stored = row["args"]
            self.assertLessEqual(len(stored), 200)
            # no prefix of the value longer than 3 characters is stored
            self.assertNotIn("Zq9", stored, stored)

    def test_a_yaml_password_on_line_two_is_redacted(self):
        """json.dumps makes a newline the two characters backslash-n; stock's ``^password: x`` pass needs a real line start."""
        content = "db:\n  password: Zx81kq0pLmN3vB7c\n  api_secret: Qw9eR7tYuI5oP3aS\n"
        self.pre(args={"path": "config.yaml", "content": content})
        stored = self.rows()[0]["args"]
        self.assertIsNotNone(stored)
        self.assertNotIn("Zx81kq0pLmN3vB7c", stored)
        self.assertNotIn("Qw9eR7tYuI5oP3aS", stored)

    def test_a_yaml_password_nested_in_a_list_is_redacted(self):
        self.pre(args={"files": [{"content": "a: 1\npassword: Zx81kq0pLmN3vB7c"}]})
        stored = self.rows()[0]["args"]
        self.assertIsNotNone(stored)
        self.assertNotIn("Zx81kq0pLmN3vB7c", stored)

    def test_a_partial_private_key_with_no_end_line_is_redacted(self):
        body = "MHcCAQEEIKmN3pQ7rS9tU1vW5xY8zA2bC4dE6fG0hJ"
        self.pre(args={"command": f"printf '-----BEGIN EC PRIVATE KEY-----\n{body}\n' > part1"})
        stored = self.rows()[0]["args"]
        self.assertIsNotNone(stored)
        self.assertNotIn(body, stored)
        self.assertNotIn(body[:20], stored)

    def test_redactor_import_failure_stores_null_args(self):
        with mock.patch.dict(sys.modules, {"agent.redact": None}):  # `from agent.redact import ...` raises ImportError
            self.assertIsNone(self.pre(args={"command": f"echo {FAKE_KEY}", "password": "hunter2hunter2xyz"}))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["args"])
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            self.assertNotIn("hunter2", "\n".join(conn.iterdump()))

    def test_redactor_that_raises_stores_null_args(self):
        fake = types.SimpleNamespace(redact_sensitive_text=mock.Mock(side_effect=RuntimeError("boom")))
        with mock.patch.dict(sys.modules, {"agent.redact": fake}):
            self.pre(args={"command": "x"})
        self.assertIsNone(self.rows()[0]["args"])

    def test_redaction_is_forced_even_with_redact_secrets_off(self):
        """A string leaf is redacted with force=True: stock's own switch (``redact_secrets`` off) must not let a secret through."""
        import agent.redact as stock
        with mock.patch.object(stock, "_REDACT_ENABLED", False, create=True):
            self.pre(args={"c": "a: 1\npassword: Zx81kq0pLmN3vB7c"})
        stored = self.rows()[0]["args"]
        self.assertIsNotNone(stored)
        self.assertNotIn("Zx81kq0pLmN3vB7c", stored)

    def test_redaction_is_forced(self):
        calls = []

        def spy(text, **kwargs):
            calls.append(kwargs)
            return text
        with mock.patch.dict(sys.modules, {"agent.redact": types.SimpleNamespace(redact_sensitive_text=spy)}):
            self.pre(args={"a": 1, "c": "a: 1\npassword: x"})
        self.assertTrue(calls)
        self.assertTrue(all(call == {"force": True} for call in calls), calls)  # the leaf passes and the whole-text pass, all forced

    def test_a_leaf_the_redactor_raises_on_stores_null_args_for_that_row_only(self):
        from agent.redact import redact_sensitive_text as real

        def picky(text, **kwargs):
            if "BOOM" in text:
                raise RuntimeError("redactor choked")
            return real(text, **kwargs)
        with mock.patch.dict(sys.modules, {"agent.redact": types.SimpleNamespace(redact_sensitive_text=picky)}):
            self.pre(call="c1", args={"a": "fine", "b": ["x", {"deep": "BOOM"}]})
            self.pre(call="c2", args={"a": "fine"})
        rows = {r["tool_call_id"]: r for r in self.rows()}
        self.assertIsNone(rows["c1"]["args"])
        self.assertIsNotNone(rows["c2"]["args"])

    def test_unserialisable_args_do_not_lose_the_row(self):
        self.pre(args={"obj": object()})
        self.assertEqual(len(self.rows()), 1)

    def test_args_over_8000_json_characters_store_null(self):
        self.assertEqual(self.journal.REDACT_INPUT_MAX, 8_000)
        overhead = len(json.dumps({"b": ""}, sort_keys=True))
        self.pre(call="c-over", args={"b": "y" * (8_001 - overhead)})
        self.pre(call="c-under", args={"b": "y" * (7_990 - overhead)})
        rows = {r["tool_call_id"]: r for r in self.rows()}
        self.assertEqual(len(json.dumps({"b": "y" * (8_001 - overhead)}, sort_keys=True)), 8_001)
        self.assertIsNone(rows["c-over"]["args"])
        self.assertEqual(len(rows["c-under"]["args"]), 200)
        self.assertEqual(len(rows["c-over"]["tool"]), len("terminal"))  # the row is still written

    def test_an_8kb_secret_bearing_write_costs_under_30ms_cpu(self):
        """Loose on purpose: guards against a return to a 50 KB cap, where this shape cost 80-160 ms CPU."""
        lines = ["export API_KEY=Zx81kq0pLmN3vB7c", "password: Qw9eR7tYuI5oP3aS", "curl https://a:hunter2pw@example.com/x"]
        content = ""
        while len(content) < 7_500:
            content += "\n".join(lines) + "\n"
        args = {"path": ".env", "content": content}
        self.assertLessEqual(len(json.dumps(args, sort_keys=True)), self.journal.REDACT_INPUT_MAX)
        self.assertIsNotNone(self.journal._redacted_args(args))  # inside the cap: really redacted, not skipped
        samples = []
        for _ in range(5):
            t0 = time.process_time()
            self.journal._redacted_args(args)
            samples.append(time.process_time() - t0)
        samples.sort()
        self.assertLess(samples[2], 0.030, samples)

    def test_a_huge_args_blob_is_not_redacted_and_stores_null(self):
        spy = mock.Mock(side_effect=AssertionError("redactor ran on a huge input"))
        with mock.patch.dict(sys.modules, {"agent.redact": types.SimpleNamespace(redact_sensitive_text=spy)}):
            self.pre(args={"blob": "y" * (self.journal.REDACT_INPUT_MAX + 1)})
        self.assertIsNone(self.rows()[0]["args"])
        spy.assert_not_called()


class FailurePathTest(JournalCase):
    def test_a_failed_insert_goes_to_unjournaled_and_post_writes_it_late(self):
        release = self.lock_db()
        try:
            self.assertIsNone(self.pre(call="c1", args={"command": "make"}))
            self.assertEqual(list(self.journal.unjournaled), ["c1"])
        finally:
            release()
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.post(call="c1", status="ok"))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["tool_call_id"], rows[0]["late"], rows[0]["outcome"]), ("c1", 1, "ok"))
        self.assertIsNotNone(rows[0]["ended_at"])
        self.assertLessEqual(rows[0]["started_at"], rows[0]["ended_at"])
        self.assertEqual(json.loads(rows[0]["args"]), {"command": "make"})
        self.assertEqual(len(self.journal.unjournaled), 0)

    def test_unjournaled_step_written_late_on_post(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.pre(call="c9", tool="write_file")
        self.assertEqual(list(self.journal.unjournaled), ["c9"])
        self.post(call="c9", tool="write_file", status="error")
        row = self.rows()[0]
        self.assertEqual((row["tool"], row["late"], row["outcome"], row["read_only"]), ("write_file", 1, "error", 0))
        self.assertEqual(len(self.journal.unjournaled), 0)

    def test_late_write_that_fails_too_is_dropped_with_a_warning_and_never_raises(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.pre(call="c1")
            with self.assertLogs("positronick.step_journal", level="WARNING") as logs:
                self.assertIsNone(self.post(call="c1"))
        self.assertTrue(any("dropped" in line for line in logs.output), logs.output)
        self.assertEqual(len(self.journal.unjournaled), 0)
        self.assertEqual(self.rows(), [])

    def test_a_step_without_tool_call_id_is_kept_and_paired_by_session_and_tool(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("locked")):
            self.pre(call="", tool="terminal")
            self.pre(call="", tool="terminal")
        self.assertEqual(len(self.journal.unjournaled), 2)
        self.post(call="", tool="terminal")
        self.assertEqual(len(self.journal.unjournaled), 1)
        self.assertEqual([(r["late"], r["tool"]) for r in self.rows()], [(1, "terminal")])

    def test_unjournaled_holds_at_most_1000_and_drops_the_oldest(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("locked")):
            for i in range(1005):
                self.pre(call=f"c{i}")
        self.assertEqual(len(self.journal.unjournaled), 1000)
        keys = list(self.journal.unjournaled)
        self.assertEqual((keys[0], keys[-1]), ("c5", "c1004"))

    def test_the_failure_is_warned_once_per_process_not_per_call(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs("positronick.step_journal", level="DEBUG") as logs:
                for i in range(5):
                    self.pre(call=f"c{i}")
        warnings = [r for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)

    def test_missing_table_is_a_write_failure_not_a_raise(self):
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            conn.execute("DROP TABLE steps")
            conn.commit()
        self.assertIsNone(self.pre(call="c1"))
        self.assertIsNone(self.post(call="c1"))
        self.assertEqual(len(self.journal.unjournaled), 0)  # taken by the post hook, whose late write failed too

    def test_callback_body_that_raises_returns_none(self):
        for target in ("_journal_on", "_redacted_args", "_remember", "is_read_only"):
            with mock.patch.object(self.journal, target, side_effect=RuntimeError("boom")):
                self.assertIsNone(self.pre(call=target), target)
                self.assertIsNone(self.post(call=target), target)

    def test_a_bug_in_the_failure_handler_still_returns_none(self):
        with mock.patch.object(self.journal, "_write_row", side_effect=RuntimeError("write")), \
                mock.patch.object(self.journal, "_remember", side_effect=RuntimeError("remember")), \
                mock.patch.object(self.journal, "_warn_once", side_effect=RuntimeError("warn")):
            self.assertIsNone(self.pre())
            self.assertIsNone(self.post())

    def test_keyboard_interrupt_is_not_swallowed(self):
        with mock.patch.object(self.journal, "_journal_on", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.pre()


class StockDispatchTest(StockDispatchCase):
    def test_hooks_are_registered_after_plan_mode_and_delivery_watch(self):
        pre_callbacks = [cb for name, cb in self.ctx.hooks if name == "pre_tool_call"]
        post_callbacks = [cb for name, cb in self.ctx.hooks if name == "post_tool_call"]
        self.assertEqual(pre_callbacks, [self.plugin.on_pre_tool_call, self.journal.on_pre_tool_call, self.plugin.step_cap.on_pre_tool_call])  # plan mode's first, the journal's second, the cap's last
        self.assertEqual(post_callbacks, [self.plugin.delivery_watch.on_post_tool_call, self.journal.on_post_tool_call, self.plugin.step_cap.on_post_tool_call])

    def test_register_creates_the_schema_and_prunes(self):
        self.journal.steps_db_path().unlink()
        for suffix in ("-wal", "-shm"):
            pathlib.Path(str(self.journal.steps_db_path()) + suffix).unlink(missing_ok=True)
        self.journal.init_db()
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            conn.execute("INSERT INTO steps (tool, started_at) VALUES ('old', ?)", (time.time() - 8 * 86400,))
            conn.execute("INSERT INTO steps (tool, started_at) VALUES ('new', ?)", (time.time(),))
            conn.commit()
        self.plugin.register(FakeCtx())
        self.assertEqual([r["tool"] for r in self.rows()], ["new"])

    def test_register_survives_a_broken_journal_schema_and_still_registers_the_hooks(self):
        ctx = FakeCtx()
        with mock.patch.object(self.journal, "init_db", side_effect=OSError("read-only file system")):
            self.plugin.register(ctx)
        self.assertEqual([n for n, _ in ctx.hooks].count("pre_tool_call"), 3)  # plan mode's, the journal's, the cap's
        self.assertEqual([n for n, _ in ctx.hooks].count("post_tool_call"), 3)

    def test_register_survives_a_hermes_that_refuses_the_journal_hooks(self):
        class Refusing(FakeCtx):
            def register_hook(self, name, callback, **kwargs):
                if callback in (self.journal.on_pre_tool_call, self.journal.on_post_tool_call):
                    raise RuntimeError("no such hook")
                super().register_hook(name, callback, **kwargs)
        ctx = Refusing()
        ctx.journal = self.journal
        self.plugin.register(ctx)
        self.assertEqual([n for n, _ in ctx.hooks].count("pre_tool_call"), 2)  # plan mode's and the cap's stay

    def test_pre_then_post_through_stock_dispatch_closes_the_row(self):
        self.assertEqual(self.dispatch_pre(call="c1"), (None, None))
        self.assertEqual(len(self.rows()), 1)
        self.dispatch_post(call="c1", status="ok")
        row = self.rows()[0]
        self.assertEqual((row["tool_call_id"], row["outcome"]), ("c1", "ok"))
        self.assertIsNotNone(row["ended_at"])

    def test_plan_mode_block_closes_row_as_blocked(self):
        self.plan.set_mode("s1", True)
        message, _modified = self.dispatch_pre(tool="terminal", call="c1")
        self.assertEqual(message, self.plan.BLOCKED_MESSAGE.format(tool="terminal"))
        self.assertEqual(len(self.rows()), 1)  # the journal's own pre callback still ran: stock calls every callback, then picks the block
        self.dispatch_post(tool="terminal", call="c1", status="blocked")  # stock still fires post_tool_call for a blocked call
        row = self.rows()[0]
        self.assertEqual((row["outcome"], row["read_only"]), ("blocked", 0))
        self.assertIsNotNone(row["ended_at"])

    def test_journal_raises_and_db_locked_tool_still_runs(self):
        """Ruling 1 / spec ruling 3: the DB is held by BEGIN EXCLUSIVE in another connection AND the insert raises. Through stock's dispatch the
        tool is not blocked, the call takes under a second and the step is kept in ``unjournaled``."""
        release = self.lock_db()
        try:
            with mock.patch.object(self.journal, "_insert", side_effect=sqlite3.OperationalError("boom: insert patched to raise")):
                started = time.monotonic()
                message, modified = self.dispatch_pre(tool="terminal", call="c-locked")
                elapsed = time.monotonic() - started
        finally:
            release()
        sys.stderr.write(f"\n[ruling-3] block message={message!r} elapsed={elapsed:.3f}s unjournaled={list(self.journal.unjournaled)}\n")
        self.assertIsNone(message)
        self.assertIsNone(modified)
        self.assertLess(elapsed, 1.0)
        self.assertIn("c-locked", self.journal.unjournaled)

    def test_locked_database_alone_is_bounded_by_the_busy_wait_not_a_block(self):
        release = self.lock_db()
        try:
            started = time.monotonic()
            message, _modified = self.dispatch_pre(tool="terminal", call="c-locked")
            elapsed = time.monotonic() - started
        finally:
            release()
        sys.stderr.write(f"\n[locked, insert not patched] block message={message!r} elapsed={elapsed:.3f}s\n")
        self.assertIsNone(message)
        self.assertLess(elapsed, 1.0)
        self.assertIn("c-locked", self.journal.unjournaled)

    def test_a_journal_that_raises_inside_the_callback_is_not_a_block_on_stock(self):
        """Even when everything the callback calls raises, stock sees None: its fail-closed path (a raise blocks the tool) is never reached."""
        with mock.patch.object(self.journal, "_journal_on", side_effect=RuntimeError("settings exploded")):
            self.assertEqual(self.dispatch_pre(), (None, None))
        with mock.patch.object(self.journal, "_connect", side_effect=RuntimeError("connect exploded")), \
                mock.patch.object(self.journal, "_remember", side_effect=RuntimeError("remember exploded")):
            self.assertEqual(self.dispatch_pre(call="c2"), (None, None))

    def test_plan_mode_veto_still_arrives_when_the_journal_raises(self):
        self.plan.set_mode("s1", True)
        with mock.patch.object(self.journal, "_journal_on", side_effect=RuntimeError("journal exploded")):
            message, _modified = self.dispatch_pre(tool="write_file", call="c1")
        self.assertEqual(message, self.plan.BLOCKED_MESSAGE.format(tool="write_file"))
        release = self.lock_db()
        try:
            with mock.patch.object(self.journal, "_insert", side_effect=RuntimeError("insert exploded")):
                message, _modified = self.dispatch_pre(tool="write_file", call="c2")
        finally:
            release()
        self.assertEqual(message, self.plan.BLOCKED_MESSAGE.format(tool="write_file"))

    def test_read_only_tool_in_plan_mode_is_journaled_and_not_blocked(self):
        self.plan.set_mode("s1", True)
        self.assertEqual(self.dispatch_pre(tool="read_file", call="c1"), (None, None))
        self.assertEqual([(r["tool"], r["read_only"]) for r in self.rows()], [("read_file", 1)])

    def test_post_hook_never_raises_into_stock(self):
        with mock.patch.object(self.journal, "_connect", side_effect=RuntimeError("boom")):
            self.dispatch_post(call="nothing")  # a raise would be reported by stock; this returns normally


class PruneTest(JournalCase):
    def insert(self, rows):
        with closing(sqlite3.connect(self.journal.steps_db_path())) as conn:
            conn.executemany("INSERT INTO steps (session_id, tool, started_at) VALUES (?, ?, ?)", rows)
            conn.commit()

    def test_prune_7_days_and_50k_cap(self):
        now = time.time()
        old = [("s", "old", now - 7 * 86400 - 60)] * 5
        fresh = [("s", f"t{i}", now - 100) for i in range(50_000 + 7)]
        self.insert(old + fresh)
        self.assertEqual(len(self.rows()), 50_012)
        deleted = self.journal.prune(now=now)
        rows = self.rows()
        self.assertEqual(deleted, 5 + 7)
        self.assertEqual(len(rows), 50_000)
        self.assertNotIn("old", {r["tool"] for r in rows})
        # the cap deletes the OLDEST rows (lowest ids) first: the 7 oldest "fresh" rows are gone, the newest is kept
        self.assertEqual((rows[0]["tool"], rows[-1]["tool"]), ("t7", f"t{50_000 + 6}"))

    def test_prune_keeps_exactly_the_cap_and_a_row_just_under_7_days(self):
        now = time.time()
        self.insert([("s", "edge", now - 7 * 86400 + 60)] + [("s", "x", now)] * 49_999)
        self.assertEqual(self.journal.prune(now=now), 0)
        self.assertEqual(len(self.rows()), 50_000)

    def test_prune_on_an_empty_table(self):
        self.assertEqual(self.journal.prune(), 0)

    def test_prune_raises_on_a_missing_file_so_register_can_catch_it(self):
        self.journal.steps_db_path().unlink()
        with self.assertRaises(sqlite3.Error):
            self.journal.prune()


class ThreadTest(JournalCase):
    def test_calls_from_many_threads_each_write_their_own_row(self):
        errors = []

        def work(i):
            try:
                self.assertIsNone(self.pre(call=f"c{i}", session=f"s{i % 3}"))
                self.assertIsNone(self.post(call=f"c{i}", session=f"s{i % 3}"))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=work, args=(i,)) for i in range(12)]
        # Thread safety, not contention: the journal is best effort and drops a step it cannot write within BUSY_SECONDS (spec §3), so a
        # loaded machine would lose rows here for the designed reason. A long busy wait keeps every call's own row. The settings read is
        # read-only with no busy wait either (CD0b), so 12 cold reads could report journal off (CD0b; CD0c's retry makes it rare); the same
        # long wait there keeps the switch readable while these threads run.
        with mock.patch.object(self.journal, "BUSY_SECONDS", 2.0), \
                mock.patch.object(self.steps, "_READ_TIMEOUT_SECONDS", 2.0):
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        rows = self.rows()
        self.assertEqual(len(rows), 12)
        self.assertTrue(all(r["ended_at"] is not None for r in rows))
        self.assertEqual(len(self.journal.unjournaled), 0)
        # no cross-talk: each row keeps the call id it was written with, on that call's own session
        self.assertEqual({r["tool_call_id"]: r["session_id"] for r in rows}, {f"c{i}": f"s{i % 3}" for i in range(12)})


class NoDriveByTest(unittest.TestCase):
    def test_manifest_declares_both_hooks(self):
        text = (ROOT / "plugin.yaml").read_text()
        provided = [line.strip()[2:] for line in text.split("provides_hooks:")[1].splitlines() if line.strip().startswith("- ")]
        self.assertIn("pre_tool_call", provided)
        self.assertIn("post_tool_call", provided)

    def test_helper_modules_lists_the_journal_after_the_modules_it_reuses(self):
        plugin = import_plugin_init()
        names = [name for name, _file in plugin.HELPER_MODULES]
        self.assertIn(("positronick_step_journal", "step_journal.py"), plugin.HELPER_MODULES)
        for dependency in ("positronick_ticket_meta", "positronick_plan_mode", "positronick_step_settings"):
            self.assertLess(names.index(dependency), names.index("positronick_step_journal"))


if __name__ == "__main__":
    unittest.main()
