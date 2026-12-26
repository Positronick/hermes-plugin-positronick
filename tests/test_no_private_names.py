"""No text file of this public repo names a maintainer, their bots, their machines, or a card of their private board.

The words are written in rot13 below, so that this file neither shows them nor fails on itself.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_no_private_names.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import codecs
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _plain(word):
    return codecs.decode(word, "rot13")


PERSON, BOTS, FOLDERS = _plain("avpx"), [_plain("zhfb"), _plain("qnarry")], [_plain("urezrf-grnz"), _plain("_fpengpu")]
RULES = (
    # Not inside a longer word: the plugin's own name ends in the person's.
    (re.compile(rf"(?<![A-Za-z]){PERSON}(?![a-z])", re.I), "leave the person out and keep the reason; in test data write alice"),
    (re.compile("|".join(BOTS), re.I), "leave the bot out; in test data write alice or bob"),
    (re.compile(r"\bt_[0-9a-f]{8}\b"), "write the reason, not the card; in test data write an id like t_example1"),
    (re.compile("|".join(FOLDERS)), "name only files that are in this repo"),
    (re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"), "a private network address: write 127.0.0.1 or 192.168.1.5"),
)


def private_names(text):
    """``(line number, what was found, what to write instead)`` for every hit in ``text``."""
    return [(number, match.group(), instead) for number, line in enumerate(text.splitlines(), 1) for pattern, instead in RULES for match in pattern.finditer(line)]


def files(root):
    """The files git tracks under ``root``. Where git does not answer or tracks nothing there (an unpacked archive): every file outside hidden directories, but not a worktree's ``.git`` file."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # a git hook sets these, and they name another tree
    try:
        listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], env=env, capture_output=True, timeout=60)
        names = os.fsdecode(listed.stdout).split("\0")[:-1] if listed.returncode == 0 else []
    except OSError:  # no git on this machine
        names = []
    if names:
        return [path for path in (root / name for name in names) if path.is_file()]
    found = []
    for directory, subdirs, names in os.walk(root):
        subdirs[:] = [d for d in subdirs if not d.startswith(".") and d != "__pycache__"]
        found += [pathlib.Path(directory) / name for name in names if name != ".git"]
    return found


def report(root):
    """One ``file:line`` text per hit in the text files under ``root``."""
    lines = []
    for path in sorted(files(root)):
        data = path.read_bytes()
        if b"\0" not in data:  # not a text file
            lines += [f"{path.relative_to(root)}:{number}: {found!r}: {instead}" for number, found, instead in private_names(data.decode("utf-8", "replace"))]
    return lines


class NoPrivateNamesTest(unittest.TestCase):
    def test_no_text_file_of_the_repo_holds_a_private_name_or_a_card_id(self):
        self.assertIn(ROOT / "README.md", files(ROOT))
        self.assertIn(ROOT / "tests" / "_live_home_guard.py", files(ROOT))
        hits = report(ROOT)
        self.assertEqual(hits, [], "\n" + "\n".join(hits))

    def test_each_rule_finds_its_word_and_leaves_its_neighbours_alone(self):
        card = "t_" + "0123abcd"
        for text in (f"{PERSON.title()}'s phone", f"/Users/{PERSON}/x", f"a_{PERSON}_shaped", *BOTS, *(b.title() for b in BOTS), f"({card}, x)", *FOLDERS, "100." + "98.1.2"):
            with self.subTest(text):
                self.assertEqual([number for number, _, _ in private_names("fine\n" + text)], [2])
        for text in ("positronick", "Positronick", PERSON + "name", card + "0", "t_example1", "1100." + "98.1.2", "100.20.1.2", "a scratch directory"):
            with self.subTest(text):
                self.assertEqual(private_names(text), [])

    def test_it_also_reads_a_tree_that_git_does_not_track(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "docs").mkdir()
            (root / "docs" / "a.md").write_text(f"one\nfor {PERSON.title()}\n")
            (root / "image.bin").write_bytes(b"\0" + PERSON.encode())
            self.assertEqual([line.split(": ")[0] for line in report(root)], ["docs/a.md:2"])


if __name__ == "__main__":
    unittest.main()
