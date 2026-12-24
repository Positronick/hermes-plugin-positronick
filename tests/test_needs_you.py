"""Needs you (v0.9): the cards that wait on the person, across boards, and the answer that resumes one.

The boards are made by STOCK's own kanban code (``hermes_cli.kanban_db``: the real schema and the real block / unblock / comment calls of the
Hermes this runs on) in a temp ``HERMES_HOME``. Nothing touches a real Hermes home: ``_live_home_guard`` ends the run when the plugin DB would be
under the real ``~/.hermes``, and the worker env (``HERMES_KANBAN_*``) is cleared so stock resolves boards from the temp home only.

Run: HERMES_HOME=<temp outside ~/.hermes> TMPDIR=<same> PYTHONPATH=<hermes checkout> <hermes python> -m unittest tests.test_needs_you -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("POSITRONICK_PROXY", "off")

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "/api/plugins/positronick/needs-you"
ENV_KEYS = ("HERMES_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_PROFILE_NAME",
            "HERMES_PROFILE")


def load_module(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_api():
    return load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")


class BoardsCase(unittest.TestCase):
    """A temp home with two boards made by stock, and helpers that put cards on them."""

    def setUp(self):
        self._env = {key: os.environ.get(key) for key in ENV_KEYS}
        self.addCleanup(self._restore_env)
        self.home = tempfile.mkdtemp(prefix="positronick-needs-you-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        os.environ["HERMES_HOME"] = self.home
        from hermes_cli import kanban_db, kanban_db_boards, kanban_db_connect

        self.kb, self.kbb, self.kbc = kanban_db, kanban_db_boards, kanban_db_connect
        self.kbb.create_board("alpha", name="Alpha")
        self.kbb.create_board("beta", name="Beta")
        self.api = load_api()
        self.needs = self.api.needs_you

    def _restore_env(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def card(self, board, title, *, kind="needs_input", reason="Which one?", assignee=None, body=None, block=True):
        with closing(self.kbc.connect(board=board)) as conn:
            task_id = self.kb.create_task(conn, title=title, assignee=assignee, body=body)
            if block:
                self.assertTrue(self.kb.block_task(conn, task_id, reason=reason, kind=kind))
        return task_id

    def task(self, board, task_id):
        with closing(self.kbc.connect(board=board)) as conn:
            return self.kb.get_task(conn, task_id)

    def comments(self, board, task_id):
        with closing(self.kbc.connect(board=board)) as conn:
            return [(c.author, c.body) for c in self.kb.list_comments(conn, task_id)]


class ListTest(BoardsCase):
    def test_only_cards_blocked_on_needs_input_across_boards(self):
        a = self.card("alpha", "Pick a colour", reason="Which colour?", assignee="scout", body="Long body text")
        b = self.card("beta", "Approve the copy", reason="Ship this copy?")
        self.card("alpha", "No access", kind="capability", reason="no credentials")
        self.card("alpha", "Flaky", kind="transient", reason="timeout")
        self.card("beta", "Plain work", block=False)
        result = self.needs.list_items()
        self.assertEqual({(i["board"], i["id"]) for i in result["items"]}, {("alpha", a), ("beta", b)})
        item = next(i for i in result["items"] if i["id"] == a)
        self.assertEqual(item["title"], "Pick a colour")
        self.assertEqual(item["assignee"], "scout")
        self.assertEqual(item["reason"], "Which colour?")
        self.assertEqual(item["body"], "Long body text")
        self.assertIsInstance(item["blocked_at"], int)
        self.assertEqual(result["errors"], [])
        self.assertEqual({b["slug"]: b["waiting"] for b in result["boards"]}, {"default": 0, "alpha": 1, "beta": 1})

    def test_an_untyped_blocked_card_is_not_listed(self):
        self.card("alpha", "Parked by the breaker", kind=None, reason="gave up")
        self.assertEqual(self.needs.list_items()["items"], [])

    def test_newest_block_first(self):
        first = self.card("alpha", "First")
        second = self.card("beta", "Second")
        with closing(sqlite3.connect(self.kb.kanban_db_path("alpha"))) as conn:  # make the order certain: the first block is an hour old
            conn.execute("UPDATE task_events SET created_at = created_at - 3600 WHERE task_id = ? AND kind = 'blocked'", (first,))
            conn.commit()
        self.assertEqual([i["id"] for i in self.needs.list_items()["items"]], [second, first])

    def test_choices_line_in_the_reason(self):
        task_id = self.card("alpha", "Pick", reason="Which colour do you want?\nChoices: red | blue |  green ")
        item = self.needs.list_items()["items"][0]
        self.assertEqual(item["id"], task_id)
        self.assertEqual(item["choices"], ["red", "blue", "green"])
        self.assertEqual(item["reason"], "Which colour do you want?")
        self.assertTrue(item["question"])

    def test_choices_line_in_the_latest_comment_when_the_reason_has_none(self):
        task_id = self.card("alpha", "Pick", reason="Decision needed")
        with closing(self.kbc.connect(board="alpha")) as conn:
            self.kb.add_comment(conn, task_id, "scout", "Old.\nChoices: a | b")
            self.kb.add_comment(conn, task_id, "scout", "Send it now or on Monday?\nchoices: now | Monday")
        item = self.needs.list_items()["items"][0]
        self.assertEqual(item["choices"], ["now", "Monday"])
        self.assertEqual(item["last_comment"]["author"], "scout")
        self.assertEqual(item["last_comment"]["body"], "Send it now or on Monday?")

    def test_choices_are_capped(self):
        many = " | ".join(f"option {n}" for n in range(12))
        self.card("alpha", "Pick", reason=f"Which?\nChoices: {many} | {'x' * 200}")
        choices = self.needs.list_items()["items"][0]["choices"]
        self.assertEqual(len(choices), self.needs.MAX_CHOICES)
        self.assertTrue(all(len(c) <= self.needs.MAX_CHOICE_CHARS for c in choices))

    def test_question_flag_without_choices(self):
        self.card("alpha", "A", reason="Merge it?")
        self.card("alpha", "B", reason="Tracking epic, not for dispatch")
        flags = {i["title"]: i["question"] for i in self.needs.list_items()["items"]}
        self.assertEqual(flags, {"A": True, "B": False})

    def test_long_text_is_cut(self):
        self.card("alpha", "Pick", reason="r" * 5000, body="b" * 9000)
        item = self.needs.list_items()["items"][0]
        self.assertLessEqual(len(item["reason"]), self.needs.MAX_REASON_CHARS + 1)
        self.assertLessEqual(len(item["body"]), self.needs.MAX_BODY_CHARS + 1)

    def test_archived_board_is_skipped(self):
        self.card("beta", "Hidden")
        self.kbb.write_board_metadata("beta", archived=True)
        result = self.needs.list_items()
        self.assertEqual(result["items"], [])
        self.assertNotIn("beta", [b["slug"] for b in result["boards"]])

    def test_a_board_that_cannot_be_read_is_reported_and_the_rest_still_answer(self):
        keep = self.card("alpha", "Still here")
        self.card("beta", "Broken")
        path = pathlib.Path(self.kb.kanban_db_path("beta"))
        for extra in (path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
            extra.unlink(missing_ok=True)
        path.write_bytes(b"this is not a database")
        result = self.needs.list_items()
        self.assertEqual([i["id"] for i in result["items"]], [keep])
        self.assertEqual([e["board"] for e in result["errors"]], ["beta"])

    def test_listing_writes_nothing(self):
        self.card("alpha", "Pick")
        path = pathlib.Path(self.kb.kanban_db_path("alpha"))
        with closing(sqlite3.connect(path)) as conn:
            before = conn.execute("SELECT count(*) FROM task_events").fetchone()[0]
        self.needs.list_items()
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM task_events").fetchone()[0], before)
        with self.assertRaises(sqlite3.OperationalError):
            with closing(self.needs.open_readonly(path)) as conn:
                conn.execute("DELETE FROM tasks")


class AnswerTest(BoardsCase):
    def test_answer_writes_a_comment_and_unblocks_through_stock(self):
        task_id = self.card("alpha", "Pick", reason="Which?\nChoices: red | blue")
        result = self.needs.answer("alpha", task_id, "blue", author="Ada")
        self.assertEqual(result, {"ok": True, "board": "alpha", "id": task_id, "status": "ready", "resumed": True})
        self.assertEqual(self.comments("alpha", task_id), [("Ada", "ANSWER: blue")])
        self.assertEqual(self.task("alpha", task_id).status, "ready")
        with closing(self.kbc.connect(board="alpha")) as conn:
            kinds = [e.kind for e in self.kb.list_events(conn, task_id)]
        self.assertEqual(kinds[-2:], ["commented", "unblocked"])
        self.assertEqual(self.needs.list_items()["items"], [])

    def test_answer_without_resume_only_comments(self):
        task_id = self.card("alpha", "Parked epic", reason="Tracking epic")
        result = self.needs.answer("alpha", task_id, "Keep it parked until March", author="Ada", resume=False)
        self.assertEqual((result["status"], result["resumed"]), ("blocked", False))
        self.assertEqual(self.task("alpha", task_id).status, "blocked")
        self.assertEqual(self.comments("alpha", task_id), [("Ada", "ANSWER: Keep it parked until March")])
        self.assertEqual(len(self.needs.list_items()["items"]), 1)

    def test_a_card_that_is_not_waiting_is_refused_and_nothing_is_written(self):
        capability = self.card("alpha", "No access", kind="capability", reason="no key")
        plain = self.card("alpha", "Plain", block=False)
        for task_id in (capability, plain):
            with self.assertRaises(self.needs.NotWaiting):
                self.needs.answer("alpha", task_id, "yes", author="Ada")
            self.assertEqual(self.comments("alpha", task_id), [])
        self.assertEqual(self.task("alpha", capability).status, "blocked")

    def test_answering_twice_is_refused_the_second_time(self):
        task_id = self.card("alpha", "Pick")
        self.needs.answer("alpha", task_id, "yes", author="Ada")
        with self.assertRaises(self.needs.NotWaiting):
            self.needs.answer("alpha", task_id, "no", author="Ada")
        self.assertEqual(self.comments("alpha", task_id), [("Ada", "ANSWER: yes")])

    def test_unknown_card_and_unknown_board(self):
        with self.assertRaises(self.needs.NotFound):
            self.needs.answer("alpha", "t_missing", "yes", author="Ada")
        with self.assertRaises(self.needs.NotFound):
            self.needs.answer("gamma", "t_missing", "yes", author="Ada")
        self.assertFalse(pathlib.Path(self.kb.kanban_db_path("gamma")).parent.exists(), "an unknown board must not be created by an answer")

    def test_bad_board_name_is_a_value_error(self):
        for board in ("../alpha", "a/b", "", "x" * 200):
            with self.assertRaises(ValueError):
                self.needs.answer(board, "t_1", "yes", author="Ada")

    def test_empty_and_overlong_text(self):
        task_id = self.card("alpha", "Pick")
        for text in ("", "   ", None, 7, "x" * (self.needs.MAX_ANSWER_CHARS + 1)):
            with self.assertRaises(ValueError):
                self.needs.answer("alpha", task_id, text, author="Ada")
        self.assertEqual(self.comments("alpha", task_id), [])
        self.assertEqual(self.task("alpha", task_id).status, "blocked")

    def test_author_falls_back_when_empty(self):
        task_id = self.card("alpha", "Pick")
        self.needs.answer("alpha", task_id, "yes", author="  ")
        author = self.comments("alpha", task_id)[0][0]
        self.assertTrue(author and author.strip())


class RoutesTest(BoardsCase):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)

    def test_health_lists_the_feature(self):
        health = self.http.get("/api/plugins/positronick/health").json()
        self.assertIn("needs_you", health["features"])
        self.assertGreaterEqual(health["api"], 8)

    def test_get_lists_and_post_answers(self):
        task_id = self.card("alpha", "Pick", reason="Which?\nChoices: red | blue")
        listed = self.http.get(BASE)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([i["id"] for i in listed.json()["items"]], [task_id])
        answered = self.http.post(f"{BASE}/alpha/{task_id}/answer", json={"text": "red", "author": "Ada"})
        self.assertEqual(answered.status_code, 200)
        self.assertEqual(answered.json()["status"], "ready")
        self.assertEqual(self.comments("alpha", task_id), [("Ada", "ANSWER: red")])
        self.assertEqual(self.http.get(BASE).json()["items"], [])

    def test_post_resume_false_keeps_the_card_blocked(self):
        task_id = self.card("alpha", "Parked")
        answered = self.http.post(f"{BASE}/alpha/{task_id}/answer", json={"text": "later", "author": "Ada", "resume": False})
        self.assertEqual((answered.status_code, answered.json()["resumed"]), (200, False))
        self.assertEqual(self.task("alpha", task_id).status, "blocked")

    def test_refusals_have_a_status_and_a_sentence(self):
        task_id = self.card("alpha", "No access", kind="capability", reason="no key")
        cases = (
            (f"{BASE}/alpha/{task_id}/answer", {"text": "yes"}, 409, "not_waiting"),
            (f"{BASE}/alpha/t_missing/answer", {"text": "yes"}, 404, "not_found"),
            (f"{BASE}/gamma/t_missing/answer", {"text": "yes"}, 404, "not_found"),
            (f"{BASE}/alpha/{task_id}/answer", {"text": "  "}, 400, "bad_request"),
            (f"{BASE}/alpha/{task_id}/answer", {"text": "yes", "resume": "maybe"}, 400, "bad_request"),
        )
        for url, body, status, code in cases:
            response = self.http.post(url, json=body)
            self.assertEqual((response.status_code, response.json()["error"]), (status, code), url)
            self.assertTrue(response.json()["detail"])
        self.assertEqual(self.comments("alpha", task_id), [])

    def test_the_author_of_a_signed_in_session_wins_over_the_body(self):
        task_id = self.card("alpha", "Pick")

        class Session:
            provider, display_name, user_id = "oidc", "grace@example.org", "u1"

        app = FastAPI()

        @app.middleware("http")
        async def sign_in(request, call_next):
            request.state.session = Session()
            return await call_next(request)

        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        response = TestClient(app).post(f"{BASE}/alpha/{task_id}/answer", json={"text": "yes", "author": "Mallory"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.comments("alpha", task_id), [("grace", "ANSWER: yes")])


class DesktopHalfTest(unittest.TestCase):
    """The desktop half is a plain ESM file Hermes Desktop loads uncompiled (desktop/plugin.js). These checks need no JS runtime."""

    SOURCE = ROOT / "desktop" / "plugin.js"

    def test_file_exists_with_the_plugin_id(self):
        text = self.SOURCE.read_text(encoding="utf-8")
        self.assertRegex(text, r"id:\s*'positronick'")
        self.assertIn("export default", text)

    def test_only_the_three_importable_specifiers(self):
        text = self.SOURCE.read_text(encoding="utf-8")
        specifiers = set(re.findall(r"""^\s*import\s[^'"]*['"]([^'"]+)['"]""", text, flags=re.M))
        specifiers |= set(re.findall(r"""\bimport\(\s*['"]([^'"]+)['"]""", text))
        self.assertTrue(specifiers)
        self.assertLessEqual(specifiers, {"@hermes/plugin-sdk", "react", "react/jsx-runtime"})

    def test_no_jsx_no_hardcoded_colours_no_bare_timers(self):
        text = self.SOURCE.read_text(encoding="utf-8")
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
        self.assertIsNone(re.search(r"<[A-Za-z][A-Za-z0-9]*(\s[^<>]*)?/?>", code), "JSX does not parse in a disk plugin")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(", code), "use theme variables, never a hardcoded colour")
        self.assertIsNone(re.search(r"\bwindow\.(setInterval|setTimeout|addEventListener)\b", code), "use the ctx-scoped timers and listeners")

    def test_it_calls_only_its_own_two_routes(self):
        text = self.SOURCE.read_text(encoding="utf-8")
        paths = set(re.findall(r"""rest\(\s*[`'"]([^`'"$]+)""", text))
        self.assertEqual(paths, {"/needs-you", "/needs-you/"})

    def test_manifest_version_matches_the_plugin(self):
        import json

        manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
        plugin_yaml = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        version = re.search(r"^version:\s*(\S+)", plugin_yaml, flags=re.M).group(1)
        self.assertEqual(manifest["version"], version)
        self.assertEqual(load_api().PLUGIN_VERSION, version)


_SMOKE = None


def run_desktop_smoke():
    """``(output, stderr)`` of tests/desktop_smoke/run.mjs: desktop/plugin.js loaded as ESM by node against stubs of the three modules a
    disk plugin may import. Run once per process; ``output`` is None when node could not load or run the plugin."""
    global _SMOKE
    if _SMOKE is None:
        import json
        import subprocess

        smoke = ROOT / "tests" / "desktop_smoke"
        work = pathlib.Path(tempfile.mkdtemp(prefix="positronick-desktop-smoke-"))
        try:
            shutil.copyfile(ROOT / "desktop" / "plugin.js", work / "plugin.mjs")
            sdk = work / "node_modules" / "@hermes" / "plugin-sdk"
            react = work / "node_modules" / "react"
            sdk.mkdir(parents=True)
            react.mkdir(parents=True)
            (sdk / "package.json").write_text('{"name": "@hermes/plugin-sdk", "type": "module", "exports": "./index.mjs"}')
            shutil.copyfile(smoke / "sdk_stub.mjs", sdk / "index.mjs")
            (react / "package.json").write_text(
                '{"name": "react", "type": "module", "exports": {".": "./index.mjs", "./jsx-runtime": "./jsx-runtime.mjs"}}')
            (react / "index.mjs").write_text(
                "export const useState = initial => [globalThis.__smoke.forceOpen && typeof initial === 'boolean' ? true : initial, () => {}]\n")
            (react / "jsx-runtime.mjs").write_text("export const jsx = (type, props) => ({ type, props })\nexport const jsxs = jsx\n")
            done = subprocess.run(["node", str(smoke / "run.mjs"), str(work)], capture_output=True, text=True, timeout=60)
            out = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 and done.stdout.strip() else None
            _SMOKE = (out, done.stderr)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return _SMOKE


@unittest.skipUnless(shutil.which("node"), "node is not installed: the desktop half is only checked as text")
class DesktopHalfRuntimeTest(unittest.TestCase):
    """desktop/plugin.js really loaded as ESM by node, against stubs of the three modules a disk plugin may import
    (tests/desktop_smoke/): it registers, renders the page for sample data and sends one answer."""

    @classmethod
    def setUpClass(cls):
        cls.out, cls.stderr = run_desktop_smoke()

    def setUp(self):
        self.assertIsNotNone(self.out, f"node could not load or run the plugin:\n{self.stderr}")

    def test_it_registers_a_page_a_nav_row_and_a_palette_command(self):
        self.assertEqual((self.out["id"], self.out["defaultEnabled"]), ("positronick", False))
        self.assertEqual(self.out["areas"], ["palette", "routes", "sidebar.nav"])
        self.assertEqual((self.out["nav"]["path"], self.out["nav"]["label"]), ("/needs-you", "Needs you"))

    def test_the_page_shows_the_question_its_choices_and_what_could_not_be_read(self):
        closed = self.out["closed"]
        for words in ("Needs you", "2 cards blocked on you across 1 boards", "Could not read: beta", "Asking you (1)", "Pick a colour",
                      "Which colour?", "scout: ", "Either works", "@scout · t_1 · blocked 2 hours ago"):
            self.assertIn(words, closed["text"])
        self.assertNotIn("Tracking epic", closed["text"], "a parked card without a question stays folded until asked for")
        self.assertNotIn("Card body", closed["text"])
        for label in ("red", "blue", "Answer and resume the card", "Save the answer, keep it parked", "Show 1 parked without a question"):
            self.assertIn(label, closed["labels"])

    def test_unfolded_it_shows_the_parked_card_and_the_card_text(self):
        opened = self.out["opened"]["text"]
        for words in ("Parked (1)", "Tracking epic", "Card body", "no assignee · t_2"):
            self.assertIn(words, opened)

    def test_a_choice_is_sent_as_the_answer_and_the_list_is_read_again(self):
        after = self.out["afterChoice"]
        self.assertEqual(after["calls"], [{"path": "/needs-you/alpha/t_1/answer",
                                           "opts": {"method": "POST", "body": {"text": "blue", "resume": True}}}])
        self.assertEqual(after["notes"][0]["kind"], "success")
        self.assertEqual(after["invalidated"], 1)

    def test_empty_failed_and_loading_states(self):
        self.assertIn("Nothing needs you", self.out["empty"]["text"])
        self.assertIn("The Needs-you list could not be read", self.out["failed"]["text"])
        self.assertIn("boom", self.out["failed"]["text"])
        self.assertIn("Reading the boards", self.out["loading"]["text"])


if __name__ == "__main__":
    unittest.main()
