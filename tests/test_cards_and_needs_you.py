"""The two ways a bot asks the person something don't touch each other's data: a "Needs you" answer goes to the kanban board, a card's to our own database.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_cards_and_needs_you.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import sqlite3
import unittest
from contextlib import closing

from test_needs_you import BoardsCase  # noqa: E402  (the shared fixture: a temp home with boards made by stock)


def dump(path):
    with closing(sqlite3.connect(path)) as conn:
        return list(conn.iterdump())


class SeparateTest(BoardsCase):
    def setUp(self):
        super().setUp()
        self.task = self.card("alpha", "Pick a colour", reason="Which colour?\nChoices: red | blue")
        self.cards = self.api.cards
        actions = [{"id": "red", "label": "Red", "default": True}, {"id": "blue", "label": "Blue"}]
        with self.cards._store(write=True) as conn:
            conn.execute("INSERT INTO cards VALUES ('default', 'colour', 1, 'Pick a colour', 'Which?', ?, '{\"kind\": \"none\"}', ?, NULL, 'open', NULL, 1, 1)",
                         (self.cards._dump(actions), self.cards._dump({"board": "alpha", "id": self.task})))
        self.board, self.store = self.kb.kanban_db_path("alpha"), self.api.ticket_meta.db_path()

    def test_an_answer_to_a_waiting_ticket_leaves_the_cards_alone(self):
        before = dump(self.store)
        self.assertEqual([item["id"] for item in self.needs.list_items()["items"]], [self.task])
        self.needs.answer("alpha", self.task, "red")
        self.assertEqual(self.needs.list_items()["items"], [])
        self.assertEqual(dump(self.store), before)

    def test_an_answer_to_a_card_about_that_ticket_leaves_the_board_alone(self):
        before = dump(self.board)
        choice = self.cards.app_choose("default", "colour", {"action": "red", "interaction_id": "press-0001", "revision": 1, "via": "ticket"}, 5)["choice"]
        self.assertEqual(choice["label"], "Red")
        self.assertEqual(dump(self.board), before)
        self.assertEqual([item["id"] for item in self.needs.list_items()["items"]], [self.task], "the ticket still waits")


if __name__ == "__main__":
    unittest.main()
