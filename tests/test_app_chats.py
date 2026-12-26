"""D-C8 "app chats": the plugin-owned mark the app writes right after it creates a chat (PUT /app-chats/<id>), the store behind it, and
the post_compaction hook that carries it to a compressed chat's new id.

Everything runs against a TEMP HERMES_HOME.
Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_app_chats.py' -v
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
import unittest
from contextlib import closing
from unittest import mock

# register() applies the proxy runtime to the real Hermes modules of this process: these tests are about the app-chat mark, so it stays off.
os.environ.setdefault("POSITRONICK_PROXY", "off")

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TempHome(unittest.TestCase):
    def setUp(self):
        self._home = os.environ.get("HERMES_HOME")
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        os.environ["HERMES_HOME"] = self.home
        self.meta = load_module("positronick_ticket_meta", ROOT / "ticket_meta.py")
        self.chats = load_module("positronick_app_chats", ROOT / "app_chats.py")

    def tearDown(self):
        if self._home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self._home
        shutil.rmtree(self.home, ignore_errors=True)


class StoreTest(TempHome):
    def test_the_table_is_created_in_the_shared_data_db(self):
        self.chats.mark("sess-1")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(app_chats)")]
        self.assertEqual(columns, ["session_id", "marked_at", "app_version"])

    def test_an_older_database_gains_the_table_and_keeps_its_rows(self):
        self.meta.init_db()
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            conn.execute("DROP TABLE app_chats")
            conn.execute("INSERT INTO ticket_meta (board, task_id, size, updated_at) VALUES ('b', 't1', 'M', 1)")
            conn.commit()
        self.chats.mark("sess-1")
        self.assertTrue(self.chats.is_app_chat("sess-1"))
        self.assertEqual(self.meta.get_items("b")["t1"]["size"], "M")

    def test_mark_then_is_app_chat(self):
        self.assertFalse(self.chats.is_app_chat("sess-1"))
        answer = self.chats.mark("sess-1", "0.12.6")
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["session_id"], "sess-1")
        self.assertIsInstance(answer["marked_at"], float)
        self.assertTrue(self.chats.is_app_chat("sess-1"))
        self.assertFalse(self.chats.is_app_chat("sess-2"))

    def test_marking_twice_is_idempotent_and_keeps_the_first_time(self):
        first = self.chats.mark("sess-1", "1.0")
        second = self.chats.mark("sess-1")
        self.assertEqual(first["marked_at"], second["marked_at"])
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM app_chats").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT app_version FROM app_chats").fetchone()[0], "1.0",
                             "a second call without a version keeps the known one")
        self.chats.mark("sess-1", "2.0")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT app_version FROM app_chats").fetchone()[0], "2.0")

    def test_is_app_chat_is_true_when_any_given_id_is_marked(self):
        self.chats.mark("conv-1")
        self.assertTrue(self.chats.is_app_chat("conv-1", "sess-9"))
        self.assertTrue(self.chats.is_app_chat("sess-9", "conv-1"))
        self.assertFalse(self.chats.is_app_chat("sess-9", "sess-8"))

    def test_empty_missing_and_odd_ids_are_never_marked(self):
        self.chats.mark("sess-1")
        for ids in ((), ("",), (None,), ("", None), (7,), (["sess-1"],)):
            self.assertFalse(self.chats.is_app_chat(*ids), repr(ids))

    def test_a_second_process_sees_the_mark_without_a_cache(self):
        self.chats.mark("sess-1")
        code = ("import importlib.util,sys;"
                f"s=importlib.util.spec_from_file_location('positronick_app_chats',{str(ROOT / 'app_chats.py')!r});"
                "m=importlib.util.module_from_spec(s);sys.modules['positronick_app_chats']=m;s.loader.exec_module(m);"
                "print(m.is_app_chat('sess-1'), m.is_app_chat('nope'))")
        import subprocess
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env={**os.environ, "HERMES_HOME": self.home}, check=True).stdout.strip()
        self.assertEqual(out, "True False")

    def test_session_id_rule(self):
        for good in ("a", "20261201_101530_ab12cd", "x:y.z-1_2", "A" * 128):
            self.assertEqual(self.chats.validate_session_id(good), good)
        for bad in ("", "A" * 129, "a b", "a/b", "../x", "a\n", None, 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.chats.validate_session_id(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.chats.mark(bad)

    def test_version_rule(self):
        self.assertIsNone(self.chats.validate_version(None))
        self.assertEqual(self.chats.validate_version("v" * 64), "v" * 64)
        for bad in ("v" * 65, 3, ["x"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.chats.validate_version(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.chats.mark("sess-1", bad)


class CopyMarkTest(TempHome):
    def test_copy_mark_carries_the_mark_and_the_version(self):
        self.chats.mark("old", "1.2.3")
        self.assertTrue(self.chats.copy_mark("old", "new"))
        self.assertTrue(self.chats.is_app_chat("new"))
        self.assertTrue(self.chats.is_app_chat("old"), "the old id stays marked")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT app_version FROM app_chats WHERE session_id = 'new'").fetchone()[0], "1.2.3")

    def test_copy_mark_from_an_unmarked_chat_marks_nothing(self):
        self.assertFalse(self.chats.copy_mark("old", "new"))
        self.assertFalse(self.chats.is_app_chat("new"))

    def test_copy_mark_with_an_empty_or_equal_id_does_nothing(self):
        self.chats.mark("old")
        for old, new in (("", "new"), ("old", ""), ("old", "old"), (None, "new"), ("old", None)):
            self.assertFalse(self.chats.copy_mark(old, new), repr((old, new)))
        self.assertFalse(self.chats.is_app_chat("new"))

    def test_copy_mark_twice_keeps_the_first_row(self):
        self.chats.mark("old")
        self.assertTrue(self.chats.copy_mark("old", "new"))
        self.assertFalse(self.chats.copy_mark("old", "new"))

    def test_copy_mark_refuses_an_id_the_route_would_refuse(self):
        self.chats.mark("old")
        with self.assertRaises(ValueError):
            self.chats.copy_mark("old", "bad id")
        with closing(sqlite3.connect(self.meta.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM app_chats").fetchone()[0], 1)


class RoutesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.base = "/api/plugins/positronick/app-chats"

    def test_get_before_put_is_not_marked(self):
        response = self.http.get(f"{self.base}/sess-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"marked": False})

    def test_put_then_get_round_trip(self):
        response = self.http.put(f"{self.base}/sess-1", json={"version": "0.12.6"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["session_id"], "sess-1")
        self.assertIsInstance(body["marked_at"], float)
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"marked": True})
        self.assertEqual(self.http.get(f"{self.base}/sess-2").json(), {"marked": False})

    def test_put_without_a_body_marks(self):
        self.assertEqual(self.http.put(f"{self.base}/sess-1").status_code, 200)
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"marked": True})

    def test_put_twice_is_idempotent(self):
        first = self.http.put(f"{self.base}/sess-1", json={}).json()
        second = self.http.put(f"{self.base}/sess-1", json={}).json()
        self.assertEqual(first["marked_at"], second["marked_at"])
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"marked": True})

    def test_a_bad_id_is_400_bad_session_id_on_both_verbs(self):
        for bad in ("a b", "A" * 129, "a%0Ab", "a$"):
            put = self.http.put(f"{self.base}/{bad}", json={})
            self.assertEqual(put.status_code, 400, bad)
            self.assertEqual(put.json()["error"], "bad_session_id", bad)
            get = self.http.get(f"{self.base}/{bad}")
            self.assertEqual(get.status_code, 400, bad)
            self.assertEqual(get.json()["error"], "bad_session_id", bad)
        with closing(self.meta.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM app_chats").fetchone()[0], 0)

    def test_a_long_version_is_400_and_marks_nothing(self):
        response = self.http.put(f"{self.base}/sess-1", json={"version": "v" * 65})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "bad_version")
        self.assertEqual(self.http.get(f"{self.base}/sess-1").json(), {"marked": False})

    def test_a_non_string_version_is_400(self):
        self.assertEqual(self.http.put(f"{self.base}/sess-1", json={"version": 7}).status_code, 400)

    def test_a_database_error_is_503_never_not_marked(self):
        with mock.patch.object(self.api.app_chats.ticket_meta, "connect", side_effect=sqlite3.OperationalError("locked")):
            put = self.http.put(f"{self.base}/sess-1", json={})
            get = self.http.get(f"{self.base}/sess-1")
        self.assertEqual(put.status_code, 503)
        self.assertEqual(put.json()["error"], "store_unavailable")
        self.assertEqual(get.status_code, 503)
        self.assertNotIn("marked", get.json())


class PostCompactionHookTest(TempHome):
    def setUp(self):
        super().setUp()
        self.plugin = load_module("positronick_plugin", ROOT / "__init__.py")

    def test_register_hooks_post_compaction(self):
        hooks = []

        class Ctx:
            def register_tool(self, **kwargs):
                return None

            def register_system_prompt_section(self, **kwargs):
                pass

            def register_hook(self, name, callback, **kwargs):
                hooks.append((name, callback))

        self.plugin.register(Ctx())
        self.assertIn("post_compaction", [name for name, _ in hooks])

    def test_the_hook_copies_the_mark_with_stock_hermes_arguments(self):
        self.chats.mark("old")
        # the keyword names stock Hermes passes (agent/compaction_events.py:246-249)
        self.plugin.on_post_compaction(session_id="new", old_session_id="old", kind="summarize", reason="auto",
                                       before_tokens=10, after_tokens=5, messages_removed=3)
        self.assertTrue(self.chats.is_app_chat("new"))

    def test_the_hook_ignores_an_unmarked_chat_and_a_missing_old_id(self):
        self.plugin.on_post_compaction(session_id="new", old_session_id="old")
        self.plugin.on_post_compaction(session_id="new", old_session_id="")
        self.plugin.on_post_compaction(session_id="new")
        self.assertFalse(self.chats.is_app_chat("new"))

    def test_the_hook_never_raises(self):
        self.chats.mark("old")
        with mock.patch.object(self.plugin.app_chats, "copy_mark", side_effect=sqlite3.OperationalError("locked")):
            self.plugin.on_post_compaction(session_id="new", old_session_id="old")  # must not raise into compaction


if __name__ == "__main__":
    unittest.main()
