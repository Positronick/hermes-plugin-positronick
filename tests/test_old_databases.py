"""A database an older version made opens with nothing lost.

``old_databases/<version>.sql`` is the dump of a database that version's own code made, with at least one row in every table it had. 0.6.0, 0.8.2 and
0.9.0 have the same tables; 0.11.1 no longer makes the one of the features it removed, and the first builds that called themselves 0.6.0 did not have it
yet (schema version 5). The others are at 6; 0.12.0 added 7 (the cards) and the account tables. This version adds the shared login reads, without a step.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_old_databases.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import os
import pathlib
import sqlite3
import sys
import unittest
from contextlib import closing

os.environ.setdefault("POSITRONICK_PROXY", "off")

from test_cards import ROOT, TWO, CardCase, load_module  # noqa: E402  (the shared fixture: temp home, the plugin, its card tools)

DUMPS = {path.stem: path for path in sorted((ROOT / "tests" / "old_databases").glob("*.sql"))}
OURS = {"cards", "card_messages", "card_events", "account_moves", "quota_seen", "account_rules", "login_reads", "login_reads_salt"}


def contents(path):
    """``{table: (columns, rows)}`` of everything in the file, read without our own code."""
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        tables = [name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {name: ([column[1] for column in conn.execute(f'PRAGMA table_info("{name}")')], conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall())
                for name in tables}


class OldDatabaseTest(CardCase):
    def setUp(self):
        super().setUp()
        self.api = load_module("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
        self.path = pathlib.Path(self.meta.db_path()).resolve()

    def opened(self, version):
        """The old database in this home, before and after this version opened it. ``steps.db`` is a file of the removed features."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for file in self.path.parent.glob("data.db*"):
            file.unlink()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(DUMPS[version].read_text())
        self.steps = self.path.with_name("steps.db")
        self.steps.write_bytes(b"left alone")
        before = contents(self.path)
        self.meta.init_db()
        return before, contents(self.path)

    def test_every_row_and_column_is_still_there(self):
        self.assertEqual(set(DUMPS), {"0.6.0-first", "0.6.0", "0.8.2", "0.9.0", "0.11.1", "0.12.0"})
        for version in DUMPS:
            with self.subTest(version):
                before, after = self.opened(version)
                self.assertEqual([name for name, (_, rows) in before.items() if not rows], [], "the dump has a row in every table")
                self.assertEqual(before.pop("schema_version")[1], [(v,) for v in range(1, {"0.6.0-first": 6, "0.12.0": 8}.get(version, 7))])
                self.assertEqual(after.pop("schema_version")[1], [(v,) for v in range(1, 8)])
                self.assertEqual({name: after.get(name) for name in before}, before)
                self.assertEqual({name: rows for name, (_, rows) in after.items() if name not in before}, dict.fromkeys(OURS - set(before), []))
                self.assertEqual(self.steps.read_bytes(), b"left alone")
                again = contents(self.path)
                self.meta.init_db()
                self.assertEqual(contents(self.path), again, "a second open changes nothing")

    def test_the_old_rows_are_read_and_the_new_tables_are_used(self):
        for version in DUMPS:
            with self.subTest(version):
                self.opened(version)
                self.assertEqual({row["task_id"]: (row["size"], row["due"], row["milestone"]) for row in self.meta.export_items()},
                                 {"t_one": ("M", "2027-01-31", True), "t_two": ("", None, None)})
                pins = self.api.pins.export_pins()
                self.assertEqual([(pin["message_uid"], pin["note"], pin["deleted_at"] is None) for pin in pins["pins"]], [("m1", "keep", True), ("m2", None, False)])
                self.assertIs(self.api.pins.get_keep("chat-a"), True)
                proxy = self.api.proxy_settings.list_settings()
                self.assertEqual((proxy["global"]["base_url"], proxy["bots"]["scout"]["enabled"]), ("http://127.0.0.1:3456", False))
                self.assertTrue(self.plugin.app_chats.is_app_chat("chat-a"))
                self.assertTrue(self.plugin.plan_mode.is_on("chat-a") and self.plugin.plan_mode.is_on("chat-b"))
                kept = contents(self.path)
                self.assertTrue(self.post(actions=TWO)["ok"])
                self.api.account_rules.put_rules("global", {"tickets": False})
                after = contents(self.path)
                self.assertEqual({name: len(after[name][1]) - len(kept[name][1]) for name in ("cards", "account_rules")}, {"cards": 1, "account_rules": 1})
                self.assertEqual({name: after[name] for name in kept if name not in OURS}, {name: kept[name] for name in kept if name not in OURS})


if __name__ == "__main__":
    unittest.main()
