"""Work the plugin hands to another thread still runs for the bot that asked.

With more than one bot, Hermes keeps the bot's home and secrets in a ``contextvars`` context and refuses a secret read outside it. A new thread starts
with an empty context, so it has to be given a copy of the caller's. Hermes's own ``agent.secret_scope`` and ``hermes_constants`` run here; the provider
plugin is the fake one of ``test_quota_process_logins``, and every folder, key and header is invented.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_bot_context.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import ast
import contextvars
import os
import pathlib
import threading
import unittest
from unittest import mock

import test_delivery_watch as watching
import test_quota_process_logins as logins
from test_quota import json_response

ROOT = pathlib.Path(__file__).resolve().parent.parent
HEADERS = "ANTHROPIC_CUSTOM_HEADERS"
ROUNDS = 20


class BotsCase(logins.ProcessLoginsCase):
    """Hermes with several bots: its real fail-closed secret reads are on."""

    def setUp(self):
        super().setUp()
        from agent import secret_scope

        secret_scope.set_multiplex_active(True)
        self.addCleanup(secret_scope.set_multiplex_active, False)
        self.reads = []  # (the login's folder, the header its read got)
        self.enterContext(mock.patch.object(logins.CLI, "usage", self.read_login))

    def read_login(self, api_key):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.secret_scope import get_secret

        self.reads.append((os.path.basename(api_key), get_secret(HEADERS)))  # raises outside a bot's context, as the real provider plugin does
        used = {"a": 11.0, "b": 22.0, "c": 33.0}[os.path.basename(api_key)]
        return AccountUsageSnapshot(provider=logins.SLUG, source="fake", fetched_at=None, windows=(AccountUsageWindow("Current session", used),))

    def bot_home(self, name, *folders):
        home = self.root if name == "default" else os.path.join(self.root, "profiles", name)
        os.makedirs(home, exist_ok=True)
        self.store(*(self.login(f"{name}-{f}", self.folder(f), priority=n) for n, f in enumerate(folders)), home=home)
        return home

    def run_as(self, name, work, *args):
        """Run ``work`` as Hermes runs a request of this bot: its home and its secrets in a context of its own."""
        from agent.secret_scope import set_secret_scope
        from hermes_constants import set_hermes_home_override

        home = self.root if name == "default" else os.path.join(self.root, "profiles", name)

        def scoped():
            set_hermes_home_override(home)
            set_secret_scope({HEADERS: "x-bot: " + name}, profile_home=home)
            return work(*args)
        return contextvars.copy_context().run(scoped)

    @staticmethod
    def numbers(answer):
        return [(a["label"], a["state"], [w["used_percent"] for w in a["windows"]]) for a in answer["providers"][0]["accounts"]]


class QuotaTest(BotsCase):
    def test_every_login_of_the_bot_shows_its_own_numbers(self):
        self.bot_home("default", "a", "b")
        self.bot_home("scout", "c")
        answer = self.run_as("default", self.quota.build_answer, "default")
        self.assertEqual(self.numbers(answer), [("login-default-a", "ok", [11.0]), ("login-default-b", "ok", [22.0])])
        self.assertEqual(sorted(self.reads), [("a", "x-bot: default"), ("b", "x-bot: default")])
        self.assertEqual(self.numbers(self.run_as("scout", self.quota.build_answer, "scout")), [("login-scout-c", "ok", [33.0])])
        self.assertEqual(self.reads[2:], [("c", "x-bot: scout")])

    def test_the_thread_of_one_usage_read_runs_for_the_bot(self):
        snapshot, errors = self.run_as("scout", self.quota._fetch_snapshot, logins.SLUG, {"api_key": self.folder("c")})
        self.assertEqual((errors, self.reads), ([], [("c", "x-bot: scout")]))
        self.assertEqual(snapshot.windows[0].used_percent, 33.0)

    def test_the_litellm_row_uses_the_bots_own_key(self):
        """The key comes from the bot's own .env. In a process that serves both bots, a thread without the context reads the default bot's file instead."""
        self.bot_home("default")
        self.bot_home("scout")
        for name, home in (("default", self.root), ("scout", os.path.join(self.root, "profiles", "scout"))):
            pathlib.Path(home, ".env").write_text(f"HB_TEST_GATEWAY_KEY=sk-invented-key-of-{name}\n")
        self.model_cfg = {"providers": {"gateway": {"base_url": "https://llm.example.com/v1", "api_key": "${HB_TEST_GATEWAY_KEY}"}}}
        url = "https://llm.example.com/key/info"
        self.net.routes[url] = lambda _request: json_response({"key": "x", "info": {"spend": 1.0, "status": "active"}})
        self.run_as("scout", self.quota.build_answer, "scout")
        self.assertEqual([request.headers["authorization"] for request in self.net.calls(url)], ["Bearer sk-invented-key-of-scout"])

    def test_two_bots_at_the_same_moment_never_get_each_others_secret(self):
        self.bot_home("default", "a", "b")
        self.bot_home("scout", "c")
        for number in range(ROUNDS):
            self.quota.reset()  # or the second round would come from the cache
            self.reads.clear()
            gate, answers = threading.Barrier(2, timeout=10), {}

            def ask(name):
                gate.wait()
                answers[name] = self.quota.build_answer(name)
            threads = [threading.Thread(target=self.run_as, args=(name, ask, name)) for name in ("default", "scout")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
            self.assertEqual(sorted(self.reads), [("a", "x-bot: default"), ("b", "x-bot: default"), ("c", "x-bot: scout")], f"round {number}")
            self.assertEqual(self.numbers(answers["default"]), [("login-default-a", "ok", [11.0]), ("login-default-b", "ok", [22.0])])
            self.assertEqual(self.numbers(answers["scout"]), [("login-scout-c", "ok", [33.0])])


class WatcherTest(watching.WatchTestCase):
    def test_the_watcher_keeps_no_bots_context(self):
        """One thread follows the deliveries of every bot. The bot that happened to start it must not lend it its home or secrets."""
        from agent.secret_scope import current_secret_scope, set_secret_scope
        from hermes_constants import get_hermes_home_override, set_hermes_home_override

        seen, looked = [], threading.Event()

        def read(_home, _delivery_id):
            seen.append((get_hermes_home_override(), current_secret_scope()))
            looked.set()
        self.watch._read_delivery = read

        def as_bot():
            set_hermes_home_override("/invented/profiles/scout")
            set_secret_scope({HEADERS: "x-bot: scout"}, profile_home="/invented/profiles/scout")
            self.hook(result=watching.ack())
        contextvars.copy_context().run(as_bot)
        self.assertTrue(looked.wait(10), "the watcher did not look")
        self.assertEqual(set(seen), {(None, None)})


# -- every place that starts a thread -----------------------------------------------------------------------------------
# (file, function, call) -> why this one goes without the bot's context.
WITHOUT_CONTEXT = {
    ("quota.py", "_get_json", "threading.Thread"): "one GET with the URL and headers the caller has read; it asks Hermes for nothing",
    ("litellm.py", "_get_key_info", "threading.Thread"): "one GET with the address and key the caller has read; it asks Hermes for nothing",
    ("litellm.py", "read", "pool.map"): "each item holds its own address and key, read before; it asks Hermes for nothing",
    ("dashboard/plugin_api.py", "_fetch", "threading.Thread"): "one GET of the public catalog, without a login; it asks Hermes for nothing",
    ("delivery_watch.py", "_ensure_thread", "threading.Thread"): "one long-lived thread for the deliveries of every bot: it must not keep the context of the bot that started it",
}
HOW = ("a new thread does not run for the bot that asked: with several bots, Hermes then refuses its secrets or takes the default bot's home. Give each "
       "thread its own copy of the context: threading.Thread(target=contextvars.copy_context().run, args=(work, ...)), or "
       "pool.submit(contextvars.copy_context().run, work, ...) instead of pool.map. Two threads can't share one copy. If the thread asks Hermes for nothing, "
       "or serves all bots, add it to WITHOUT_CONTEXT in tests/test_bot_context.py with the reason.")
STARTERS = {"Thread": ("target", 1), "Timer": ("function", 1), "start_new_thread": ("function", 0), "submit": ("fn", 0), "run_in_executor": ("func", 1), "map": (None, None)}


def _is_own_copy(node):
    """Exactly ``contextvars.copy_context().run`` (or ``copy_context().run``), so that each start makes its own copy."""
    return node is not None and ast.unparse(node) in ("contextvars.copy_context().run", "copy_context().run")


def thread_starts(source):
    """``(function, call, line)`` of every thread start in ``source`` without its own copy of the context, and of every class built on ``Thread``. Found by name:
    ``Thread``, ``Timer``, ``start_new_thread`` (also under another name after ``import ... as``), and any ``.submit``, ``.map`` or ``.run_in_executor``.
    ``asyncio.to_thread`` is left alone: it copies the context itself."""
    tree, found = ast.parse(source), []
    renamed = {alias.asname: alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names if alias.asname}

    def called(node):
        if isinstance(node, ast.Attribute):
            return node.attr
        name = renamed.get(node.id, node.id) if isinstance(node, ast.Name) else None
        return name if name in ("Thread", "Timer", "start_new_thread") else None  # a plain map() or submit() is no pool's

    def walk(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.ClassDef) and any(called(base) in ("Thread", "Timer") for base in node.bases):
            found.append((function, f"class {node.name}", node.lineno))
        if isinstance(node, ast.Call) and called(node.func) in STARTERS:
            keyword, place = STARTERS[called(node.func)]
            work = None
            if keyword is not None:
                work = next((k.value for k in node.keywords if k.arg == keyword), node.args[place] if len(node.args) > place else None)
            if not _is_own_copy(work):
                found.append((function, ast.unparse(node.func), node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, function)
    walk(tree, "")
    return found


def plugin_files():
    for directory, subdirs, names in os.walk(ROOT):
        here = pathlib.Path(directory)
        subdirs[:] = sorted(d for d in subdirs if not d.startswith(".") and d != "__pycache__" and not (here == ROOT and d in ("tests", "scripts")))
        yield from (here / name for name in sorted(names) if name.endswith(".py"))


class EveryThreadTest(unittest.TestCase):
    def test_every_thread_gets_the_bots_context_or_is_listed_with_its_reason(self):
        files = list(plugin_files())
        self.assertTrue({ROOT / "quota.py", ROOT / "dashboard" / "plugin_api.py"} <= set(files), "the walk missed the plugin's files")
        listed = dict(WITHOUT_CONTEXT)
        wrong = []
        for path in files:
            name = path.relative_to(ROOT).as_posix()
            for function, call, line in thread_starts(path.read_text(encoding="utf-8")):
                if listed.pop((name, function, call), None) is None:  # popped: a second start in the same function needs its own look
                    wrong.append(f"{name}:{line} {call} in {function or 'the module'}")
        self.assertEqual(wrong, [], f"{'; '.join(wrong)}: {HOW}")
        self.assertEqual(sorted(listed), [], "listed in WITHOUT_CONTEXT, but no longer there: take it off the list")

    def test_the_scanner_finds_each_way_to_start_a_thread_without_the_context(self):
        for source in ("threading.Thread(target=work).start()", "Thread(None, work)", "from threading import Thread as T\nT(target=work)", "import threading as t\nt.Thread(target=work)",
                       "threading.Timer(5, work)", "_thread.start_new_thread(work, ())", "pool.submit(work, 1)", "pool.map(work, items)", "loop.run_in_executor(None, work)",
                       "class Mine(threading.Thread):\n    pass", "threading.Thread(target=lambda: work())",
                       "ctx = contextvars.copy_context()\npool.submit(ctx.run, work)",  # one copy for several threads: the second one fails
                       "pool.map(contextvars.copy_context().run, items)"):
            with self.subTest(source):
                self.assertEqual(len(thread_starts(source)), 1)

    def test_the_scanner_leaves_a_thread_with_its_own_copy_alone(self):
        for source in ("threading.Thread(target=contextvars.copy_context().run, args=(work,))", "pool.submit(contextvars.copy_context().run, work, 1, key=2)",
                       "threading.Timer(5, copy_context().run, (work,))", "loop.run_in_executor(None, contextvars.copy_context().run, work)",
                       "x: Dict[str, threading.Thread] = {}", "threading.current_thread()", "map(str, items)", "asyncio.to_thread(work)"):
            with self.subTest(source):
                self.assertEqual(thread_starts(source), [])


if __name__ == "__main__":
    unittest.main()
