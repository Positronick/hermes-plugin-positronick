"""An update in place, without a restart: Hermes runs the new ``__init__.py`` and then the new ``dashboard/plugin_api.py`` in a process that still
holds the helper modules of the version before (``load_and_go_live``). Afterwards the API must run the new files only, share them with the bot half,
and keep what did not change. Each case runs in a process of its own, with a copy of the plugin folder that is updated there.

``TwoBotsTest`` has two bots in one process, each with its own copy of the plugin, the second loaded last: an update of the first must not cost the
second its delivery watcher or its proxy.

The two tests that start from a published version read its files from the git history, and are skipped where there is none (a shallow clone).

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_api_update.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLISHED = {"0.9.0": "c010f93c12282ddade6ff539f1f121959378342f", "0.11.1": "f06fd75fdeac3b51ddc071fdbacf1584edacdef9"}

CHILD = r'''
import importlib, importlib.util, itertools, json, os, pathlib, shutil, sys, threading, time, types

ROOT, PLUGIN, BOT_HALF = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3] == "both halves"
FILES = sorted(path.name for path in ROOT.glob("*.py") if path.name != "__init__.py")
later = itertools.count(time.time_ns() + 10**9, 10**9)

def run(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

def go_live():
    """What Hermes runs, in its order. In a plugin host of its own, or a dashboard without the bot half, it is the API alone."""
    bot = run("hermes_plugins.positronick", PLUGIN / "__init__.py") if BOT_HALF else None
    return bot, run("hermes_dashboard_plugin_positronick", PLUGIN / "dashboard" / "plugin_api.py")

def change(filename, text="# changed\n"):
    path = PLUGIN / filename
    path.write_text(path.read_text() + "\n" + text)
    now = next(later)
    os.utime(path, ns=(now, now))

def install_new():
    shutil.rmtree(PLUGIN)
    shutil.copytree(ROOT, PLUGIN, ignore=shutil.ignore_patterns(".git", ".worktrees", "tests", "__pycache__"))
    new_times(PLUGIN)

def new_times(folder):
    for path in folder.rglob("*.py"):
        now = next(later)
        os.utime(path, ns=(now, now))

def helpers(api):
    return {filename: getattr(api, filename[:-3]) for filename in FILES}

def problems(bot, api, prefix="positronick_"):
    """Every helper of the API: loaded from the file as it is now, under the expected name, the one the bot half has, and with no old sibling."""
    found = []
    for filename, module in helpers(api).items():
        stat = (PLUGIN / filename).stat()
        if getattr(module, "_positronick_fingerprint", None) != (stat.st_mtime_ns, stat.st_size):
            found.append(f"{filename} is old")
        if module.__name__ != prefix + filename[:-3] or sys.modules.get(module.__name__) is not module:
            found.append(f"{filename} is {module.__name__}, not the shared one")
        if bot is not None and getattr(bot, filename[:-3], module) is not module:
            found.append(f"{filename} is not the one of the bot half")
    for owner in [*helpers(api).values(), *([bot] if bot else [])]:
        for name, held in vars(owner).items():
            if isinstance(held, types.ModuleType) and held.__name__.startswith("positronick_") and sys.modules.get(held.__name__) is not held:
                found.append(f"{owner.__name__} holds an old {name}")
    return found

def client(api):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app, raise_server_exceptions=False)
'''

FROM_PUBLISHED = r'''
now = time.time()
keys = [{"id": name, "label": name, "auth_type": "api_key", "priority": at, "source": "manual", "access_token": "sk-fake-" + name, "base_url": "http://127.0.0.1:9/v1"}
        for at, name in enumerate(("one", "two"))]
keys[1].update(last_status="exhausted", last_status_at=now, last_error_code=429, last_error_reset_at=now + 3600)
(pathlib.Path(os.environ["HERMES_HOME"]) / "auth.json").write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {"openrouter": keys}}))

_bot, api = go_live()
assert client(api).get("/quota").status_code == 200  # the old version was in use
install_new()
change("quota.py", "_build = build_answer\ndef build_answer(*args, **kwargs):\n    return {**_build(*args, **kwargs), 'from': 'the new file'}\n")
bot, api = go_live()
http, found = client(api), problems(bot, api)
state = http.get("/accounts/state")
if state.status_code != 200:
    found.append(f"/accounts/state {state.status_code} {state.text}")
undo = http.post("/accounts/undo", json={"provider": "openrouter", "account": api.ticket_meta.account_ref("two")})
if undo.status_code != (200 if api.account_switch.status()["on"] else 503):
    found.append(f"/accounts/undo {undo.status_code} {undo.text}")
quota = http.get("/quota")
if (quota.status_code, quota.json().get("from")) != (200, "the new file"):
    found.append(f"/quota {quota.status_code}, not from the new file")
assert not found, "\n  ".join(["after the update:", *found])
print("CHILD OK")
'''

ONE_FILE = r'''
NEEDS_QUOTA = {"quota.py", "litellm.py", "usage.py", "account_state.py"}
RELOADED = {"quota.py": NEEDS_QUOTA, "needs_you.py": {"needs_you.py"}, "proxy_runtime.py": {"proxy_runtime.py"}, "delivery_watch.py": {"delivery_watch.py"},
            "ticket_meta.py": set(FILES) - {"proxy_runtime.py", "delivery_watch.py", "needs_you.py"}}  # these three hold no other helper
bot, api = go_live()
found = problems(bot, api)
assert not found, found
for filename in FILES:
    before = helpers(api)
    change(filename)
    bot, api = go_live()
    found += [f"{filename} changed: {problem}" for problem in problems(bot, api)]
    after = helpers(api)
    if after[filename] is before[filename]:
        found.append(f"{filename} changed: it was not replaced")
    if not BOT_HALF and filename in RELOADED:  # the bot half replaces all of its own when one of them changed
        new = {name for name in FILES if after[name] is not before[name]}
        if new != RELOADED[filename]:
            found.append(f"{filename} changed: replaced {sorted(new)}")
assert not found, "\n  ".join(["", *found])
print("CHILD OK")
'''

NOTHING_CHANGED = r'''
_bot, api = go_live()
before = helpers(api)
for _ in range(2):
    bot, api = go_live()
    again = [filename for filename, module in helpers(api).items() if module is not before[filename]]
    assert not again, f"loaded again: {again}"
assert not problems(bot, api), problems(bot, api)
print("CHILD OK")
'''

API_ALONE = r'''
os.environ.pop("POSITRONICK_PROXY")
TARGETS = (("hermes_cli.runtime_provider", "_anthropic_base_url_override_ok"), ("hermes_cli.runtime_provider", "_anthropic_cfg_base_url"),
           ("agent.anthropic_adapter", "build_anthropic_client"), ("agent.retry_utils", "adaptive_rate_limit_backoff"))
functions = lambda: [getattr(importlib.import_module(module), name) for module, name in TARGETS]
originals = functions()
_bot, api = go_live()
assert client(api).put("/proxy/global", json={"enabled": True, "base_url": "http://127.0.0.1:3456"}).status_code == 200
assert functions() != originals, "nothing was wrapped, so this test would prove nothing"
assert api.delivery_watch.watch("a" * 32, sender="default", session_id="s", tool_call_id="c")
runtime, thread, calls = api.proxy_runtime, api.delivery_watch._state["thread"], []
assert thread.is_alive()
revert, stop = runtime.revert, api.delivery_watch.stop
runtime.revert = lambda: (calls.append("revert"), revert())
api.delivery_watch.stop = lambda: (calls.append("stop"), stop())
for filename in ("proxy_runtime.py", "delivery_watch.py"):
    change(filename)
bot, api = go_live()
found = problems(bot, api)
if api.proxy_runtime is runtime:
    found.append("the old runtime is still in use")
if functions() != originals:
    found.append("the old wrappers are still there")
if thread.is_alive():
    found.append("the old thread still runs")
if sorted(calls) != ["revert", "stop"]:
    found.append(f"called: {calls}")
assert not found, found
assert client(api).put("/proxy/global", json={"backoff_seconds": 7}).status_code == 200  # and the new runtime takes over
assert functions() != originals and api.proxy_runtime.status()["applied"]

def broken():
    raise RuntimeError("an old copy that cannot clean up")
api.proxy_runtime.revert()
api.proxy_runtime.revert = api.delivery_watch.stop = broken
for filename in ("proxy_runtime.py", "delivery_watch.py"):
    change(filename)
bot, api = go_live()  # must not stop the new version
assert not problems(bot, api), problems(bot, api)
print("CHILD OK")
'''

ANOTHER_VERSION = r'''
other = pathlib.Path(sys.argv[4])
shutil.copytree(PLUGIN, other)
theirs = {filename: run("positronick_" + filename[:-3], other / filename) for filename in FILES}  # a bot on another copy of the plugin came first
state = {filename: dict(vars(module)) for filename, module in theirs.items()}
_bot, api = go_live()
prefix = api.HELPER_NAMESPACE
assert prefix != "positronick_"
before = helpers(api)
change("quota.py")
bot, api = go_live()
assert not problems(bot, api, prefix), problems(bot, api, prefix)
assert api.quota is not before["quota.py"] and api.pins is before["pins.py"]
for filename, module in theirs.items():
    assert sys.modules["positronick_" + filename[:-3]] is module and dict(vars(module)) == state[filename], f"their {filename} was touched"
print("CHILD OK")
'''

BOTS = r'''
import contextvars
import hermes_cli.plugin_events
from hermes_constants import set_hermes_home_override

HOME, heard = pathlib.Path(os.environ["HERMES_HOME"]), []
hermes_cli.plugin_events.broadcast_plugin_event = lambda plugin, event, payload=None: heard.append((payload["delivery_id"], payload["status"]))

class Bot:
    """One bot with its own plugin folder and home, and what Hermes hands to ``register()``. This one stands for a Hermes without ``on_unload``."""
    def __init__(self, name, folder, home):
        self.name, self.folder, self.home, self.handle, self.unload = name, folder, home, None, []

    def register_tool(self, **_tool):
        return self.handle

    def register_system_prompt_section(self, **_section):
        pass

    def register_hook(self, name, callback):
        self.hooks.append((name, callback))

    def as_bot(self, call, *args, **kwargs):
        def bound():
            set_hermes_home_override(str(self.home))
            return call(*args, **kwargs)
        return contextvars.Context().run(bound)

    def go_live(self):
        self.remove()
        self.handle, self.hooks = types.SimpleNamespace(active=True), []
        self.plugin = run("hermes_plugins." + self.name, self.folder / "__init__.py")
        self.as_bot(self.plugin.register, self)

    def remove(self):
        callbacks, self.unload = self.unload, []
        for callback in callbacks:
            self.handle.active = False
            callback()

    def hook(self, name, **kwargs):
        for known, callback in self.hooks:
            if known == name:
                self.as_bot(callback, **kwargs)

    def send(self, delivery_id):
        receipt(delivery_id, "queued", self.name)
        self.hook("post_tool_call", tool_name="message_agent", result=json.dumps({"status": "queued", "delivery_id": delivery_id}), session_id="s", tool_call_id="c")
        wait_for(lambda: (delivery_id, "queued") in heard)
        thread = self.plugin.delivery_watch._state["thread"]
        assert thread.is_alive() and self.plugin.delivery_watch.watching() == [delivery_id]
        return thread

class BotOnThisHermes(Bot):
    def on_unload(self, callback):
        self.unload.append(callback)

def receipt(delivery_id, status, sender):
    folder = HOME / "runtime" / "bot_live_delivery"
    folder.mkdir(parents=True, exist_ok=True)
    written = folder / "new"
    written.write_text(json.dumps({"schema_version": 1, "delivery_id": delivery_id, "status": status, "author": {"id": "bot:" + sender}, "reply": ""}))
    written.replace(folder / (delivery_id + ".json"))

def wait_for(check, seconds=8):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.05)
    assert check(), f"not within {seconds} s; the app heard {heard}"

def two_bots():
    second = BotOnThisHermes("other", pathlib.Path(sys.argv[4]), HOME / "profiles" / "other")
    second.home.mkdir(parents=True)
    shutil.copytree(PLUGIN, second.folder)
    new_times(second.folder)  # installed on its own: a copy with the same times and sizes would share the first bot's helpers
    return BotOnThisHermes("default", PLUGIN, HOME), second
'''

SECOND_BOT_WAITS = r'''
first, second = two_bots()
first.go_live()
run("hermes_dashboard_plugin_positronick", PLUGIN / "dashboard" / "plugin_api.py")
second.go_live()
old_thread, thread = first.send("a" * 32), second.send("b" * 32)
watcher, theirs = second.plugin.delivery_watch, {name: held for name, held in vars(second.plugin).items() if isinstance(held, types.ModuleType)}
UPDATE
first.go_live()
run("hermes_dashboard_plugin_positronick", PLUGIN / "dashboard" / "plugin_api.py")
found = []
if not thread.is_alive() or watcher._state["thread"] is not thread:
    found.append("the second bot's thread was stopped")
if watcher.watching() != ["b" * 32]:
    found.append(f"the second bot's list is {watcher.watching()}")
if old_thread.is_alive():
    found.append("the first bot's old thread still runs")
if first.plugin.delivery_watch is watcher or any(getattr(second.plugin, name) is not held for name, held in theirs.items()):
    found.append("the bots share helpers")
receipt("b" * 32, "settled", "other")
try:
    wait_for(lambda: ("b" * 32, "settled") in heard)
except AssertionError as exc:
    found.append(f"no 'settled' for the second bot's message: {exc}")
assert not found, "\n  ".join(["", *found])
print("CHILD OK")
'''

PROXY = r'''
os.environ.pop("POSITRONICK_PROXY")
TARGETS = (("hermes_cli.runtime_provider", "_anthropic_base_url_override_ok"), ("hermes_cli.runtime_provider", "_anthropic_cfg_base_url"),
           ("agent.anthropic_adapter", "build_anthropic_client"), ("agent.retry_utils", "adaptive_rate_limit_backoff"))
functions = lambda: [getattr(importlib.import_module(module), name) for module, name in TARGETS]
address = lambda bot: bot.as_bot(lambda: functions()[1]({"provider": "anthropic"}))
stock = functions()

def wrapped_once_by(bot):
    """Each function is a wrapper of this bot's copy straight around stock's, or untouched where this Hermes needs no wrapper."""
    skipped = {item["target"] for item in bot.plugin.proxy_runtime.status()["skipped"] if item["reason"].startswith("already")}
    needed = [f"{module}.{name}" not in skipped for module, name in TARGETS]
    assert needed[1], "nothing was wrapped, so this test would prove nothing"
    return all(now.__globals__ is vars(bot.plugin.proxy_runtime) and now._positronick_proxy_original is before if wrap else now is before
               for now, before, wrap in zip(functions(), stock, needed))
'''

SECOND_BOT_PROXY = r'''
first, second = two_bots()
first.go_live()
settings = run("positronick_proxy_settings", PLUGIN / "proxy_settings.py")
settings.put_settings("global", {"enabled": True, "base_url": "http://127.0.0.1:3456"})
settings.put_settings("bot:other", {"enabled": True, "base_url": "http://127.0.0.1:4567"})
second.go_live()
assert wrapped_once_by(second), "the second bot loaded last, so its wrappers are the ones in place"
install_new()
first.go_live()
assert wrapped_once_by(first), "after its update the first bot's wrappers are in place, once"
assert (address(first), address(second)) == ("http://127.0.0.1:3456", "http://127.0.0.1:4567"), (address(first), address(second))
first.remove()
second.hook("pre_llm_call", session_id="s")
assert wrapped_once_by(second), f"the first bot's plugin was removed and the second bot has no proxy; it says applied: {len(second.plugin.proxy_runtime.status()['applied'])}"
assert address(second) == "http://127.0.0.1:4567", address(second)
print("CHILD OK")
'''

ONE_BOT = r'''
bot = Bot("default", PLUGIN, HOME)  # nothing but the refresh ends the old thread here: no on_unload, and its registration still reads as alive
bot.go_live()
thread = bot.send("a" * 32)
install_new()
bot.go_live()
assert not thread.is_alive(), "the old thread still runs"
bot.send("b" * 32)
print("CHILD OK")
'''


class ChildTestCase(unittest.TestCase):
    def child(self, script, halves, version=None):
        base = pathlib.Path(tempfile.mkdtemp(prefix="positronick-update-"))
        self.addCleanup(shutil.rmtree, base, True)
        plugin, home = base / "plugins" / "positronick", base / "home"
        home.mkdir()
        (home / "config.yaml").write_text("auth:\n  adopt_external_logins: false\n")
        if version is None:
            shutil.copytree(ROOT, plugin, ignore=shutil.ignore_patterns(".git", ".worktrees", "tests", "__pycache__"))
        else:
            env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}  # a git hook sets them for its own repo
            packed = subprocess.run(["git", "-C", str(ROOT), "archive", PUBLISHED[version]], env=env, capture_output=True, timeout=60)
            if packed.returncode:
                self.skipTest(f"no {version} in this git history")
            plugin.mkdir(parents=True)
            with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as archive:
                archive.extractall(plugin, filter="data")
            self.assertIn(f"version: {version}", (plugin / "plugin.yaml").read_text())
        env = {name: value for name, value in os.environ.items() if name not in ("HERMES_PROFILE_NAME", "HERMES_PROFILE", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD")}
        env.update(HERMES_HOME=str(home), TMPDIR=str(base), POSITRONICK_PROXY="off")
        ran = subprocess.run([sys.executable, "-c", CHILD + script, str(ROOT), str(plugin), halves, str(base / "other")],
                             env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("CHILD OK", ran.stdout)


class ApiUpdateTest(ChildTestCase):
    def test_after_an_update_from_0_9_0_the_routes_run_the_new_files(self):
        for halves in ("both halves", "the API alone"):
            with self.subTest(halves):
                self.child(FROM_PUBLISHED, halves, "0.9.0")

    def test_after_an_update_from_0_11_1_the_routes_run_the_new_files(self):
        for halves in ("both halves", "the API alone"):
            with self.subTest(halves):
                self.child(FROM_PUBLISHED, halves, "0.11.1")

    def test_when_one_file_changed_no_helper_keeps_an_old_one(self):
        for halves in ("both halves", "the API alone"):
            with self.subTest(halves):
                self.child(ONE_FILE, halves)

    def test_when_nothing_changed_no_helper_is_loaded_again(self):
        for halves in ("both halves", "the API alone"):
            with self.subTest(halves):
                self.child(NOTHING_CHANGED, halves)

    def test_without_the_bot_half_the_api_takes_the_old_wrappers_off_and_stops_the_old_thread(self):
        self.child(API_ALONE, "the API alone")

    def test_another_versions_helpers_stay_as_they_are(self):
        self.child(ANOTHER_VERSION, "the API alone")


class TwoBotsTest(ChildTestCase):
    def test_an_update_of_one_bot_leaves_the_watcher_of_a_second_bot_running(self):
        self.child(BOTS + SECOND_BOT_WAITS.replace("UPDATE", "install_new()"), "both halves")

    def test_going_live_again_without_a_change_leaves_the_watcher_of_a_second_bot_running(self):
        self.child(BOTS + SECOND_BOT_WAITS.replace("UPDATE", ""), "both halves")

    def test_a_second_bot_gets_its_proxy_back_when_the_updated_first_bot_is_removed(self):
        self.child(BOTS + PROXY + SECOND_BOT_PROXY, "both halves")

    def test_one_bot_alone_ends_its_old_thread_at_an_update(self):
        self.child(BOTS + ONE_BOT, "both halves")


if __name__ == "__main__":
    unittest.main()
