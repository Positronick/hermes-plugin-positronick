"""The Positronick plugin's catalog proxy: a read-only, pinned, cached view of positronick.com's PUBLIC catalog.

Why it exists: the phone and the web build cannot read positronick.com from the browser (CORS is loopback-only on Hermes and
positronick.com refuses `*`), and the Hermes skills hub shows no seals and caps at 50. The Hermes host can fetch it server-side.
Everything here keeps that fetch incapable of anything else: GET only, https, one pinned host, two allowed paths, no cookies or
credentials, no redirects, a short timeout and a size cap, plus a cache so the phone does not hammer positronick.com.

Run: HERMES_HOME=<temp> <hermes python> -m unittest discover -s tests -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import importlib.util
import json
import pathlib
import sys
import time
import os
import unittest

# register() applies the proxy runtime to the real Hermes modules of this process: these tests are about the plugin's own tools, so it stays off.
os.environ.setdefault("POSITRONICK_PROXY", "off")

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_api():
    spec = importlib.util.spec_from_file_location("positronick_plugin_api", ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["positronick_plugin_api"] = module
    spec.loader.exec_module(module)
    return module


class Upstream:
    """A fake positronick.com: records every request and answers from `responses` (path -> httpx.Response factory)."""

    def __init__(self):
        self.requests = []
        self.responses = {}
        self.fail = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise self.fail
        make = self.responses.get(request.url.path)
        if make is None:
            return httpx.Response(404, text="not found", headers={"content-type": "text/html"})
        return make()


def json_ok(body):
    return lambda: httpx.Response(200, json=body)


class CatalogProxyTest(unittest.TestCase):
    def setUp(self):
        self.api = load_api()
        self.upstream = Upstream()
        self.api.set_client_factory(lambda: httpx.Client(transport=httpx.MockTransport(self.upstream.handler), follow_redirects=False))
        self.api.reset_cache()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/positronick")
        self.http = TestClient(app)
        self.upstream.responses["/api/listings"] = json_ok({"listings": [{"slug": "a", "profileTier": "verified"}]})
        self.upstream.responses["/.well-known/skills/index.json"] = json_ok({"skills": [{"name": "a", "description": "", "files": ["SKILL.md"]}]})

    # ---- health -------------------------------------------------------------------------------------------------
    def test_health_says_what_is_running(self):
        body = self.http.get("/api/plugins/positronick/health").json()
        self.assertEqual(body["plugin"], "positronick")
        self.assertEqual(body["features"], ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you"])
        self.assertRegex(body["version"], r"^\d+\.\d+\.\d+")
        self.assertIn("hermes", body)  # the Hermes version, or "unknown" when it cannot be read: never an error
        self.assertEqual(self.upstream.requests, [], "health must not touch the network")

    # ---- the proxy ------------------------------------------------------------------------------------------------
    def test_listings_come_back_with_the_origin_that_answered(self):
        body = self.http.get("/api/plugins/positronick/catalog/listings").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["origin"], "https://positronick.com")
        self.assertEqual(body["json"]["listings"][0]["slug"], "a")
        self.assertFalse(body["cached"])

    def test_only_two_paths_exist_and_each_maps_to_one_fixed_upstream_path(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.http.get("/api/plugins/positronick/catalog/skill-index")
        self.assertEqual([r.url.path for r in self.upstream.requests], ["/api/listings", "/.well-known/skills/index.json"])
        for bad in ("/catalog/other", "/catalog/listings/x", "/catalog/..%2fadmin", "/catalog/"):
            self.assertEqual(self.http.get(f"/api/plugins/positronick{bad}").status_code, 404, bad)
        self.assertEqual(len(self.upstream.requests), 2, "nothing else reached the network")

    def test_the_client_cannot_choose_the_host_path_or_query(self):
        self.http.get("/api/plugins/positronick/catalog/listings?url=https://evil.example/&path=/api/admin&tier=official&q=x")
        request = self.upstream.requests[0]
        self.assertEqual(str(request.url), "https://positronick.com/api/listings")  # no query at all: the app filters client-side

    def test_it_is_get_only(self):
        for method in ("post", "put", "delete", "patch"):
            response = getattr(self.http, method)("/api/plugins/positronick/catalog/listings")
            self.assertEqual(response.status_code, 405, method)
        self.assertEqual(self.upstream.requests, [])

    def test_the_request_is_anonymous(self):
        self.http.get("/api/plugins/positronick/catalog/listings", headers={"Authorization": "Bearer secret", "Cookie": "session=abc"})
        sent = {k.lower() for k in self.upstream.requests[0].headers.keys()}
        self.assertTrue(sent <= {"accept", "user-agent", "host", "accept-encoding", "connection"}, sent)
        self.assertNotIn("authorization", sent)
        self.assertNotIn("cookie", sent)

    # ---- the cache --------------------------------------------------------------------------------------------------
    def test_a_second_read_is_served_from_the_cache(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        second = self.http.get("/api/plugins/positronick/catalog/listings").json()
        self.assertTrue(second["cached"])
        self.assertEqual(len(self.upstream.requests), 1)
        self.assertGreaterEqual(second["ageSeconds"], 0)

    def test_an_expired_entry_is_fetched_again(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.api.age_cache(self.api.CACHE_TTL_SECONDS + 1)
        again = self.http.get("/api/plugins/positronick/catalog/listings").json()
        self.assertFalse(again["cached"])
        self.assertEqual(len(self.upstream.requests), 2)

    def test_when_positronick_com_is_down_the_last_good_copy_is_served_and_marked_stale(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.api.age_cache(self.api.CACHE_TTL_SECONDS + 1)
        self.upstream.fail = httpx.ConnectError("down")
        body = self.http.get("/api/plugins/positronick/catalog/listings").json()
        self.assertTrue(body["ok"] and body["stale"] and body["cached"])
        self.assertEqual(body["json"]["listings"][0]["slug"], "a")

    def test_with_nothing_cached_a_failure_is_a_plain_502_without_the_url_or_a_stack(self):
        self.upstream.fail = httpx.ConnectError("getaddrinfo ENOTFOUND positronick.com /secret/path")
        response = self.http.get("/api/plugins/positronick/catalog/listings")
        self.assertEqual(response.status_code, 502)
        self.assertNotRegex(response.text, r"secret|ENOTFOUND|Traceback")

    def test_a_stale_copy_older_than_a_day_is_not_served(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.api.age_cache(self.api.MAX_STALE_SECONDS + 1)
        self.upstream.fail = httpx.ConnectError("down")
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 502)

    def test_concurrent_misses_make_one_upstream_request(self):
        import threading

        results = []

        def read():
            results.append(self.http.get("/api/plugins/positronick/catalog/listings").status_code)

        threads = [threading.Thread(target=read) for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results, [200] * 5)
        self.assertEqual(len(self.upstream.requests), 1)

    # ---- refusals ---------------------------------------------------------------------------------------------------
    def test_a_redirect_is_never_followed(self):
        self.upstream.responses["/api/listings"] = lambda: httpx.Response(302, headers={"location": "https://evil.example/x"})
        response = self.http.get("/api/plugins/positronick/catalog/listings")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_an_upstream_error_status_is_not_cached_and_is_reported(self):
        self.upstream.responses["/.well-known/skills/index.json"] = lambda: httpx.Response(404, text="nope", headers={"content-type": "text/html"})
        response = self.http.get("/api/plugins/positronick/catalog/skill-index")
        self.assertEqual(response.status_code, 404)  # production has no index until the catalog release ships: the app reads this as "not available"
        self.http.get("/api/plugins/positronick/catalog/skill-index")
        self.assertEqual(len(self.upstream.requests), 2)

    def test_the_wrong_content_type_is_refused(self):
        self.upstream.responses["/api/listings"] = lambda: httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 502)

    def test_invalid_json_is_refused(self):
        self.upstream.responses["/api/listings"] = lambda: httpx.Response(200, text="{nope", headers={"content-type": "application/json"})
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 502)

    def test_a_body_over_the_cap_is_refused(self):
        self.api.MAX_BYTES["listings"] = 1024
        big = {"listings": [{"slug": "x" * 2048}]}
        self.upstream.responses["/api/listings"] = json_ok(big)
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 502)

    # ---- one total deadline (0.9.0) -------------------------------------------------------------------------------
    # httpx's timeout is per phase: a host that drips a byte every few seconds never trips it. Each test patches CATALOG_TOTAL_SECONDS down on the loaded module.
    BUDGET = 1.0

    def drip(self, seconds, every=0.3):
        """Answer 200 JSON whose body is one byte per `every` seconds for `seconds` seconds."""
        class Drip(httpx.SyncByteStream):
            def __iter__(inner):
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    time.sleep(every)
                    yield b" "

        self.upstream.responses["/api/listings"] = lambda: httpx.Response(200, headers={"content-type": "application/json"}, stream=Drip())

    def drip_forever(self, every=0.3):
        """A body that never ends: one byte per `every` seconds until the test's cleanup sets the event."""
        import threading

        stop = threading.Event()
        self.addCleanup(stop.set)

        class Forever(httpx.SyncByteStream):
            def __iter__(inner):
                while not stop.wait(every):
                    yield b" "

        self.upstream.responses["/api/listings"] = lambda: httpx.Response(200, headers={"content-type": "application/json"}, stream=Forever())

    def threads_left(self):
        import threading

        return [t for t in threading.enumerate() if t.name == "positronick-catalog-get"]

    def wait_for_threads(self, limit=None):
        # Short on purpose: the drip tests drip for 10 s, so a thread whose per-chunk deadline is gone is still alive when this ends (the drips run 10-30 s or for ever).
        # A limit as long as the drip would let it finish by itself and hide that.
        limit = self.BUDGET + 1.5 if limit is None else limit
        end = time.monotonic() + limit
        while self.threads_left() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(self.threads_left(), [], "a catalog worker thread was left running: the per-chunk deadline (plugin_api._fetch_body) did not stop it")

    def timed_get(self, path="/api/plugins/positronick/catalog/listings"):
        started = time.monotonic()
        response = self.http.get(path)
        return response, time.monotonic() - started

    def timed_get_in_thread(self):
        """timed_get on its own thread, so a route that never answers fails the test (red) instead of hanging it."""
        import threading

        out = []
        worker = threading.Thread(target=lambda: out.append(self.timed_get()), daemon=True)
        worker.start()
        worker.join(self.BUDGET + 3.0)
        self.assertEqual(len(out), 1, "the route did not answer within the budget + 3 s")
        return out[0]

    def test_the_total_budget_is_under_the_apps_15_second_read_limit(self):
        self.assertLess(self.api.CATALOG_TOTAL_SECONDS, 15)
        self.assertEqual(self.api.CATALOG_TOTAL_SECONDS, 8.0)

    def test_a_host_that_drips_a_byte_is_cut_at_the_total_deadline_and_nothing_is_cached(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        self.drip(30)
        response, took = self.timed_get()
        self.assertLess(took, self.BUDGET + 0.5)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"], "The catalog timed out.")
        self.assertNotRegex(response.text, r"/api/listings|Traceback")
        self.assertEqual(self.api._cache, {})
        self.wait_for_threads()  # the per-chunk deadline stops the thread at its next chunk; the drip runs 30 s, the wait is BUDGET + 1.5 s

    def test_a_host_that_stays_silent_past_the_deadline_is_cut_the_same_way(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET

        def slow():
            time.sleep(self.BUDGET + 1.0)
            return httpx.Response(200, json={"listings": []})

        self.upstream.responses["/api/listings"] = slow
        response, took = self.timed_get()
        self.assertLess(took, self.BUDGET + 0.5)
        self.assertEqual((response.status_code, response.json()["error"]), (502, "The catalog timed out."))
        self.assertEqual(self.api._cache, {})
        self.wait_for_threads()

    def test_a_dripping_host_with_an_old_copy_cached_serves_the_copy_as_stale_within_the_deadline(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 200)
        self.api.age_cache(self.api.CACHE_TTL_SECONDS + 1)
        self.drip(10)
        response, took = self.timed_get()
        self.assertLess(took, self.BUDGET + 0.5)
        body = response.json()
        self.assertTrue(body["ok"] and body["stale"] and body["cached"])
        self.assertEqual(body["json"]["listings"][0]["slug"], "a")
        self.wait_for_threads()

    def test_a_thread_that_finishes_after_the_deadline_writes_no_cache_entry(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET

        class Late(httpx.SyncByteStream):
            def __iter__(inner):
                yield b'{"listings": [{"slug": "late"}]}'  # the whole body, before the deadline ...
                time.sleep(self_.BUDGET + 0.7)  # ... then the stream stalls past it and ends well: a complete, valid answer, too late

        self_ = self
        self.upstream.responses["/api/listings"] = lambda: httpx.Response(200, headers={"content-type": "application/json"}, stream=Late())
        response, took = self.timed_get()
        self.assertLess(took, self.BUDGET + 0.5)
        self.assertEqual((response.status_code, response.json()["error"]), (502, "The catalog timed out."))
        self.wait_for_threads()  # the thread ended with a good body in its own box
        self.assertEqual(self.api._cache, {}, "a late thread must never write an entry")
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/skill-index").status_code, 200)  # and the route still works

    def test_two_concurrent_requests_on_a_dripping_host_both_return_within_the_deadline(self):
        import threading

        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        self.drip(10)
        results = []

        def read():
            response, took = self.timed_get()
            results.append((response.status_code, response.json()["error"], took))

        threads = [threading.Thread(target=read) for _ in range(2)]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        self.assertEqual(len(results), 2)
        for status, error, took in results:
            self.assertEqual((status, error), (502, "The catalog timed out."))
            self.assertLess(took, self.BUDGET + 0.5)  # measured per request: the waiter does not get a second budget
        self.wait_for_threads()

    def test_a_body_that_never_ends_leaves_no_catalog_thread_behind_per_poll(self):
        # The per-chunk deadline alone ends the thread: nothing else stops a body that drips for ever (httpx's per-phase timeout never fires).
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        self.drip_forever()
        for _ in range(3):
            response, took = self.timed_get_in_thread()  # bounded: a route with no deadline fails here instead of hanging the suite
            self.assertEqual((response.status_code, response.json()["error"]), (502, "The catalog timed out."))
            self.assertLess(took, self.BUDGET + 0.5)
        self.wait_for_threads()  # within BUDGET + 1.5 s of the last answer: none of the 3 threads may be left, not even one
        self.assertEqual(self.api._cache, {})

    def test_a_waiter_that_does_not_get_the_lock_in_time_answers_like_a_timed_out_fetch(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        key = (self.api._origin_resolver(), "listings")
        lock = self.api._locks.setdefault(key, __import__("threading").Lock())
        self.assertTrue(lock.acquire(timeout=1))  # a holder that never lets go
        try:
            response, took = self.timed_get_in_thread()
            self.assertLess(took, self.BUDGET + 0.5)
            self.assertEqual((response.status_code, response.json()["error"]), (502, "The catalog timed out."))
            self.assertEqual(self.upstream.requests, [], "a waiter that never held the lock made no request")
            self.assertTrue(lock.locked(), "a waiter that never acquired the lock must not release it")
        finally:
            lock.release()
        self.assertEqual(self.http.get("/api/plugins/positronick/catalog/listings").status_code, 200)  # the lock works again

    def test_a_waiter_with_an_old_copy_serves_it_stale_when_the_lock_does_not_come(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.api.age_cache(self.api.CACHE_TTL_SECONDS + 1)
        lock = self.api._locks[(self.api._origin_resolver(), "listings")]
        self.assertTrue(lock.acquire(timeout=1))
        try:
            response, took = self.timed_get_in_thread()
        finally:
            lock.release()
        self.assertLess(took, self.BUDGET + 0.5)
        self.assertTrue(response.json()["stale"])

    def test_a_healthy_upstream_is_unaffected_by_a_short_budget(self):
        self.api.CATALOG_TOTAL_SECONDS = self.BUDGET
        response, took = self.timed_get()
        self.assertEqual(response.status_code, 200)
        self.assertLess(took, 0.5)
        self.wait_for_threads()

    # ---- origin -------------------------------------------------------------------------------------------------------
    def test_production_is_the_default_and_staging_is_only_the_one_known_value(self):
        self.assertEqual(self.api.resolve_origin({}), "https://positronick.com")
        self.assertEqual(self.api.resolve_origin({"POSITRONICK_CATALOG_ORIGIN": "https://positronick.ns.midika.it"}), "https://positronick.ns.midika.it")
        self.assertEqual(self.api.resolve_origin({"POSITRONICK_CATALOG_ORIGIN": "https://evil.example"}), "https://positronick.com")

    def test_the_cache_is_per_origin(self):
        self.http.get("/api/plugins/positronick/catalog/listings")
        self.api.set_origin_resolver(lambda: "https://positronick.ns.midika.it")
        again = self.http.get("/api/plugins/positronick/catalog/listings").json()
        self.assertFalse(again["cached"])
        self.assertEqual(again["origin"], "https://positronick.ns.midika.it")


class PluginFilesTest(unittest.TestCase):
    """The plugin as Hermes discovers it: manifests that parse, and nothing that reaches into Hermes's core."""

    def test_the_manifests_parse_and_declare_the_api_file(self):
        manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text())
        self.assertEqual(manifest["name"], "positronick")
        self.assertEqual(manifest["api"], "plugin_api.py")
        self.assertTrue(manifest["tab"]["hidden"], "we add no tab to Hermes's own dashboard")
        self.assertTrue((ROOT / "dashboard" / manifest["entry"]).exists())
        text = (ROOT / "plugin.yaml").read_text()
        self.assertIn("name: positronick", text)
        self.assertIn('requires_hermes: ">=0.23"', text)

    def test_register_adds_only_the_tools_the_two_prompt_sections_and_the_hooks(self):
        spec = importlib.util.spec_from_file_location("positronick_plugin", ROOT / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        calls = []

        class Ctx:
            def __getattr__(self, name):
                calls.append(name)
                return lambda *a, **k: None

        module.register(Ctx())
        self.addCleanup(sys.modules["positronick_delivery_watch"].stop)
        self.assertEqual(calls, ["register_tool", "register_tool", "register_tool", "register_tool",
                                 "register_system_prompt_section", "register_system_prompt_section",
                                 "register_hook", "register_hook", "register_hook", "register_hook", "register_hook",
                                 "register_hook", "register_hook", "register_hook", "register_hook", "register_hook", "register_hook"],
                         "four tools (three plus propose_plan), the ticket-meta and render-hint prompt sections and the post_tool_call, "
                         "post_compaction, pre_llm_call, pre_tool_call hooks, the board digest's second pre_llm_call, the step journal's earlier-run note (a third pre_llm_call) and its "
                         "second pre_tool_call and post_tool_call, and the step cap's three (pre_llm_call, pre_tool_call, post_tool_call); no commands")

    def test_it_imports_no_hermes_internals_at_module_level(self):
        source = (ROOT / "dashboard" / "plugin_api.py").read_text()
        top_level = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
        self.assertFalse([line for line in top_level if "hermes" in line.lower()], top_level)


if __name__ == "__main__":
    unittest.main()
