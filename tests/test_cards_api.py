"""v0.12 cards, the app's side: the seven ``/cards`` routes. The bot's side is posted through the real tool handlers (``test_cards.CardCase``).

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_cards_api.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_cards
from test_cards import ROOT, TWO, action, load_module

BASE = "/api/plugins/positronick"
ID_1, ID_2 = "press-0001", "press_0002"
LATER = "2099-01-01T00:00:00+00:00"


_watching = []  # the list that takes the starts while ``starts()`` runs, else empty


def _audit(event, args):
    if not _watching:
        return
    if event in ("subprocess.Popen", "os.system", "os.exec", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn", "socket.connect", "socket.getaddrinfo"):
        _watching[0].append(event)
    elif event == "sqlite3.connect":
        _watching[0].append(("sqlite3.connect", os.path.basename(str(args[0]).split("?")[0])))


sys.addaudithook(_audit)  # Python has no way to take it off again


def starts(func):
    """What *func* returns, and what it and the threads it left behind started: processes, network calls (a model call is one) and sqlite files."""
    before, seen = set(threading.enumerate()), []

    def refused(*_args):
        seen.append("fork_exec")
        raise OSError("no process in this test")

    _watching.append(seen)
    try:
        with mock.patch("_posixsubprocess.fork_exec", side_effect=refused):  # multiprocessing's way, which has no audit event
            result = func()
            for thread in set(threading.enumerate()) - before:
                thread.join(10)
    finally:
        _watching.clear()
    return result, seen


class ApiCase(test_cards.CardCase):
    def setUp(self):
        super().setUp()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        self.app = FastAPI()
        self.app.include_router(self.api.router, prefix=BASE)
        self.http = TestClient(self.app)
        patcher = mock.patch.object(self.api, "cards", self.cards, create=True)  # another file may have replaced the helper module
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, what, body=None, card="fix-login", bot="default", http=None):
        return (http or self.http).post(f"{BASE}/cards/{bot}/{card}/{what}", json=body)

    def choose(self, action_id="ship", interaction_id=ID_1, revision=1, via="chat", http=None, card="fix-login", bot="default", **fields):
        body = {"action": action_id, "interaction_id": interaction_id, "revision": revision, "via": via, **fields}
        return self.send("choice", body, card=card, bot=bot, http=http)

    def get(self, path="", **params):
        response = self.http.get(f"{BASE}/cards{path}", params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def choices(self):
        return self.rows("SELECT * FROM card_events WHERE kind = 'choice' ORDER BY seq")

    def kinds(self):
        return [row["kind"] for row in self.rows("SELECT kind FROM card_events ORDER BY seq")]

    def everything(self):
        return [self.rows(f"SELECT * FROM {table}") for table in ("cards", "card_messages", "card_events")]

    def sql(self, text, *params):
        with closing(sqlite3.connect(self.meta.db_path())) as conn, conn:
            conn.execute(text, params)

    def assertError(self, response, status, code):
        self.assertEqual((response.status_code, response.json().get("error")), (status, code), response.text)
        self.assertIs(response.json()["ok"], False)
        self.assertTrue(response.json()["detail"])
        return response.json()

    def while_writing(self, first, second):
        """Run *first* up to its first event row (it holds the write lock), start *second*, then let *first* finish. Returns both results."""
        writing, go_on, results = threading.Event(), threading.Event(), {}
        stock_event, owner = self.cards._event, []

        def slow_event(*args, **kwargs):
            if not owner:
                owner.append(threading.get_ident())
                writing.set()
                go_on.wait(20)
            return stock_event(*args, **kwargs)

        def run(name, func):
            results[name] = func()

        with mock.patch.object(self.cards, "_event", slow_event), mock.patch.object(self.cards, "BUSY_SECONDS", 20):
            one = threading.Thread(target=run, args=("first", first))
            one.start()
            self.assertTrue(writing.wait(20))
            two = threading.Thread(target=run, args=("second", second))
            two.start()
            time.sleep(0.3)  # long enough for a second writer that does not wait to read the card as still open
            go_on.set()
            one.join(30)
            two.join(30)
        return results["first"], results["second"]


class ChoiceTest(ApiCase):
    def test_a_choice_is_stored_as_the_bots_tools_read_it(self):
        self.post(actions=TWO)
        response = self.choose(words="  keep the\r\nold link\x00 too ", device="Alice's  phone")
        self.assertEqual(response.status_code, 200, response.text)
        choice = response.json()["choice"]
        self.assertEqual({key: choice[key] for key in ("action", "label", "words", "revision", "via", "device", "interaction_id")},
                         {"action": "ship", "label": "Ship it", "words": "keep the\nold link too", "revision": 1, "via": "chat",
                          "device": "Alice's phone", "interaction_id": ID_1})
        (row,) = self.choices()
        self.assertEqual(json.loads(row["data_json"]), {"action": "ship", "label": "Ship it", "words": "keep the\nold link too", "via": "chat",
                                                        "device": "Alice's phone", "interaction_id": ID_1})
        self.assertEqual((row["revision"], row["at"], row["delivered_at"], row["heard_at"]), (1, choice["at"], choice["at"], None))
        self.assertEqual(self.rows("SELECT state, updated_at FROM cards"), [{"state": "answered", "updated_at": row["at"]}])

    def test_the_bot_reads_the_choice_and_cannot_ask_again(self):
        self.post(actions=TWO)
        self.choose(words="keep the old link")
        (card,) = self.call("positronick_cards", {"state": "answered"})["cards"]
        self.assertEqual((card["id"], card["choice"]["action"], card["choice"]["label"], card["choice"]["words"]),
                         ("fix-login", "ship", "Ship it", "keep the old link"))
        again = self.post(actions=TWO)
        self.assertEqual((again["ok"], again["refused"]), (False, "answered"))
        self.assertIn("keep the old link", again["fix"])

    def test_the_same_press_again_gives_the_first_result(self):
        self.post(actions=TWO)
        first = self.choose(words="one")
        for fields in ({}, {"action_id": "wait", "words": "two"}, {"action_id": "gone"}, {"revision": 7}, {"via": "none"}):
            with self.subTest(fields):
                again = self.choose(**fields)
                self.assertEqual((again.status_code, again.json()), (200, first.json()))
        self.assertEqual(len(self.choices()), 1)

    def test_another_press_on_an_answered_card_is_refused_with_the_stored_choice(self):
        self.post(actions=TWO)
        first = self.choose(words="one").json()["choice"]
        for revision in (1, 7):
            body = self.assertError(self.choose("wait", ID_2, revision=revision), 409, "answered")
            self.assertEqual(body["choice"], first)
        self.assertEqual(len(self.choices()), 1)

    def test_two_choices_at_once_give_one_row_and_one_409(self):
        self.post(actions=TWO)
        one, two = self.while_writing(lambda: self.choose("ship", ID_1, http=TestClient(self.app)),
                                      lambda: self.choose("wait", ID_2, http=TestClient(self.app)))
        self.assertEqual(one.status_code, 200, one.text)
        self.assertEqual(self.assertError(two, 409, "answered")["choice"], one.json()["choice"])
        self.assertEqual(len(self.choices()), 1)

    def test_the_same_press_twice_at_once_gives_one_row_and_one_result(self):
        self.post(actions=TWO)
        one, two = self.while_writing(lambda: self.choose(http=TestClient(self.app)), lambda: self.choose(http=TestClient(self.app)))
        self.assertEqual((one.status_code, two.status_code, two.json()), (200, 200, one.json()))
        self.assertEqual(len(self.choices()), 1)

    def test_an_old_revision_is_refused_with_the_current_card(self):
        self.post(actions=TWO)
        self.post(title="Ship it on Friday?", actions=[action("friday", "On Friday", default=True), action("wait")])
        body = self.assertError(self.choose(), 409, "changed")
        self.assertEqual((body["card"]["revision"], body["card"]["title"], body["card"]["state"]), (2, "Ship it on Friday?", "open"))
        self.assertEqual(self.choices(), [])
        self.assertEqual(self.choose("friday", revision=2).status_code, 200)

    def test_a_bot_that_revises_while_the_person_answers_gives_changed(self):
        self.post(actions=TWO)
        revised, answer = self.while_writing(lambda: self.post(title="Ship it on Friday?", actions=TWO),
                                             lambda: self.choose(http=TestClient(self.app)))
        self.assertEqual(revised["revision"], 2)
        self.assertEqual(self.assertError(answer, 409, "changed")["card"]["title"], "Ship it on Friday?")
        self.assertEqual(self.choices(), [])

    def test_a_withdrawn_or_expired_card_is_closed(self):
        self.post(actions=TWO)
        self.call("positronick_card_close", {"id": "fix-login", "reason": "Fixed another way"})
        card = self.assertError(self.choose(), 409, "closed")["card"]
        self.assertEqual((card["state"], card["reason"]), ("withdrawn", "Fixed another way"))
        self.post("late", actions=TWO, expires_at=LATER)
        self.sql("UPDATE cards SET expires_at = 5 WHERE id = 'late'")
        for _ in range(2):
            self.assertEqual(self.assertError(self.choose(card="late"), 409, "closed")["card"]["state"], "expired")
        self.assertEqual(self.kinds(), ["offer", "withdrawn", "offer", "expired"], "the expiry is recorded once")

    def test_decline_is_stored_with_its_words(self):
        self.post(actions=TWO)
        self.assertEqual(self.choose("app-decline", words="too much upkeep").status_code, 200)
        data = json.loads(self.choices()[0]["data_json"])
        self.assertEqual((data["action"], data["label"], data["words"]), ("app-decline", "Decline", "too much upkeep"))

    def test_an_action_the_card_does_not_have_is_a_400(self):
        self.post(actions=[action("ship", default=True), action("no", "Not now", declines=True)])
        self.post("note", title="Backup done")
        self.assertError(self.choose("app-decline"), 400, "action")  # the card has its own no
        self.assertError(self.choose("later"), 400, "action")
        self.assertError(self.choose("ship", card="note"), 400, "action")
        self.assertError(self.choose("app-decline", card="note"), 400, "action")
        self.assertEqual(self.choices(), [])
        self.assertEqual(self.choose("no").json()["choice"]["label"], "Not now")

    def test_bad_requests_are_a_400_and_store_nothing(self):
        self.post(actions=TWO)
        good = {"action": "ship", "interaction_id": ID_1, "revision": 1, "via": "chat"}
        bad = [{**good, "interaction_id": value} for value in ("", "short-7", "x" * 65, "has space", "line-end\n", None, 12345678, "é" * 8)]
        bad += [{**good, "revision": value} for value in (0, -1, "1", 1.0, True, None)]
        bad += [{**good, "via": value} for value in ("", "mail", None, ["chat"])]
        bad += [{**good, "action": value} for value in ("", None, 5, ["ship"])]
        bad += [{**good, "words": value} for value in (5, ["x"], "w" * 2001)]
        bad += [{**good, "device": value} for value in (5, "d" * 65)]
        bad += [{key: value for key, value in good.items() if key != missing} for missing in good]
        bad += [{**good, "label": "Delete it all"}, None, [], "ship", 5]
        for body in bad:
            with self.subTest(body=str(body)[:120]):
                self.assertEqual(self.send("choice", body).status_code, 400)
        self.assertEqual(self.choices(), [])
        self.assertEqual(self.rows("SELECT state FROM cards"), [{"state": "open"}])

    def test_long_words_are_kept_whole_and_too_long_is_refused(self):
        for number, words in enumerate(("w" * 2000, " " + "é" * 2000 + "\n", "", None, " \n ", "\u200b")):
            self.post(f"c{number}", actions=TWO)
            response = self.choose(card=f"c{number}", words=words)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["choice"]["words"], (words or "").strip().replace("\u200b", ""))

    def test_an_unknown_card_or_a_bad_name(self):
        self.post(actions=TWO)
        for what, body in (("choice", {"action": "ship", "interaction_id": ID_1, "revision": 1, "via": "chat"}), ("undelivered", None),
                           ("reply", {"text": "x"}), ("seen", {"revision": 1}), ("read", None)):
            with self.subTest(what):
                self.assertError(self.send(what, body, card="nope"), 404, "not_found")
                self.assertError(self.send(what, body, bot="scout"), 404, "not_found")
                self.assertError(self.send(what, body, bot="-bad"), 400, "shape")
                self.assertError(self.send(what, body, bot="x" * 65), 400, "shape")
                self.assertError(self.send(what, body, card="Bad"), 400, "shape")
        self.assertEqual(self.kinds(), ["offer"])


class DeliveryTest(ApiCase):
    def hear(self):
        """What the next-turn hook does: it takes the choices nobody delivered and marks them heard."""
        waiting = self.rows("SELECT seq FROM card_events WHERE kind = 'choice' AND delivered_at IS NULL")
        self.sql("UPDATE card_events SET delivered_at = 7, heard_at = 7 WHERE kind = 'choice' AND delivered_at IS NULL")
        return len(waiting)

    def test_only_a_choice_sent_into_the_chat_counts_as_delivered(self):
        for via, delivered in (("chat", True), ("ticket", False), ("none", False)):
            self.post(f"c-{via}", actions=TWO)
            choice = self.choose(card=f"c-{via}", via=via).json()["choice"]
            self.assertEqual((choice["delivered_at"] is not None, choice["heard_at"]), (delivered, None), via)

    def test_undelivered_gives_the_choice_back_to_the_next_turn(self):
        self.post(actions=TWO)
        self.choose()
        self.assertEqual(self.hear(), 0)
        for _ in range(2):
            response = self.send("undelivered")
            self.assertEqual((response.status_code, response.json()["choice"]["delivered_at"]), (200, None))
        self.assertEqual(self.kinds(), ["offer", "choice", "undelivered"], "a second call changes and records nothing")
        self.assertEqual(self.hear(), 1)

    def test_undelivered_after_the_bot_heard_it_does_not_deliver_it_twice(self):
        self.post(actions=TWO)
        self.choose()
        self.send("undelivered")
        self.assertEqual(self.hear(), 1)
        response = self.send("undelivered")
        self.assertEqual((response.status_code, response.json()["choice"]["heard_at"], response.json()["choice"]["delivered_at"]), (200, 7, 7))
        self.assertEqual(self.hear(), 0)
        self.assertEqual(self.kinds(), ["offer", "choice", "undelivered"])

    def test_undelivered_without_a_choice_is_refused(self):
        self.post(actions=TWO)
        self.assertError(self.send("undelivered"), 409, "not_answered")
        self.assertEqual(self.kinds(), ["offer"])


class NothingStartsTest(ApiCase):
    def test_no_route_starts_a_process_a_network_call_or_writes_in_another_store(self):
        self.post(actions=TWO)
        self.post("second", actions=TWO)
        self.post("note", title="Backup done")
        calls = {
            "GET /cards": lambda: self.http.get(f"{BASE}/cards"),
            "GET /cards/{bot}/{card_id}": lambda: self.http.get(f"{BASE}/cards/default/fix-login"),
            "POST /cards/{bot}/{card_id}/seen": lambda: self.send("seen", {"revision": 1}),
            "POST /cards/{bot}/{card_id}/reply": lambda: self.send("reply", {"text": "Why now?"}),
            "POST /cards/{bot}/{card_id}/choice": lambda: self.choose(words="yes"),
            "POST /cards/{bot}/{card_id}/undelivered": lambda: self.send("undelivered"),
            "POST /cards/{bot}/{card_id}/read": lambda: self.send("read", card="note"),
        }
        routes = {f"{method} {route.path}" for route in self.api.router.routes if route.path.startswith("/cards") for method in route.methods}
        self.assertEqual(set(calls), routes, "a new route needs its call here")
        for label, call in [*calls.items(), ("a no, left to the next turn", lambda: self.choose("app-decline", ID_2, card="second", via="none"))]:
            with self.subTest(label):
                response, started = starts(call)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(set(started), {("sqlite3.connect", "data.db")})

    def test_the_watch_sees_each_kind_of_start(self):
        import multiprocessing
        import socket
        import subprocess
        import urllib.request

        def model_call():
            with self.assertRaises(OSError):
                urllib.request.urlopen("http://127.0.0.1:9/v1/chat/completions", b"{}", timeout=5)

        def later():
            threading.Thread(target=lambda: (time.sleep(0.2), subprocess.run([sys.executable, "-c", ""], check=False))).start()

        def multiprocess():
            with self.assertRaises(OSError):
                multiprocessing.get_context("spawn").Process(target=print).start()

        for label, start, event in (
                ("a process", lambda: subprocess.run([sys.executable, "-c", ""], check=False), "subprocess.Popen"),
                ("a shell", lambda: os.system("true"), "os.system"), ("a model call", model_call, "socket.connect"),
                ("a name lookup", lambda: socket.getaddrinfo("127.0.0.1", 9), "socket.getaddrinfo"),
                ("a process after the answer", later, "subprocess.Popen"), ("a multiprocessing process", multiprocess, "fork_exec"),
                ("another store", lambda: sqlite3.connect(":memory:").close(), ("sqlite3.connect", ":memory:"))):
            with self.subTest(label):
                self.assertIn(event, starts(start)[1])


class ThreadTest(ApiCase):
    def test_a_reply_goes_under_the_card_and_never_closes_it(self):
        self.post(actions=TWO)
        response = self.send("reply", {"text": " Why\r\nFriday? "})
        self.assertEqual((response.status_code, response.json()["message"]["text"]), (200, "Why\nFriday?"))
        (card,) = self.call("positronick_cards", {"state": "open"})["cards"]
        self.assertEqual([(line["who"], line["text"]) for line in card["messages"]], [("person", "Why\nFriday?")])
        self.assertEqual(self.kinds(), ["offer", "reply"])
        self.assertEqual(self.send("reply", {"text": "w" * 2000}).status_code, 200)
        for body in ({"text": "w" * 2001}, {"text": ""}, {"text": " \u200b"}, {"text": 5}, {}, None, {"text": "x", "who": "bot"}):
            with self.subTest(body=str(body)[:60]):
                self.assertError(self.send("reply", body), 400, "shape")
        self.assertEqual(len(self.rows("SELECT * FROM card_messages")), 2)

    def test_seen_is_recorded_once_per_revision_and_does_not_move_the_card(self):
        self.post(actions=TWO)
        before = self.rows("SELECT * FROM cards")
        for _ in range(2):
            self.assertEqual(self.send("seen", {"revision": 1}).status_code, 200)
        self.assertEqual(self.rows("SELECT * FROM cards"), before)
        self.post(actions=TWO)
        for revision in (2, 1):
            self.assertEqual(self.send("seen", {"revision": revision}).status_code, 200)
        self.assertEqual([row["revision"] for row in self.rows("SELECT revision FROM card_events WHERE kind = 'seen' ORDER BY seq")], [1, 2])
        for revision in (0, -1, 3, "1", True, None, 10 ** 30):
            self.assertError(self.send("seen", {"revision": revision}), 400, "shape")

    def test_read_closes_a_note_once_and_never_a_decision(self):
        self.post(title="Backup done")
        for _ in range(2):
            response = self.send("read")
            self.assertEqual((response.status_code, response.json()["card"]["state"]), (200, "read"))
        self.assertEqual(self.kinds(), ["offer", "read"])
        self.assertRefused(self.post(title="Backup done"), "closed")
        self.post("ask", actions=TWO)
        self.assertError(self.send("read", card="ask"), 400, "shape")
        self.post("gone", title="Old news")
        self.call("positronick_card_close", {"id": "gone", "reason": "x"})
        self.assertError(self.send("read", card="gone"), 409, "closed")


class ListTest(ApiCase):
    def fill(self, count, bot="default"):
        for number in range(count):
            card = self.cards.lint({"id": f"c{number}", "title": "t", "body": "b"}, 1)
            self.cards.post(bot, card, {"kind": "none"}, None, 1_000_000 + number * 60_000)

    def test_one_list_for_all_bots_newest_change_first(self):
        self.as_bot("scout")
        self.post(actions=TWO, task={"board": "web", "id": "t_1"}, expires_at=LATER)
        self.as_bot("default")
        self.post("note", title="Backup done", body="It ran at 4.")
        self.sql("UPDATE cards SET updated_at = 5000 WHERE bot = 'scout'")
        self.sql("UPDATE cards SET updated_at = 4000 WHERE bot = 'default'")
        body = self.get()
        self.assertEqual(([(card["bot"], card["id"]) for card in body["cards"]], body["more"]), ([("scout", "fix-login"), ("default", "note")], False))
        card = body["cards"][0]
        self.assertEqual({key: card[key] for key in ("kind", "state", "revision", "title", "body", "actions", "task", "project_cwd", "expires_at", "updated_at")},
                         {"kind": "decision", "state": "open", "revision": 1, "title": "Ship the login fix?", "body": "Ship it now? Tests are green.",
                          "actions": [{"id": "ship", "label": "Ship it", "default": True}, {"id": "wait", "label": "Wait a day"}],
                          "task": {"board": "web", "id": "t_1"}, "project_cwd": "/work/app", "expires_at": 4070908800000, "updated_at": 5000})
        self.assertEqual(card["origin"], {"kind": "chat", "session_id": "sess-1", "session_key": "key-1"})
        self.assertEqual((body["cards"][1]["kind"], body["cards"][1]["task"]), ("note", None))
        self.assertEqual([card["bot"] for card in self.get(bot="scout")["cards"]], ["scout"])
        self.assertEqual([card["bot"] for card in self.get(since="5000")["cards"]], ["scout"])
        self.assertEqual(self.choose(bot="scout").status_code, 200)
        self.assertEqual([card["id"] for card in self.get(state="open")["cards"]], ["note"])
        (answered,) = self.get(state="answered")["cards"]
        self.assertEqual(answered["choice"]["label"], "Ship it")

    def test_an_expired_card_reads_as_expired_and_a_get_changes_nothing(self):
        self.post(actions=TWO, expires_at=LATER)
        self.sql("UPDATE cards SET expires_at = 5")
        before = self.everything()
        self.assertEqual(self.get()["cards"][0]["state"], "expired")
        self.assertEqual(self.get(state="open")["cards"], [])
        self.assertEqual(self.get("/default/fix-login")["card"]["state"], "expired")
        self.assertEqual(self.everything(), before)
        self.assertEqual(before[0][0]["state"], "open")

    def test_at_most_100_cards_and_more_says_so(self):
        self.fill(100)
        self.assertEqual((len(self.get()["cards"]), self.get()["more"]), (100, False))
        self.fill(1, bot="scout")
        self.sql("UPDATE cards SET updated_at = 1 WHERE bot = 'scout'")
        body = self.get()
        self.assertEqual((len(body["cards"]), body["more"], body["cards"][0]["id"]), (100, True, "c99"))
        self.assertNotIn("scout", {card["bot"] for card in body["cards"]}, "the oldest change is the one left out")

    def test_bad_filters_are_a_400(self):
        for params in ({"state": "closed"}, {"state": ""}, {"bot": "-bad"}, {"bot": ""}, {"since": "yesterday"}, {"since": "-1"}, {"since": "9" * 30}):
            with self.subTest(params):
                self.assertError(self.http.get(f"{BASE}/cards", params=params), 400, "shape")

    def test_one_card_with_its_versions_and_lines(self):
        self.post(actions=TWO)
        self.send("reply", {"text": "Why now?"})
        self.post(title="Ship it on Friday?", actions=TWO, reply="Moved it.")
        self.choose(revision=2)
        body = self.get("/default/fix-login")
        self.assertEqual((body["card"]["title"], body["card"]["choice"]["label"], body["more"]), ("Ship it on Friday?", "Ship it", False))
        self.assertEqual([(version["revision"], version["title"]) for version in body["revisions"]],
                         [(1, "Ship the login fix?"), (2, "Ship it on Friday?")])
        self.assertEqual([(line["who"], line["text"]) for line in body["messages"]], [("person", "Why now?"), ("bot", "Moved it.")])
        self.assertError(self.http.get(f"{BASE}/cards/default/nope"), 404, "not_found")
        self.assertError(self.http.get(f"{BASE}/cards/-bad/nope"), 400, "shape")

    def test_one_card_sends_the_newest_100_versions_and_lines(self):
        self.post(actions=TWO)
        with closing(sqlite3.connect(self.meta.db_path())) as conn, conn:
            conn.executemany("INSERT INTO card_messages (bot, card, who, text, at) VALUES ('default', 'fix-login', 'person', ?, 1)",
                             [(str(number),) for number in range(101)])
        body = self.get("/default/fix-login")
        self.assertEqual((len(body["messages"]), body["messages"][0]["text"], body["messages"][-1]["text"], body["more"]), (100, "1", "100", True))


class StoreTest(ApiCase):
    """The person's words and the card's text stay out of every log line and every error, also when the store fails."""
    SECRET = [action("ship", "ZQLABEL-one", default=True), action("wait", "ZQLABEL-two")]

    def everything_logged(self, func):
        lines = []
        handler = logging.Handler(level=0)
        formatter = logging.Formatter()
        handler.emit = lambda record: lines.append(formatter.format(record))  # with the traceback, when there is one
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            return func(), "\n".join(lines)
        finally:
            root.removeHandler(handler)
            root.setLevel(level)

    def writes(self):
        return [self.choose(words="ZQWORDS", device="ZQDEVICE"), self.send("reply", {"text": "ZQREPLY"}), self.send("undelivered"),
                self.send("seen", {"revision": 1}), self.send("read")]

    def test_a_busy_store_is_503_after_short_waits_and_reading_still_works(self):
        self.post(actions=TWO)
        with closing(sqlite3.connect(self.meta.db_path(), isolation_level=None)) as holder:
            holder.execute("BEGIN EXCLUSIVE")
            with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                for response in self.writes():
                    self.assertError(response, 503, "store_busy")
            self.assertEqual({call.kwargs.get("timeout") for call in connect.call_args_list}, {self.cards.BUSY_SECONDS})
            self.assertEqual(len(self.get()["cards"]), 1)
        self.assertEqual(self.kinds(), ["offer"])

    def test_no_words_and_no_card_text_in_a_log_or_an_error_sentence(self):
        self.post(title="ZQTITLE", body="ZQBODY", actions=self.SECRET)

        def calls():
            answers = [self.choose(words="ZQWORDS" * 400), self.choose("ZQACTION"), self.choose(words=["ZQWORDS"]), self.choose(revision=9),
                       self.send("choice", "ZQWORDS"), self.send("choice", {"ZQFIELD": 1}), self.send("reply", ["ZQREPLY"]),
                       self.http.post(f"{BASE}/cards/default/fix-login/choice", content=b'{"words": "ZQWORDS'),
                       self.http.post(f"{BASE}/cards/default/fix-login/choice", content=b'ZQWORDS', headers={"content-type": "text/plain"})]
            answers += self.writes()
            return answers + [self.choose("wait", ID_2), self.http.get(f"{BASE}/cards"), self.http.get(f"{BASE}/cards/default/fix-login")]

        answers, log = self.everything_logged(calls)
        self.assertNotIn("ZQ", log)
        for response in answers:
            if response.status_code != 200:
                self.assertNotIn("ZQ", json.dumps(response.json().get("detail")), "the sentence of an error")
            if response.status_code not in (200, 409):  # a 409 carries the card or the choice on purpose
                self.assertNotIn("ZQ", response.text)

    def test_a_store_that_fails_with_the_words_in_its_message_logs_only_the_kind(self):
        self.post(title="ZQTITLE", body="ZQBODY", actions=self.SECRET)
        before = self.everything()
        for error in (RuntimeError("ZQWORDS ZQLABEL-one"), sqlite3.IntegrityError("ZQWORDS")):
            with mock.patch.object(self.cards, "_event", side_effect=error):
                response, log = self.everything_logged(lambda: self.choose(words="ZQWORDS"))
            self.assertError(response, 503, "store_unavailable")
            self.assertIn(type(error).__name__, log)
            self.assertNotIn("ZQ", log + response.text)
        self.assertEqual(self.everything(), before, "a failed write leaves nothing behind")

    def test_a_broken_store_is_503(self):
        self.empty_store().write_bytes(b"not a database" * 100)
        answers, log = self.everything_logged(lambda: self.writes() + [self.http.get(f"{BASE}/cards"), self.http.get(f"{BASE}/cards/default/x")])
        for response in answers:
            self.assertError(response, 503, "store_unavailable")
            self.assertNotIn("ZQ", response.text)
        self.assertNotIn("ZQ", log)

    def test_health_names_the_feature(self):
        body = self.http.get(f"{BASE}/health").json()
        self.assertEqual((body["api"], body["features"][-2:]), (9, ["cards", "account_switch"]))


if __name__ == "__main__":
    unittest.main()
