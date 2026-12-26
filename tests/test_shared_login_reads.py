"""One read per Claude Code login in five minutes, however many bots share it, also when each bot has a process of its own.

The bots here are real processes or second copies of ``quota.py`` with a memory of their own; they share only the plugin's database. Stock's own config, login
list and provider lookup run. The provider plugin is the fake one of ``test_quota_process_logins``: no program is started, every folder and header is invented.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_shared_login_reads.py' -v
With CLAUDE_PROVIDER_PLUGIN=<folder of Hermes's claude-subscription-directsdk plugin>, ``RealProviderPluginTest`` runs too.
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from unittest import mock

import test_quota_process_logins as logins
from test_quota_process_logins import CLI, SLUG

ROOT = pathlib.Path(__file__).resolve().parent.parent
HEADERS = "ANTHROPIC_CUSTOM_HEADERS"
SECRET = "x-team: invented-header-secret"
# What a bot can set about a login of its own, beside its list.
BESIDE = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY")
REAL_PLUGIN = os.environ.get("CLAUDE_PROVIDER_PLUGIN", "")

# One bot in a process of its own. A line on stdin is the time at which it is asked; it answers with the accounts. Every read of a login is one line in the file
# argv[2], and lasts argv[3] seconds.
BOT = r'''
import datetime, json, os, sys, time
sys.path[:0] = [sys.argv[1], os.path.join(sys.argv[1], "tests")]
import _live_home_guard
from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
from providers import register_provider
from providers.base import ProviderProfile
import quota
SLUG, log, lasts = "claude-fake-cli", sys.argv[2], float(sys.argv[3])
class Fake(ProviderProfile):
    def fetch_account_usage(self, *, base_url=None, api_key=None):
        with open(log, "a") as out:
            out.write(os.path.basename(api_key) + "\n")
        time.sleep(lasts)
        return AccountUsageSnapshot(provider=SLUG, source="fake", fetched_at=datetime.datetime.now(datetime.timezone.utc),
                                    windows=(AccountUsageWindow("Current session", {"a": 11.0, "b": 22.0}[os.path.basename(api_key)]),))
register_provider(Fake(name=SLUG, display_name="Fake", base_url="process://" + SLUG, auth_type="external_process", process_command="no-such-program"))
quota._read_config = lambda: {"model": {"provider": SLUG}}
quota.ticket_meta.connect().close()
print("ready", flush=True)
for line in sys.stdin:
    for memory in (quota._entries, quota._row_cache, quota._process_reads, quota._attempted):
        memory.clear()  # each question is one of a new process; only the database remembers
    at = float(line)
    time.sleep(max(0.0, at - time.time()))
    row = quota._provider("bot", "anthropic", False)
    print(json.dumps([[a["label"], a["state"], [w["used_percent"] for w in a["windows"]], a["reason"], a["as_of"]] for a in row["accounts"]]), flush=True)
'''


class SharedCase(logins.ProcessLoginsCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ))
        for name in (HEADERS, "ANTHROPIC_BASE_URL", "CLAUDE_SUBSCRIPTION_DIRECTSDK_PROXY_AUTH", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            os.environ.pop(name, None)
        self.a, self.b = self.folder("a"), self.folder("b")
        CLI.answers = {self.a: 11.0, self.b: 22.0}

    def copy(self, name="other"):
        """``quota.py`` once more, as another process would hold it: its own memory, the same database."""
        spec = importlib.util.spec_from_file_location(f"{name}_quota", ROOT / "quota.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(module)
        self.addCleanup(sys.modules.pop, f"{name}_ticket_meta", None)
        module._clock, module._read_config = self.clock, lambda: self.model_cfg
        return module

    def bot(self, name, *folders):
        home = self.use_bot(name)
        self.store(*(self.login(os.path.basename(f), f, priority=n) for n, f in enumerate(folders)), home=home)

    def ask(self, module, name):
        self.use_bot(name)
        return [(a["label"], a["state"], [w["used_percent"] for w in a["windows"]][:1], a["reason"]) for a in module._provider(name or "default", "anthropic", False)["accounts"]]

    def database(self):
        return pathlib.Path(self.quota.ticket_meta.db_path())

    def listed(self, ref):
        """What names this login for the memory and the shared table."""
        return self.quota._listed_login(self.quota._process_login(ref, "")[1], ref)

    def rows(self):
        return self.quota.ticket_meta.read_rows("login_reads")

    A = ("login-a", "ok", [11.0], None)
    B = ("login-b", "ok", [22.0], None)


class OneReadTest(SharedCase):
    def test_seven_bots_with_a_memory_of_their_own_read_each_login_once(self):
        bots = {f"bot{i}": self.copy(f"copy{i}") for i in range(7)}
        for name in bots:
            self.bot(name, self.a, self.b)
        first = self.quota._iso(self.clock.now)
        self.assertEqual(self.ask(bots["bot0"], "bot0"), [self.A, self.B])
        self.clock.advance(5)  # the others come later, and still show the time of the read
        for _ in range(29):
            for name, module in bots.items():
                self.assertEqual(self.ask(module, name), [self.A, self.B])
                self.assertEqual({a["as_of"] for a in module._entries[(name, "anthropic")].result["accounts"]}, {first}, "the time of the read, not of the answer")
            self.clock.advance(10)
        self.assertEqual(sorted(CLI.asked), [self.a, self.b])
        self.clock.advance(10)
        for name, module in bots.items():
            self.assertEqual(self.ask(module, name), [self.A, self.B])
        self.assertEqual(sorted(CLI.asked), [self.a, self.a, self.b, self.b], "and once more after 300 s")

    def test_a_failed_read_is_not_repeated_by_the_next_bot(self):
        other = self.copy()
        self.bot("one", self.a)
        self.bot("two", self.a)
        CLI.answers = {self.a: RuntimeError("down")}
        failed = [("login-a", "unknown", [], "Claude usage not readable: RuntimeError.")]
        self.assertEqual((self.ask(self.quota, "one"), self.ask(other, "two")), (failed, failed))
        self.assertEqual(CLI.asked, [self.a])

    def test_while_another_bot_reads_it_says_so_and_the_next_poll_has_the_numbers(self):
        other, hang = self.copy(), threading.Event()
        self.addCleanup(hang.set)
        self.bot("two", self.a)
        self.bot("one", self.a)
        CLI.answers = {self.a: hang}
        first = threading.Thread(target=lambda: self.quota._provider("one", "anthropic", False), daemon=True)
        first.start()
        end = time.monotonic() + 5
        while not CLI.asked and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.ask(other, "two"), [("login-a", "unknown", [], "Being read right now.")])
        hang.set()
        first.join(10)
        self.assertEqual(self.ask(other, "two"), [("login-a", "ok", [77.0], None)], "at the next poll, not five minutes later")
        self.assertEqual(CLI.asked, [self.a])

    def test_a_read_that_comes_back_after_a_newer_claim_writes_nothing(self):
        self.bot("one", self.a)
        self.ask(self.quota, "one")
        row = self.rows()[0]
        shared = self.quota._SharedReads(self.quota._route_material(SLUG, self.model_cfg), "tag")
        login = self.listed(self.a)
        shared.save(login, "an older claim", None, {"windows": [{"id": "x"}], "plan": None, "at": self.clock.now})
        shared.save(login, "an older claim", "an older failure")
        self.assertFalse(shared.off)
        self.assertEqual(self.rows()[0], row)


class NoMixUpTest(SharedCase):
    def test_a_bot_sees_only_the_logins_it_lists(self):
        other = self.copy()
        self.bot("both", self.a, self.b)
        self.bot("only-a", self.a)
        self.assertEqual(self.ask(self.quota, "both"), [self.A, self.B])
        self.assertEqual(self.ask(other, "only-a"), [self.A])
        self.assertNotIn("22.0", repr((other._row_cache, other._entries["only-a", "anthropic"].result)))

    def different_ways_do_not_share(self, change):
        """``change(True)`` gives the second bot another way to the same folder, ``change(False)`` the first one's. Both in two processes and inside one."""
        for module in (self.copy(), self.quota):
            with self.subTest("one process" if module is self.quota else "two processes"):
                self.quota.reset()
                CLI.asked.clear()
                CLI.answers = {self.a: 11.0}
                self.bot("one", self.a)
                self.bot("two", self.a)
                change(False)
                self.assertEqual(self.ask(self.quota, "one"), [self.A])
                change(True)
                CLI.answers = {self.a: 55.0}
                self.assertEqual(self.ask(module, "two"), [("login-a", "ok", [55.0], None)])
                change(False)
                self.assertEqual(self.ask(self.quota, "one"), [self.A])
                self.assertEqual(CLI.asked, [self.a, self.a])

    def two_lists(self, first, second, numbers, asked):
        """Two bots list these two references: the numbers each shows, twice, and the reads it takes. Both in two processes and inside one."""
        for module in (self.copy(), self.quota):
            with self.subTest("one process" if module is self.quota else "two processes", second=second):
                self.quota.reset()
                CLI.asked.clear()
                for name, ref in (("one", first), ("two", second)):
                    self.store(self.login(name, ref), home=self.use_bot(name))
                for _ in range(2):
                    self.assertEqual([self.ask(self.quota, "one"), self.ask(module, "two")], [[("login-one", "ok", [numbers[0]], None)], [("login-two", "ok", [numbers[1]], None)]])
                self.assertEqual(CLI.asked, asked)
                ids = {source._entries[name, "anthropic"].result["accounts"][0]["id"] for source, name in ((self.quota, "one"), (module, "two"))}
                self.assertEqual(len(ids), 1, "one account id")

    def test_two_paths_to_one_folder_do_not_share(self):
        """On macOS Claude Code names its Keychain item after the text of the path, so they can be two accounts, though they are one ``id``."""
        path = self.a[len(logins.PREFIX):]
        os.symlink(path, path + "-link")
        for other in (path + "-link", path + "/", path.replace("/folders/", "/folders/./")):
            second = logins.PREFIX + other
            CLI.answers = {self.a: 11.0, second: 22.0}
            self.two_lists(self.a, second, (11.0, 22.0), [self.a, second])

    def test_the_same_path_shares_also_when_written_from_the_home_folder(self):
        os.environ["HOME"] = self.root
        path = self.a[len(logins.PREFIX):]
        for other in (path, f"  {path} ", "~" + path[len(self.root):]):
            self.two_lists(self.a, logins.PREFIX + other, (11.0, 11.0), [self.a])

    def test_a_path_that_is_no_valid_text_has_a_name_too(self):
        """On Linux a symlink can have such a name, while the folder it leads to has a good one."""
        names = {self.quota._listed_login("proc:x", logins.PREFIX + path) for path in ("/invented/a", "/invented/a\udcff", "/invented/a\udcfe")}
        self.assertEqual(len(names), 3)

    def test_other_headers_do_not_share(self):
        self.different_ways_do_not_share(lambda other: os.environ.__setitem__(HEADERS, "x-org: two" if other else "x-org: one"))

    def test_a_variable_that_can_change_a_read_does_not_share(self):
        """One of each kind, in the spelling a person may use, and one nobody has heard of."""
        for name in ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", "CLAUDE_INVENTED_SWITCH", "ANTHROPIC_INVENTED", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS",
                     "SSL_CERT_FILE", "DISABLE_INVENTED", "AWS_PROFILE", "GOOGLE_INVENTED", "VERTEX_INVENTED", "CLOUD_ML_REGION", "NO_PROXY", "no_proxy", "Invented_Proxy",
                     "REQUESTS_CA_BUNDLE", "INVENTED_CA_CERT", "USE_LOCAL_OAUTH", "USE_STAGING_OAUTH", "use_invented_oauth", "HOME", "USER", "USERNAME", "PATH"):
            with self.subTest(name):
                old = os.environ.get(name)
                try:
                    self.different_ways_do_not_share(lambda other: os.environ.__setitem__(name, "/invented/two" if other else "/invented/one"))
                finally:
                    os.environ.pop(name, None) if old is None else os.environ.__setitem__(name, old)

    def test_a_variable_that_is_set_but_empty_does_not_share(self):
        """The provider plugin asks whether ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`` is there, not what it says."""
        name = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
        os.environ.pop(name, None)
        self.different_ways_do_not_share(lambda other: os.environ.__setitem__(name, "") if other else os.environ.pop(name, None))

    def test_the_bots_own_secrets_and_the_process_both_count(self):
        from agent import secret_scope

        def scoped(module, name, secrets):
            token = secret_scope.set_secret_scope(secrets)
            try:
                return self.ask(module, name)
            finally:
                secret_scope.reset_secret_scope(token)
        cases = {"over the process": ({}, {"CLAUDE_INVENTED": "two"}, "one"), "two values": ({"CLAUDE_OTHER": "one"}, {"CLAUDE_OTHER": "two"}, "one"), "one bot only": ({"claude_other": "one"}, {}, "one"),
                 "the same, in another process": ({"CLAUDE_INVENTED": "own"}, {"CLAUDE_INVENTED": "own"}, "two")}
        for n, (what, (first, second, process)) in enumerate(cases.items()):
            with self.subTest(what):
                os.environ["CLAUDE_INVENTED"] = "one"
                self.quota.reset()
                CLI.asked.clear()
                self.bot("one", self.a)
                self.bot("two", self.a)
                scoped(self.quota, "one", first)
                os.environ["CLAUDE_INVENTED"] = process
                scoped(self.copy(f"other{n}"), "two", second)
                self.assertEqual(CLI.asked, [self.a, self.a])

    def test_a_setting_that_can_change_a_read_does_not_share(self):
        """A name we know, one we don't, and every box of the config that can hold one."""
        def settings(box):
            return {"model": {"provider": SLUG}, "plugins": {"entries": {SLUG: {"settings": box}}}}

        cases = {"known": lambda v: settings({"upstream_ca_file": v}), "invented": lambda v: settings({"tenant": v}),
                 "switch": lambda v: settings({"invented_switch": v == "two"}), "empty": lambda v: settings({"tenant": ""} if v == "two" else {}),
                 "model": lambda v: {"model": {"provider": SLUG, "invented": v}},
                 "fallback": lambda v: {"model": {"provider": SLUG}, "fallback_model": [{"provider": SLUG, "invented": v}]},
                 "fallback list": lambda v: {"model": {"provider": SLUG}, "fallback_providers": [{"provider": SLUG, "invented": v}]},
                 "provider": lambda v: {"model": {"provider": SLUG}, "providers": {SLUG: {"invented": v}}}}
        for what, config in cases.items():
            with self.subTest(what):
                self.different_ways_do_not_share(lambda other: setattr(self, "model_cfg", config("two" if other else "one")))

    def test_another_address_does_not_share(self):
        def model(other):
            self.model_cfg = {"model": {"provider": SLUG, "base_url": "https://two.example.com" if other else "process://" + SLUG}}

        def setting(other):
            self.model_cfg = {"model": {"provider": SLUG}, "plugins": {"entries": {SLUG: {"settings": {"upstream_url": "https://two.example.com"} if other else {}}}}}

        def provider(other):
            self.model_cfg = {"model": {"provider": SLUG}, "providers": {SLUG: {"options": {"extra_headers": {"x-org": "two"}}} if other else {}}}

        def proxy(other):
            os.environ["HTTPS_PROXY"] = "http://two.example.com:8080" if other else ""
        for change in (model, setting, provider, proxy):
            with self.subTest(change.__name__):
                self.different_ways_do_not_share(change)

    def test_what_cannot_change_a_read_does_share(self):
        """Two bots differ in their home, chat tokens, model and the plugin's harmless settings, or the shared read would hardly ever happen."""
        other = self.copy()
        self.bot("one", self.a)
        self.bot("two", self.a)
        os.environ.update(TELEGRAM_BOT_TOKEN="1", SLACK_APP_TOKEN="1", OPENAI_API_KEY="1", TERMINAL_CWD="/invented/one")
        self.model_cfg = {"model": {"provider": SLUG, "default": "one", "base_url": "process://" + SLUG}}
        self.ask(self.quota, "one")
        os.environ.update(TELEGRAM_BOT_TOKEN="2", SLACK_APP_TOKEN="2", OPENAI_API_KEY="2", TERMINAL_CWD="/invented/two")
        harmless = {"max_concurrent": 2, "claude_code_telemetry": True, "extra_usage": "stop", "extra_usage_allowed_until": "2030-01-01", "extra_usage_reserve_percent": "97"}
        self.model_cfg = {"model": {"provider": SLUG, "default": "two", "model": "two", "context_length": 1000, "max_tokens": 10}, "providers": {SLUG: {"default_model": "two"}},
                          "fallback_providers": [{"provider": SLUG, "model": "three"}, {"provider": "openrouter", "model": "x", "base_url": "https://elsewhere.example.com"}],
                          "plugins": {"entries": {SLUG: {"settings": harmless}}}}
        self.assertEqual(self.ask(other, "two"), [self.A])
        self.assertEqual(CLI.asked, [self.a])

    def test_the_login_a_bot_has_beside_its_list_counts_only_where_it_can_matter(self):
        """The Claude Code provider plugin takes these away or replaces them when it reads a folder of the list (``RealProviderPluginTest``). Of another one we don't know."""
        known = "claude-subscription-directsdk-experimental"
        config = {"model": {"provider": known}}
        way = self.quota._route_material(known, config)
        self.assertIsNotNone(way)
        for name in BESIDE:
            with self.subTest(name), mock.patch.dict(os.environ, {name: "invented"}):
                self.assertEqual(self.quota._route_material(known, config), way)
                self.different_ways_do_not_share(lambda other: os.environ.__setitem__(name, "two" if other else "one"))
        self.assertEqual(self.quota._route_material(known, {**config, "plugins": {"entries": {known: {"settings": {"claude_config_dir": "/invented"}}}}}), way)

    def test_what_reaches_a_read_of_the_known_plugin_counts(self):
        """Only the logins of ``BESIDE`` are left out for it, not the headers, the address or a switch."""
        known = "claude-subscription-directsdk-experimental"
        way = self.quota._route_material(known, {})
        for name in (HEADERS, "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "USE_STAGING_OAUTH"):
            with self.subTest(name), mock.patch.dict(os.environ, {name: "invented"}):
                self.assertNotIn(self.quota._route_material(known, {}), (way, None))

    def test_a_bot_whose_secrets_cannot_be_listed_shares_nothing(self):
        """Hermes serves another bot, and no secrets of that bot are at hand: the variables we can see are not its own."""
        self.assertIsNotNone(self.quota._route_material(SLUG, self.model_cfg))
        with mock.patch("agent.secret_scope.serves_routed_profile", return_value=True):
            self.assertIsNone(self.quota._route_material(SLUG, self.model_cfg))
        with mock.patch("agent.secret_scope.current_secret_scope", side_effect=RuntimeError("no")):
            self.assertIsNone(self.quota._route_material(SLUG, self.model_cfg))

    def test_a_bot_whose_way_cannot_be_told_shares_nothing(self):
        other = self.copy()
        self.bot("one", self.a)
        self.bot("two", self.a)
        self.ask(self.quota, "one")
        with mock.patch("agent.secret_scope.get_secret", side_effect=RuntimeError("refused")):
            self.assertEqual(self.ask(other, "two"), [self.A])
        self.assertEqual(CLI.asked, [self.a, self.a])
        self.assertEqual(len(self.rows()), 1)

    def test_the_database_holds_nothing_private(self):
        import hashlib
        os.environ[HEADERS] = SECRET
        self.model_cfg = {"model": {"provider": SLUG, "base_url": "https://gateway.example.com/v1"}}
        self.use_bot(None)
        self.store(self.login("a", self.a, label=logins.EMAIL))
        self.ask(self.quota, None)
        self.assertEqual(len(self.rows()), 1)
        stored = b"".join(p.read_bytes() for p in self.database().parent.glob("data.db*"))
        path = self.a[len(logins.PREFIX):]
        for secret in (SECRET, "invented-header-secret", path, "gateway.example.com", logins.EMAIL):
            self.assertNotIn(secret.encode(), stored)
            self.assertNotIn(hashlib.sha256(secret.encode()).hexdigest()[:16].encode(), stored)
        memory = repr((self.quota._row_cache, self.quota._process_reads))
        self.assertNotIn(path, memory)
        for text in (path.encode(), self.listed(self.a)):
            self.assertNotIn(hashlib.sha256(text).hexdigest()[:16].encode(), stored + memory.encode())
        name = self.rows()[0]["login"]
        self.assertRegex(name, r"^[0-9a-f]{32}$")
        with closing(self.quota.ticket_meta.connect()) as conn, conn:
            conn.execute("UPDATE login_reads_salt SET salt = ?", (b"another salt 123",))
        shared = self.quota._SharedReads(self.quota._route_material(SLUG, self.model_cfg), "tag")
        self.assertNotEqual(shared._name(self.listed(self.a)), name, "the name hangs on the salt")


@unittest.skipUnless(REAL_PLUGIN, "set CLAUDE_PROVIDER_PLUGIN to the folder of Hermes's Claude Code provider plugin")
class RealProviderPluginTest(SharedCase):
    """The proof for the names ``quota.py`` leaves out: the real provider plugin starts a stand-in for ``claude``, which writes down the variables it got."""

    def child(self, ref=None, **variables):
        """The variables ``claude`` gets when the plugin reads this login of the list (else the folder ``a``), in a process of its own."""
        program, out = os.path.join(self.root, "claude"), os.path.join(self.root, "child.json")
        pathlib.Path(program).write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                                         "if '--version' in sys.argv: sys.exit(print('9.9.9 (Claude Code)'))\n"
                                         f"json.dump(dict(os.environ), open({out!r}, 'w'))\n")
        os.chmod(program, 0o755)
        env = {k: v for k, v in os.environ.items() if k not in BESIDE}
        env.update(HERMES_HOME=self.home, HOME=self.root, CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND=program, **variables)
        code = ("import sys; sys.path[:0] = [sys.argv[1]]\n"
                "import directsdk_setup as d\n"
                "d.fetch_usage(login=d.pool_login(sys.argv[2]))\n")
        done = subprocess.run([sys.executable, "-c", code, REAL_PLUGIN, ref or self.a], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        with open(out) as handle:
            got = json.load(handle)
        os.unlink(out)
        for name in ("ANTHROPIC_BASE_URL", "PWD", "TMPDIR"):  # a port and a folder that are new for each read
            got.pop(name, None)
        return got

    def test_a_login_beside_the_list_never_reaches_the_read_of_a_folder_of_the_list(self):
        plain = self.child()
        self.assertEqual(plain["CLAUDE_CONFIG_DIR"], self.a[len(logins.PREFIX):])
        self.assertNotEqual(self.child(CLAUDE_INVENTED="x"), plain, "this test sees a variable that does get through")
        for name in BESIDE:
            with self.subTest(name):
                self.assertEqual(self.child(**{name: self.b[len(logins.PREFIX):] if name.endswith("_DIR") else "sk-ant-oat-invented"}), plain)
        with self.subTest("the setting"):
            config = {"plugins": {"entries": {"claude-subscription-directsdk-experimental": {"settings": {"claude_config_dir": self.b[len(logins.PREFIX):]}}}}}
            pathlib.Path(self.home, "config.yaml").write_text(json.dumps(config))
            self.assertEqual(self.child(), plain)

    def test_the_path_that_decides_who_shares_is_the_one_claude_gets(self):
        path = self.a[len(logins.PREFIX):]
        os.symlink(path, path + "-link")
        with mock.patch.dict(os.environ, HOME=self.root):  # as ``child`` has it
            for text in (path, f" {path} ", path + "/", path + "-link", path.replace("/folders/", "/folders/.//"), "~" + path[len(self.root):], "~/" + path[len(self.root):]):
                with self.subTest(text):
                    ref = logins.PREFIX + text
                    self.assertEqual(self.listed(ref).decode().split("\n", 1)[1], self.child(ref)["CLAUDE_CONFIG_DIR"])


class TroubleTest(SharedCase):
    def test_a_clock_set_back_an_hour_blocks_a_login_for_five_minutes_at_most(self):
        other = self.copy()
        self.bot("one", self.a)
        self.bot("two", self.a)
        self.ask(self.quota, "one")
        self.clock.advance(-3600)
        self.assertEqual(self.ask(other, "two"), [("login-a", "unknown", [], "Not read: it was asked less than 5 minutes ago.")])
        self.clock.advance(150)
        self.ask(other, "two")
        self.assertEqual(CLI.asked, [self.a])
        self.clock.advance(150)
        self.assertEqual(self.ask(other, "two"), [self.A])
        self.assertEqual(CLI.asked, [self.a, self.a])

    def broken(self, spoil):
        other = self.copy()
        self.bot("one", self.a)
        self.bot("two", self.a)
        self.ask(self.quota, "one")
        undo = spoil(self.database())
        try:
            for wait in (0, 100):  # the second time inside the 300 s: this process's own memory holds the floor
                self.clock.advance(wait)
                other._entries.clear()
                began = time.monotonic()
                with self.assertLogs("positronick.quota", "WARNING") as logs:
                    self.assertEqual(self.ask(other, "two"), [self.A])
                    other.logger.warning("end")
                self.assertLess(time.monotonic() - began, self.quota.QUOTA_TOTAL_SECONDS)
                self.assertFalse([line for line in logs.output if self.root in line])
            self.assertEqual(CLI.asked, [self.a, self.a], "one read more, by today's rule in memory")
        finally:
            undo()

    def test_a_locked_database(self):
        def lock(path):
            conn = sqlite3.connect(path, isolation_level=None)
            conn.execute("DELETE FROM login_reads")  # or the other bot only reads, and that needs no lock
            conn.execute("BEGIN EXCLUSIVE")
            return conn.close
        self.broken(lock)

    def test_a_broken_database(self):
        def spoil(path):
            for file in path.parent.glob("data.db*"):
                file.unlink()
            path.write_bytes(b"this is no database" * 500)
            return lambda: None
        self.broken(spoil)

    def test_a_database_that_cannot_be_written(self):
        def spoil(path):
            for file in path.parent.glob("data.db*"):
                file.unlink()
            path.parent.chmod(0o500)
            return lambda: path.parent.chmod(0o700)
        self.broken(spoil)


class ProcessesTest(SharedCase):
    def start(self, name, lasts=0.0):
        env = dict(os.environ, HERMES_HOME=self.use_bot(name))
        process = subprocess.Popen([sys.executable, "-c", BOT, str(ROOT), self.log, str(lasts)], env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        self.assertEqual(process.stdout.readline(), "ready\n")
        return process

    def tell(self, process, at=0.0):
        process.stdin.write(f"{at}\n")
        process.stdin.flush()

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.root, "reads.txt")
        pathlib.Path(self.log).touch()
        self.clock.now = time.time()

    def reads(self):
        return pathlib.Path(self.log).read_text().split()

    def test_two_processes_at_the_same_moment_start_one_read_in_each_of_50_rounds(self):
        for name in ("one", "two"):
            self.bot(name, self.a)
        both = [self.start("one"), self.start("two")]
        for number in range(1, 51):
            at = time.time() + 0.03
            for process in both:
                self.tell(process, at)
            answers = [json.loads(process.stdout.readline())[0] for process in both]
            self.assertEqual(self.reads(), ["a"] * number, f"round {number}")
            self.assertIn(["ok", [11.0]], [answer[1:3] for answer in answers])
            with closing(self.quota.ticket_meta.connect()) as conn, conn:  # the 300 s have passed
                self.assertEqual(conn.execute("UPDATE login_reads SET started_at = started_at - 301000, as_of = as_of - 301000").rowcount, 1)

    def test_a_process_killed_in_the_middle_of_a_read(self):
        self.bot("one", self.a)
        self.bot("two", self.a)
        process = self.start("one", lasts=60)
        self.tell(process)
        end = time.monotonic() + 10
        while not self.reads() and time.monotonic() < end:
            time.sleep(0.01)
        process.kill()
        self.assertEqual(self.ask(self.quota, "two"), [("login-a", "unknown", [], "Being read right now.")])
        self.clock.advance(20)
        self.assertEqual(self.ask(self.quota, "two"), [("login-a", "unknown", [], "Not read: it was asked less than 5 minutes ago.")])
        self.assertEqual(CLI.asked, [])
        self.clock.advance(281)
        self.assertEqual(self.ask(self.quota, "two"), [self.A])


class ConfigTest(SharedCase):
    def test_a_config_that_could_not_be_read_is_read_again_at_the_next_poll(self):
        self.bot(None, self.a)
        broken = [RuntimeError("broken at /invented/path with invented-value")] * 2
        self.quota._read_config = lambda: (_ for _ in ()).throw(broken.pop()) if broken else self.model_cfg
        with self.assertLogs("positronick.quota", "WARNING") as logs:
            for _ in range(2):
                row = self.quota._provider("default", "anthropic", False)
                self.assertEqual((row["state"], row["accounts"]), ("unknown", []))
        self.assertEqual([record.getMessage() for record in logs.records], ["quota: the config could not be read (RuntimeError)"], "once, and only the kind")
        self.assertEqual(self.ask(self.quota, None), [self.A])

    def test_the_kind_of_a_failed_file_read_is_the_real_one(self):
        cfg = type("Failed", (dict,), {"read_error": PermissionError(13, "no", "/invented/path")})()
        with mock.patch("hermes_cli.config.load_config_readonly", return_value=cfg), self.assertRaises(RuntimeError) as caught:
            self.quota._default_read_config()
        self.assertIsInstance(caught.exception.__cause__, PermissionError)
        self.assertNotIn("/invented/path", str(caught.exception))

    def test_hermes_is_loaded_before_the_readers_threads_start(self):
        """In a new process: every module the readers import from Hermes is there, loaded by the caller's own thread, when the first reader starts."""
        code = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[1] + '/tests']\n"
                "import _live_home_guard, quota\n"
                "seen = []\n"
                "NAMES = {'hermes_cli.config', 'hermes_cli.auth', 'agent.secret_scope'}\n"
                "quota._provider = lambda *a, **k: seen.append(NAMES <= set(sys.modules)) or {}\n"
                "quota._litellm_row = lambda *a, **k: None\n"
                "assert not NAMES & set(sys.modules), 'loaded too early for this test'\n"
                "quota.build_answer('default')\n"
                "print(seen)\n")
        done = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout.strip(), done.returncode), ("[True, True, True]", 0), done.stderr[-600:])


if __name__ == "__main__":
    unittest.main()
