"""Needs you (v0.9), the unhappy paths: a write that fails half way, hostile input, and the dashboard's own auth in front of the routes.

- A comment that cannot be written: nothing changes, the card stays blocked, the route answers an error.
- An unblock that returns false, or raises: an error, never success, and the response says the answer was saved as a comment.
- Hostile board ids, card ids and answer text (SQL, HTML and shell metacharacters): refused, or stored as the text it is and shown as text.
- Both routes behind Hermes's own dashboard auth (the two ``hermes_cli.web_server`` middlewares, on an app that mounts the router under
  the prefix Hermes mounts it under): an unauthenticated call is refused and writes nothing; a call with the session token gets through.

Boards are made by stock's own kanban code in a temp ``HERMES_HOME`` (see tests/test_needs_you.py). Nothing touches a real Hermes home.
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import ast
import pathlib
import re
import shutil
import sqlite3
import unittest
from contextlib import closing
from unittest import mock
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_needs_you import BASE, ROOT, BoardsCase, run_desktop_smoke  # noqa: E402 - fixtures; BoardsCase has no test of its own

SQL_PAYLOADS = ("' OR '1'='1", "x'; DROP TABLE tasks;--", '" OR 1=1 --', "t_1' UNION SELECT id FROM tasks --")
HTML_PAYLOADS = ("<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "</textarea><svg onload=alert(1)>")
SHELL_PAYLOADS = ("$(touch pwned)", "`touch pwned`", "x; rm -rf ~", "x && cat /etc/passwd | sh", "x\nrm -rf ~")


class WriteCase(BoardsCase):
    """One waiting card on board alpha, a second one that must never change, and the plugin's routes on a bare app."""

    def setUp(self):
        super().setUp()
        self.card_id = self.card("alpha", "Pick", reason="Which?\nChoices: red | blue")
        self.bystander = self.card("alpha", "Bystander", reason="Leave me alone?")
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)

    def url(self, board="alpha", task_id=None):
        return f"{BASE}/{quote(board, safe='')}/{quote(task_id or self.card_id, safe='')}/answer"

    def events(self, board, task_id):
        with closing(self.kbc.connect(board=board)) as conn:
            return [e.kind for e in self.kb.list_events(conn, task_id)]

    def assertUntouched(self, task_id=None):
        task_id = task_id or self.card_id
        task = self.task("alpha", task_id)
        self.assertEqual((task.status, task.block_kind), ("blocked", "needs_input"))
        self.assertEqual(self.comments("alpha", task_id), [])
        self.assertEqual(self.events("alpha", task_id), ["created", "blocked"])

    def assertBoardIntact(self):
        with closing(sqlite3.connect(self.kb.kanban_db_path("alpha"))) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            count = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        self.assertTrue({"tasks", "task_events", "task_comments"} <= tables)
        self.assertEqual(count, 2)
        self.assertUntouched(self.bystander)


class CommentFailureTest(WriteCase):
    def test_a_comment_that_cannot_be_written_leaves_the_card_blocked_and_is_an_error(self):
        with mock.patch.object(self.kb, "add_comment", side_effect=sqlite3.OperationalError("database is locked")), \
                mock.patch.object(self.kb, "unblock_task", wraps=self.kb.unblock_task) as unblock:
            response = self.http.post(self.url(), json={"text": "blue", "author": "Ada"})
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual((body["ok"], body["error"]), (False, "unavailable"))
        self.assertNotIn("resumed", body)
        unblock.assert_not_called()
        self.assertUntouched()
        self.assertEqual([i["id"] for i in self.needs.list_items()["items"] if i["id"] == self.card_id], [self.card_id])

    def test_the_function_raises_and_never_unblocks(self):
        with mock.patch.object(self.kb, "add_comment", side_effect=sqlite3.OperationalError("disk I/O error")), \
                mock.patch.object(self.kb, "unblock_task", wraps=self.kb.unblock_task) as unblock:
            with self.assertRaises(sqlite3.OperationalError):
                self.needs.answer("alpha", self.card_id, "blue", author="Ada")
        unblock.assert_not_called()
        self.assertUntouched()


class UnblockFailureTest(WriteCase):
    def assertSavedNotResumed(self, response, status):
        self.assertEqual(response.status_code, status)
        body = response.json()
        self.assertEqual((body["ok"], body["error"]), (False, "not_resumed"))
        self.assertNotIn("resumed", body)
        self.assertIs(body["comment_saved"], True)
        self.assertEqual(body["status"], "blocked")
        self.assertIn("saved as a comment", body["detail"])
        self.assertEqual(self.task("alpha", self.card_id).status, "blocked")
        self.assertEqual(self.comments("alpha", self.card_id), [("Ada", "ANSWER: blue")])
        self.assertEqual(self.events("alpha", self.card_id), ["created", "blocked", "commented"])
        self.assertUntouched(self.bystander)

    def test_unblock_returning_false_is_an_error_that_says_the_answer_was_saved(self):
        with mock.patch.object(self.kb, "unblock_task", return_value=False):
            response = self.http.post(self.url(), json={"text": "blue", "author": "Ada"})
        self.assertSavedNotResumed(response, 409)

    def test_unblock_raising_is_an_error_that_says_the_answer_was_saved(self):
        with mock.patch.object(self.kb, "unblock_task", side_effect=sqlite3.OperationalError("database is locked")):
            response = self.http.post(self.url(), json={"text": "blue", "author": "Ada"})
        self.assertSavedNotResumed(response, 503)

    def test_the_function_raises_not_resumed_for_both(self):
        for patch in ({"return_value": False}, {"side_effect": RuntimeError("guard refused")}):
            card = self.card("beta", "Another", reason="Go?")
            with mock.patch.object(self.kb, "unblock_task", **patch):
                with self.assertRaises(self.needs.NotResumed) as caught:
                    self.needs.answer("beta", card, "yes", author="Ada")
            self.assertEqual(caught.exception.status, "blocked")
            self.assertEqual(self.task("beta", card).status, "blocked")
            self.assertEqual(self.comments("beta", card), [("Ada", "ANSWER: yes")])

    def test_a_card_left_blocked_can_be_answered_again(self):
        with mock.patch.object(self.kb, "unblock_task", return_value=False):
            self.http.post(self.url(), json={"text": "blue", "author": "Ada"})
        again = self.http.post(self.url(), json={"text": "blue", "author": "Ada"})
        self.assertEqual((again.status_code, again.json()["resumed"]), (200, True))
        self.assertEqual(self.task("alpha", self.card_id).status, "ready")


class HostileInputTest(WriteCase):
    def test_a_hostile_board_id_is_refused_before_anything_is_touched(self):
        boards_dir = pathlib.Path(self.kb.kanban_db_path("alpha")).parent.parent
        before = sorted(p.name for p in boards_dir.iterdir())
        payloads = [f"alpha{p}" for p in SQL_PAYLOADS + HTML_PAYLOADS + SHELL_PAYLOADS] + ["../alpha", "alpha/../beta", "alpha%00", "-alpha"]
        for board in payloads:
            # Stock refuses such a name too, when asked for its path. The plugin must refuse it first: no stock call is made with it.
            with mock.patch.object(self.kb, "kanban_db_path", wraps=self.kb.kanban_db_path) as path_of, \
                    mock.patch.object(self.kb, "list_boards", wraps=self.kb.list_boards) as boards:
                with self.assertRaises(ValueError, msg=board):
                    self.needs.answer(board, self.card_id, "blue", author="Ada")
            path_of.assert_not_called()
            boards.assert_not_called()
            response = self.http.post(self.url(board=board), json={"text": "blue"})
            self.assertIn(response.status_code, (400, 404, 405), board)  # 404/405: the decoded id held a slash, so no route matched
            if response.status_code == 400:
                self.assertEqual(response.json()["error"], "bad_request")
        self.assertEqual(sorted(p.name for p in boards_dir.iterdir()), before)
        self.assertFalse(list(pathlib.Path(self.home).rglob("pwned")))
        self.assertUntouched()
        self.assertBoardIntact()

    def test_a_hostile_card_id_matches_no_card(self):
        for task_id in SQL_PAYLOADS + HTML_PAYLOADS + SHELL_PAYLOADS + (f"{self.card_id}' OR '1'='1", f"{self.card_id}%", "t_%", "%"):
            with self.assertRaises(self.needs.NotFound, msg=task_id):
                self.needs.answer("alpha", task_id, "blue", author="Ada")
            response = self.http.post(self.url(task_id=task_id), json={"text": "blue"})
            self.assertIn(response.status_code, (404, 405), task_id)
        self.assertFalse(list(pathlib.Path(self.home).rglob("pwned")))
        self.assertUntouched()
        self.assertBoardIntact()

    def test_hostile_answer_text_is_stored_as_the_text_it_is(self):
        for payload in SQL_PAYLOADS + HTML_PAYLOADS + SHELL_PAYLOADS:
            card = self.card("beta", "Target", reason="Say something?")
            response = self.http.post(self.url(board="beta", task_id=card), json={"text": payload, "author": "Ada", "resume": False})
            self.assertEqual(response.status_code, 200, payload)
            self.assertEqual(self.comments("beta", card), [("Ada", "ANSWER: " + payload.strip())])
            listed = self.http.get(BASE)
            self.assertTrue(listed.headers["content-type"].startswith("application/json"))  # never served as a page
            item = next(i for i in listed.json()["items"] if i["id"] == card)
            self.assertEqual(item["last_comment"]["body"], "ANSWER: " + payload.strip())
            resumed = self.http.post(self.url(board="beta", task_id=card), json={"text": payload, "author": "Ada"})
            self.assertEqual((resumed.status_code, resumed.json()["status"]), (200, "ready"))
        self.assertFalse(list(pathlib.Path(self.home).rglob("pwned")))
        self.assertUntouched()
        self.assertBoardIntact()

    def test_hostile_text_a_bot_stored_comes_back_as_text(self):
        title, reason = HTML_PAYLOADS[0] + SQL_PAYLOADS[1], HTML_PAYLOADS[1] + SHELL_PAYLOADS[0]
        card = self.card("beta", title, reason=f"{reason}\nChoices: {HTML_PAYLOADS[0]} | {SQL_PAYLOADS[1]} | {SHELL_PAYLOADS[1]}", assignee="scout")
        item = next(i for i in self.http.get(BASE).json()["items"] if i["id"] == card)
        self.assertEqual((item["title"], item["reason"]), (title, reason))
        self.assertEqual(item["choices"], [HTML_PAYLOADS[0], SQL_PAYLOADS[1], SHELL_PAYLOADS[1]])
        answered = self.http.post(self.url(board="beta", task_id=card), json={"text": item["choices"][1], "author": HTML_PAYLOADS[0]})
        self.assertEqual(answered.status_code, 200)
        self.assertEqual(self.comments("beta", card), [(HTML_PAYLOADS[0], "ANSWER: " + SQL_PAYLOADS[1])])
        self.assertBoardIntact()

    def test_the_module_builds_no_sql_from_input_and_starts_no_process(self):
        source = (ROOT / "needs_you.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        def constant_text(node):
            return isinstance(node, ast.Constant) and isinstance(node.value, str)

        executes = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith("execute")]
        self.assertTrue(executes)
        for call in executes:
            self.assertTrue(constant_text(call.args[0]), f"line {call.lineno}: SQL must be a constant string with ? placeholders")
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(imported & {"subprocess", "os", "shlex", "pty", "ctypes"}, imported)
        called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertFalse(called & {"eval", "exec", "compile", "__import__"}, called)


class DesktopHostileContentTest(unittest.TestCase):
    """What a bot stored reaches the page as text children of jsx(), never as markup; ids go into the path percent-encoded."""

    def test_the_source_has_no_raw_html_sink(self):
        text = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")
        code = re.sub(r"/\*.*?\*/|//[^\n]*", "", text, flags=re.S)
        for sink in ("dangerouslySetInnerHTML", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            self.assertNotIn(sink, code)

    @unittest.skipUnless(shutil.which("node"), "node is not installed: the desktop half is only checked as text")
    def test_rendered_by_node_hostile_content_is_text_and_ids_are_encoded(self):
        out, stderr = run_desktop_smoke()
        self.assertIsNotNone(out, f"node could not load or run the plugin:\n{stderr}")
        hostile = out["hostile"]
        for words in ("<script>alert(1)</script>", "<img src=x onerror=alert(1)>", "<iframe src=//evil></iframe>", "<b>Board</b>",
                      "<i>bot</i>: ", "&lt;b&gt; && cat /etc/passwd | sh", "Could not read: <script>e</script>", "@$(id)"):
            self.assertIn(words, hostile["text"])  # present as a plain string child: React escapes a string child, it never parses it
        self.assertEqual(hostile["rawHtml"], [])
        self.assertEqual(hostile["tags"], ["div", "span"])  # the only host elements the page ever creates
        for label in ("<script>x</script>", "'; DROP TABLE tasks;--", "`rm -rf ~`"):
            self.assertIn(label, hostile["labels"])
        self.assertEqual(hostile["calls"], [{
            "path": "/needs-you/a%2Fb%3Fx%3D1%23y/t_1%2F..%2Fx'%20OR%20'1'%3D'1/answer",
            "opts": {"method": "POST", "body": {"text": "'; DROP TABLE tasks;--", "resume": True}}}])


class DashboardAuthTest(WriteCase):
    """The routes as Hermes serves them: under /api/plugins/positronick on an app that runs Hermes's own two auth middlewares
    (``hermes_cli.web_server.auth_middleware``, the session-token gate of a loopback dashboard, and ``_dashboard_auth_gate``, the sign-in
    gate of a dashboard that is reachable from the network)."""

    GATE = True  # the mount this class tests; a mount without the gate would let every call below through

    @classmethod
    def setUpClass(cls):
        from hermes_cli import web_server

        cls.ws = web_server

    def client(self, *, sign_in_required):
        app = FastAPI()
        app.state.auth_required = sign_in_required
        if self.GATE:
            app.middleware("http")(self.ws.auth_middleware)
            app.middleware("http")(self.ws._dashboard_auth_gate)
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        return TestClient(app)

    def test_without_the_session_token_both_routes_are_refused_and_nothing_is_written(self):
        http = self.client(sign_in_required=False)
        for headers in ({}, {self.ws._SESSION_HEADER_NAME: "not-the-token"}, {"Authorization": "Bearer not-the-token"}):
            listed = http.get(BASE, headers=headers)
            self.assertEqual(listed.status_code, 401)
            self.assertNotIn("items", listed.json())
            answered = http.post(self.url(), json={"text": "blue", "author": "Mallory"}, headers=headers)
            self.assertEqual(answered.status_code, 401)
        self.assertUntouched()

    def test_with_the_session_token_both_routes_answer(self):
        http = self.client(sign_in_required=False)
        headers = {self.ws._SESSION_HEADER_NAME: self.ws._SESSION_TOKEN}
        listed = http.get(BASE, headers=headers)
        self.assertEqual(listed.status_code, 200)
        self.assertIn(self.card_id, [i["id"] for i in listed.json()["items"]])
        answered = http.post(self.url(), json={"text": "blue", "author": "Ada"}, headers=headers)
        self.assertEqual((answered.status_code, answered.json()["status"]), (200, "ready"))
        self.assertEqual(self.comments("alpha", self.card_id), [("Ada", "ANSWER: blue")])

    def test_where_sign_in_is_required_a_call_without_a_session_is_refused_and_nothing_is_written(self):
        http = self.client(sign_in_required=True)
        listed = http.get(BASE)
        self.assertEqual((listed.status_code, listed.json().get("error")), (401, "unauthenticated"))
        answered = http.post(self.url(), json={"text": "blue", "author": "Mallory"})
        self.assertEqual((answered.status_code, answered.json().get("error")), (401, "unauthenticated"))
        forged = http.post(self.url(), json={"text": "blue"}, headers={self.ws._SESSION_HEADER_NAME: "not-the-token"})
        self.assertEqual(forged.status_code, 401)
        self.assertUntouched()


if __name__ == "__main__":
    unittest.main()
