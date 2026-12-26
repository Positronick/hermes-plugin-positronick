"""v0.5 delivery watcher (``delivery_watch.py``): a ``post_tool_call`` hook on ``message_agent`` and one polling thread.

Fake receipt reader, fake broadcast, fake clock: nothing here reads a Hermes home or sends a frame. The thread tests use the real
clock with a short stop deadline.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -v
"""
import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run that could write into the live ~/.hermes)
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _isolation import prime_helpers  # noqa: E402

os.environ.setdefault("POSITRONICK_PROXY", "off")  # importing __init__.py must not patch the real Hermes

ROOT = pathlib.Path(__file__).resolve().parent.parent
HELPERS = ("positronick_ticket_meta", "positronick_pins", "positronick_proxy_settings", "positronick_proxy_runtime",
           "positronick_memory_review", "positronick_delivery_watch", "positronick_app_chats", "positronick_plan_mode",
           "positronick_cards", "positronick_account_rules", "positronick_account_switch")  # = HELPER_MODULES of __init__.py
D1 = "a" * 32
D2 = "b" * 40
SECRET_KEYS = ("message", "reply", "principal_id", "profile_home", "admission_id", "operator")
D9_KEYS = {"delivery_id", "status", "from", "to", "updated_at", "session_id", "tool_call_id"}
_counter = [0]


def load_watch():
    """A fresh copy of delivery_watch.py, loaded by path as Hermes loads a plugin's helpers."""
    _counter[0] += 1
    name = f"delivery_watch_under_test_{_counter[0]}"
    spec = importlib.util.spec_from_file_location(name, ROOT / "delivery_watch.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def import_plugin_init():
    _counter[0] += 1
    name = f"positronick_plugin_under_test_{_counter[0]}"
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def ack(delivery_id=D1, **extra):
    return json.dumps({"status": "queued", "delivery_id": delivery_id, "to": "@scout", **extra})


def record(status, author="bot:alice", **extra):
    return {"delivery_id": D1, "status": status, "author": {"id": author}, "message": "SECRET TEXT", "reply": "SECRET REPLY",
            "principal_id": "p-1", "profile_home": "/secret/home", "session_id": "target-session", "admission_id": "adm-1",
            "operator": {"x": 1}, **extra}


class Fake:
    """Receipts by (home name, delivery id), a clock we move, and the frames sent."""

    def __init__(self, watch):
        self.watch = watch
        self.now = 1000.0
        self.records = {}      # (home name, id) -> record dict
        self.frames = []
        self.reads = []
        self.broadcast_error = None
        self.read_error = None
        root = pathlib.Path("/fake/root")
        self.homes = [root, root / "profiles" / "scout"]
        watch._clock = lambda: self.now
        watch._wall = lambda: 1700000000.9
        watch._homes = lambda: list(self.homes)
        watch._read_delivery = self.read
        watch._broadcast = self.broadcast

    def read(self, home, delivery_id):
        self.reads.append((home.name, delivery_id))
        if self.read_error:
            raise self.read_error
        return self.records.get((home.name, delivery_id))

    def broadcast(self, payload):
        if self.broadcast_error:
            raise self.broadcast_error
        self.frames.append(dict(payload))

    def put(self, status, delivery_id=D1, home="scout", **extra):
        self.records[(home, delivery_id)] = {**record(status, **extra), "delivery_id": delivery_id}

    def tick(self, seconds=0.0):
        self.now += seconds
        return self.watch.tick()


class WatchTestCase(unittest.TestCase):
    def setUp(self):
        self.watch = load_watch()
        self.fake = Fake(self.watch)

    def tearDown(self):
        self.watch.stop()
        sys.modules.pop(self.watch.__name__, None)

    def hook(self, **kw):
        kw.setdefault("tool_name", "message_agent")
        kw.setdefault("session_id", "sess-1")
        kw.setdefault("tool_call_id", "call-1")
        self.watch.set_sender(lambda: "alice")
        self.watch.on_post_tool_call(**kw)


class StatusFramesTest(WatchTestCase):
    def test_queued_claimed_settled_send_three_payloads_with_exactly_the_wire_keys(self):
        self.watch._ensure_thread = lambda: None  # tick by hand
        self.hook(result=ack())
        self.fake.put("queued")
        self.fake.tick()
        self.fake.tick(0.1)  # same status: nothing new
        self.fake.put("claimed")
        self.fake.tick(1)
        self.fake.put("settled")
        self.fake.tick(1)
        self.assertEqual([f["status"] for f in self.fake.frames], ["queued", "claimed", "settled"])
        for frame in self.fake.frames:
            self.assertEqual(set(frame), D9_KEYS)
            self.assertEqual(frame["delivery_id"], D1)
            self.assertEqual((frame["from"], frame["to"]), ("alice", "scout"))
            self.assertEqual((frame["session_id"], frame["tool_call_id"]), ("sess-1", "call-1"))
            self.assertEqual(frame["updated_at"], 1700000000)
        blob = json.dumps(self.fake.frames)
        for secret in ("SECRET TEXT", "SECRET REPLY", "/secret/home", "target-session", "p-1", "adm-1"):
            self.assertNotIn(secret, blob)
        for key in SECRET_KEYS:
            self.assertTrue(all(key not in frame for frame in self.fake.frames), key)
        self.assertEqual(self.watch.watching(), [], "a final state ends the watch")

    def test_from_is_the_record_author_without_the_bot_prefix_and_to_is_default_for_the_root_home(self):
        self.watch._ensure_thread = lambda: None
        self.hook(result=ack())
        self.fake.put("claimed", home="root", author="bot:bob")
        self.fake.tick()
        self.assertEqual((self.fake.frames[0]["from"], self.fake.frames[0]["to"]), ("bob", "default"))

    def test_a_terminal_status_seen_first_is_sent_once_and_the_watch_ends(self):
        self.watch._ensure_thread = lambda: None
        for status in ("failed", "cancelled", "ambiguous"):
            self.fake.frames.clear()
            self.fake.records.clear()
            self.hook(result=ack())
            self.fake.put(status)
            self.fake.tick()
            self.assertEqual([f["status"] for f in self.fake.frames], [status])
            self.assertEqual(self.watch.watching(), [])

    def test_a_failing_broadcast_or_read_never_kills_the_watch(self):
        self.watch._ensure_thread = lambda: None
        self.hook(result=ack())
        self.fake.put("queued")
        self.fake.broadcast_error = RuntimeError("no gateway")
        self.fake.tick()
        self.fake.broadcast_error = None
        self.fake.read_error = OSError("locked")
        self.fake.tick(1)
        self.fake.read_error = None
        self.fake.put("settled")
        self.fake.tick(1)
        self.assertEqual([f["status"] for f in self.fake.frames], ["settled"])


class HookGuardTest(WatchTestCase):
    def setUp(self):
        super().setUp()
        self.watch._ensure_thread = lambda: None

    def test_no_watch_for_a_refusal_another_tool_or_a_bad_id(self):
        cases = [
            dict(result=json.dumps({"error": "target offline", "reason": "runtime_offline"})),
            dict(result=json.dumps({"status": "failed", "delivery_id": D1})),
            dict(result=json.dumps({"error": "x", "reason": "runtime_unavailable", "delivery_id": D1})),
            dict(result=json.dumps({"status": "ambiguous", "delivery_id": D1})),
            dict(result=json.dumps({"status": "settled", "delivery_id": D1})),
            dict(result=ack(), tool_name="terminal"),
            dict(result=ack(delivery_id="DEADBEEF")),
            dict(result=ack(delivery_id="a" * 31)),
            dict(result=ack(delivery_id="A" * 32)),
            dict(result=ack(delivery_id="a" * 65)),
            dict(result=ack(delivery_id="../" + "a" * 32)),
            dict(result=json.dumps({"status": "queued"})),
            dict(result=json.dumps({"status": "queued", "delivery_id": 123})),
            dict(result=json.dumps({"status": "queued", "fan_out": [{"delivery_id": D1, "status": "queued"}]})),
        ]
        for kw in cases:
            self.hook(**kw)
            self.assertEqual(self.watch.watching(), [], kw)
        self.hook(**dict(result=ack(), tool_name=None))
        self.assertEqual(self.watch.watching(), [])
        self.assertEqual(self.fake.reads, [], "the hook reads no file")

    def test_the_hook_reads_no_file_and_a_good_ack_starts_exactly_one_watch(self):
        self.hook(result=ack())
        self.hook(result=ack())  # the same ack twice
        self.assertEqual(self.watch.watching(), [D1])
        self.assertEqual(self.fake.reads, [])

    def test_a_dead_registration_starts_nothing(self):
        self.watch.set_alive(lambda: False)
        self.hook(result=ack())
        self.assertEqual(self.watch.watching(), [])

    def test_a_non_json_or_odd_result_never_raises(self):
        for result in ("not json {", "", None, 42, ["queued"], b"\xff\xfe", {"status": "queued"}, "null", '"queued"',
                       object()):
            self.hook(result=result)
        self.watch.on_post_tool_call()  # no kwargs at all
        self.watch.on_post_tool_call(tool_name="message_agent", result=ack(), session_id=None, tool_call_id=7)
        self.assertEqual(self.watch.watching(), [D1])
        self.watch.stop()

    def test_a_dict_result_is_accepted_as_well_as_json_text(self):
        self.hook(result={"status": "queued", "delivery_id": D1})
        self.assertEqual(self.watch.watching(), [D1])


class CapAndBackoffTest(WatchTestCase):
    def setUp(self):
        super().setUp()
        self.watch._ensure_thread = lambda: None

    def test_the_33rd_watch_drops_the_oldest(self):
        ids = [f"{i:032x}" for i in range(1, 34)]
        with self.assertLogs("positronick.delivery_watch", level="INFO") as logs:
            for delivery_id in ids:
                self.watch.watch(delivery_id, sender="alice", session_id="s", tool_call_id="c")
        self.assertEqual(self.watch.watching(), ids[1:])
        self.assertEqual(len(self.watch.watching()), 32)
        self.assertTrue(any(ids[0] in line for line in logs.output))

    def test_reads_back_off_0_5s_then_2s_then_10s(self):
        self.hook(result=ack())
        self.fake.put("queued")
        times = []
        for _ in range(600):
            before = len(self.fake.reads)
            self.fake.tick()
            if len(self.fake.reads) > before:
                times.append(self.fake.now - 1000.0)
            self.fake.now += 0.5
        gaps = [round(b - a, 1) for a, b in zip(times, times[1:])]
        self.assertEqual(gaps[:20], [0.5] * 20, "0.5 s for the first 10 s")
        self.assertEqual(set(gaps[20:20 + 55]), {2.0}, "2 s up to the 2 minute mark")
        self.assertEqual(set(gaps[20 + 55 + 2:]), {10.0}, "10 s after")

    def test_no_receipt_in_30_seconds_drops_the_watch(self):
        self.hook(result=ack())
        self.fake.tick()
        self.assertEqual(self.watch.watching(), [D1])
        self.fake.tick(29.0)
        self.assertEqual(self.watch.watching(), [D1], "still inside the 30 s")
        self.fake.tick(1.0)
        self.assertEqual(self.watch.watching(), [])
        self.assertEqual(self.fake.frames, [])

    def test_a_receipt_that_stays_pending_for_30_minutes_is_dropped(self):
        self.hook(result=ack())
        self.fake.put("queued")
        self.fake.tick()
        self.fake.tick(1799.0)
        self.assertEqual(self.watch.watching(), [D1])
        self.fake.tick(2.0)
        self.assertEqual(self.watch.watching(), [])
        self.assertEqual([f["status"] for f in self.fake.frames], ["queued"])

    def test_the_receipt_is_found_in_a_named_profile_home_and_read_there_afterwards(self):
        self.hook(result=ack())
        self.fake.put("queued", home="scout")
        self.fake.tick()
        first = list(self.fake.reads)
        self.assertEqual(first, [("root", D1), ("scout", D1)])
        self.fake.reads.clear()
        self.fake.put("claimed", home="scout")
        self.fake.tick(1)
        self.assertEqual(self.fake.reads, [("scout", D1)], "after the first hit only that home is read")


class ThreadTest(WatchTestCase):
    def wait_for(self, check, seconds=3.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.01)
        return False

    def thread(self):
        return next((t for t in threading.enumerate() if t.name == "positronick-delivery-watch" and t.is_alive()), None)

    def real_clock(self):
        self.watch._clock = time.monotonic

    def test_one_daemon_thread_serves_every_watch_and_sends_frames(self):
        self.real_clock()
        self.fake.put("queued")
        self.fake.put("queued", delivery_id=D2)
        self.hook(result=ack())
        self.hook(result=ack(delivery_id=D2))
        threads = [t for t in threading.enumerate() if t.name == "positronick-delivery-watch"]
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].daemon)
        self.assertTrue(self.wait_for(lambda: len(self.fake.frames) == 2))

    def test_stop_ends_the_thread_within_2_seconds_and_forgets_the_watches(self):
        self.real_clock()
        self.hook(result=ack())
        self.assertIsNotNone(self.thread())
        started = time.monotonic()
        self.watch.stop()
        self.assertLess(time.monotonic() - started, 2.2)
        self.assertIsNone(self.thread())
        self.assertEqual(self.watch.watching(), [])
        self.watch.stop()  # a second call is harmless

    def test_a_false_liveness_probe_ends_the_thread_within_2_seconds(self):
        self.real_clock()
        alive = [True]
        self.watch.set_alive(lambda: alive[0])
        self.fake.put("queued")
        self.hook(result=ack())
        self.assertTrue(self.wait_for(lambda: len(self.fake.frames) == 1))
        alive[0] = False
        self.assertTrue(self.wait_for(lambda: self.thread() is None, 2.0), "the thread is still running")
        self.assertEqual(self.watch.watching(), [])
        self.hook(result=ack(delivery_id=D2))
        self.assertIsNone(self.thread(), "a dead registration does not start a new thread")

    def test_releasing_one_of_two_registrations_keeps_the_watcher_and_a_raising_probe_counts_as_dead(self):
        self.real_clock()
        first, second = (lambda: True), (lambda: True)
        self.watch.set_alive(first)
        self.watch.set_alive(second)
        self.hook(result=ack())
        self.assertIsNotNone(self.thread())
        self.watch.release(first)
        self.assertIsNotNone(self.thread(), "another registration is still alive")
        self.watch.release(second)
        self.assertIsNone(self.thread(), "the last registration is gone")
        self.watch.set_alive(lambda: 1 / 0)
        self.assertFalse(self.watch.is_alive(), "a raising probe is dead")

    def test_the_last_release_stops_the_thread(self):
        self.real_clock()
        probe = lambda: True  # noqa: E731
        self.watch.set_alive(probe)
        self.hook(result=ack())
        self.assertIsNotNone(self.thread())
        self.watch.release(probe)
        self.assertIsNone(self.thread())
        self.assertFalse(self.watch.is_alive())

    def test_an_idle_thread_exits_by_itself_and_the_next_watch_starts_a_new_one(self):
        self.real_clock()
        self.watch.IDLE_EXIT_SECONDS = 0.2
        self.fake.put("settled")
        self.hook(result=ack())
        self.assertTrue(self.wait_for(lambda: self.thread() is None, 3.0))
        self.fake.put("settled", delivery_id=D2)
        self.hook(result=ack(delivery_id=D2))
        self.assertTrue(self.wait_for(lambda: len(self.fake.frames) == 2))


class FakeCtx:
    def __init__(self):
        self.hooks = []
        self.unload = []
        self.handle = types.SimpleNamespace(active=True)

    def register_tool(self, **kwargs):
        return self.handle

    def register_system_prompt_section(self, **kwargs):
        pass

    def register_hook(self, name, callback):
        self.hooks.append((name, callback))

    def on_unload(self, callback):
        self.unload.append(callback)

    def dispatch_tool(self, *args, **kwargs):
        return "{}"


class HotRefreshTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="positronick-home-")
        self._env = {k: os.environ.get(k) for k in ("HERMES_HOME", "POSITRONICK_PROXY")}
        os.environ["HERMES_HOME"] = self.home
        os.environ["POSITRONICK_PROXY"] = "off"
        # Load the helpers first so tearDown puts back the very objects other test files (and dashboard/plugin_api.py) already hold:
        # popping a helper that was never loaded would leave them with a copy that is no longer in sys.modules.
        prime_helpers(import_plugin_init())
        self._saved = {name: sys.modules.get(name) for name in HELPERS}

    def tearDown(self):
        watch = sys.modules.get("positronick_delivery_watch")
        if watch is not None and hasattr(watch, "stop"):
            watch.stop()
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)

    def test_a_hot_refresh_calls_the_old_copys_stop_before_dropping_it(self):
        import_plugin_init()
        stopped = []
        old = sys.modules["positronick_delivery_watch"]
        real_stop, real_fingerprint = old.stop, old._positronick_fingerprint
        self.addCleanup(lambda: (setattr(old, "stop", real_stop), setattr(old, "_positronick_fingerprint", real_fingerprint)))
        old.stop = lambda: stopped.append("old")
        old._positronick_fingerprint = ("changed on disk", 0)
        import_plugin_init()
        self.assertEqual(stopped, ["old"])
        self.assertIsNot(sys.modules["positronick_delivery_watch"], old)

    def test_an_unchanged_reload_keeps_the_copy_and_does_not_stop_it(self):
        import_plugin_init()
        stopped = []
        old = sys.modules["positronick_delivery_watch"]
        real_stop = old.stop
        self.addCleanup(lambda: setattr(old, "stop", real_stop))
        old.stop = lambda: stopped.append("old")
        import_plugin_init()
        self.assertEqual(stopped, [])
        self.assertIs(sys.modules["positronick_delivery_watch"], old)

    def test_register_hooks_post_tool_call_and_unload_releases_the_watcher(self):
        plugin = import_plugin_init()
        plugin.delivery_watch.set_alive(None)  # other test files leave probes of their own registrations in the shared module
        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual([name for name, _ in ctx.hooks],
                         ["post_tool_call", "post_compaction", "pre_llm_call", "pre_tool_call", "pre_llm_call"])
        self.assertIs(ctx.hooks[0][1], plugin.delivery_watch.on_post_tool_call)
        watch = plugin.delivery_watch
        watch._ensure_thread = lambda: None
        watch.set_sender(None)
        ctx.hooks[0][1](tool_name="message_agent", result=ack(), session_id="s", tool_call_id="c")
        self.assertEqual(watch.watching(), [D1])
        ctx.handle.active = False
        self.assertFalse(watch.is_alive(), "the same tool-handle probe as the proxy")
        for callback in ctx.unload:
            callback()
        self.assertEqual(watch.watching(), [], "unload stops the watcher")

    def test_register_survives_a_hermes_without_register_hook_or_on_unload(self):
        plugin = import_plugin_init()

        class Bare:
            def register_tool(self, **kwargs):
                return None

            def register_system_prompt_section(self, **kwargs):
                pass

        plugin.register(Bare())  # must not raise

    def test_plugin_yaml_declares_the_hook(self):
        text = (ROOT / "plugin.yaml").read_text()
        self.assertIn("provides_hooks:\n  - post_compaction\n  - post_tool_call\n  - pre_llm_call\n  - pre_tool_call", text)
        self.assertNotIn("Adds no hooks", text)


if __name__ == "__main__":
    unittest.main()
