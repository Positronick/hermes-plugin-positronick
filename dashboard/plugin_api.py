"""Positronick plugin API, mounted by Hermes at /api/plugins/positronick/ (behind the dashboard's normal auth).

Routes:
  /health                 -> {plugin, version, api, hermes, features}   (the app's feature test: 404 means "not installed")
  /catalog/listings       -> positronick.com /api/listings, cached
  /catalog/skill-index    -> positronick.com /.well-known/skills/index.json, cached
  /ticket-meta            -> GET items of one board (v0.2, plugin-owned size / due / milestone)
  /ticket-meta/export     -> GET every row (declared before the two-segment item route)
  /ticket-meta/{board}/{task_id} -> PUT one item
  /ticket-meta/prune      -> POST delete rows the board no longer has (dry run by default)
  /pins                   -> GET pins of one chat, or changes since a seq (v0.3)
  /pins/export            -> GET every pin and keep flag (declared before the item route)
  /pins/{pin_id}          -> PUT create/update, DELETE tombstone
  /pin-keep/{chat}        -> GET/PUT whether Hermes' session "pinned" flag was set by us
  /proxy                  -> GET global settings, every bot override, and the defaults (v0.4)
  /proxy/global           -> PUT the global settings (declared before the bot routes)
  /proxy/effective        -> GET the settings one bot would use, with their source
  /proxy/status           -> GET what each Hermes process did with the runtime patches
  /proxy/bot/{name}       -> PUT one bot's override, DELETE it to inherit global
  /memory-review/sweep    -> POST decide the staged memory changes of the profile this route runs for, at most 10, and stop calling
                             the judge after 25 s (?profile=&dry_run=; 409 busy, 400 bad profile, 400 wrong_profile) (v0.5)
  /memory-review/log      -> GET what the sweep decided for that profile since a time (?profile=&since=<epoch s>), without the payloads
  /memory-review/undo/{decision_id} -> POST put an applied change back ({ok, error?, before?}); a row of another profile is refused
  (these routes serve only the profile they run in: ``profile`` defaults to the one this route runs for, and an explicit
  profile that differs answers 400 {"error": "wrong_profile"}; Hermes forwards a bot's request to that bot's own plugin host)
  (every /memory-review route answers {"enabled": false} and writes nothing when POSITRONICK_MEMORY_REVIEW=off, read on each
  request from the dashboard's own environment, so to set it from outside, restart the dashboard; and
  {"enabled": false, "reason": "hermes internals changed"}, with no "memory_review" in the health features, when this
  Hermes lacks a private name the review needs)
  /deliveries/{id}?bot=   -> GET how one message_agent send is getting on, for the bot that sent it (v0.5)
  /app-chats/{session_id} -> PUT marks a chat as made by the Positronick app, GET {marked} (D-C8; the prompt hint keys on it)
  /plan-mode/{session_id} -> PUT {on} switches plan mode for a chat, GET {on, since} (D-C2; the pre_tool_call hook keys on it)
  /cards                  -> GET the cards of every bot, newest change first, at most 100 (?state=open|answered|all&bot=&since=<unix ms>) (v0.12)
  /cards/{bot}/{id}       -> GET one card with its versions and lines
  /cards/{bot}/{id}/choice -> POST the person's answer, stored once (409 answered / changed / closed)
  /cards/{bot}/{id}/undelivered -> POST the answer did not reach the chat: leave it to the bot's next turn
  /cards/{bot}/{id}/reply, /seen, /read -> POST a line under the card, a version was shown, a note was read
  /quota                  -> GET the subscription numbers of Claude, SuperGrok and ChatGPT/Codex for the profile this route runs in (?profile=&refresh=1;
                             400 wrong_profile; cached 5 min, an upstream read at most once per 5 minutes) (v0.7)
  /usage                  -> GET the subscription / API cost split per route and per day, and the top 20 chats, from this profile's state.db opened read only
                             (?profile=&days=1..365, default 30; 400 wrong_profile; 200 unsupported_schema; 503 state_unavailable; cached 60 s) (v0.8)
  /needs-you              -> GET the kanban cards blocked on the person (block kind needs_input) on every board that is not archived, newest
                             block first, each with the bot's reason, its last comment and the choices it offered; boards are opened read only (v0.9)
  /needs-you/{board}/{task_id}/answer -> POST {text, resume?, author?}: the answer is written as a comment and the card is unblocked, both through
                             stock's own kanban calls (resume false: comment only); 400 bad_request, 404 not_found, 409 not_waiting,
                             409 / 503 not_resumed (the comment was saved; the unblock changed nothing / failed)
  /accounts/rules         -> GET the rules for switching accounts: global, every bot override and the defaults
  /accounts/rules/global  -> PUT the global rules
  /accounts/rules/bot/{name} -> PUT this bot's override, DELETE it to inherit global (400 wrong_profile for another bot)
  /accounts/state         -> GET what each of this bot's accounts can do now (?profile=; 400 wrong_profile, 503 when the account file cannot be read)
  /accounts/undo          -> POST {provider, account}: try a set-aside account now (?profile=; 404 unknown, 409 inherited: it is the default bot's)
  (a write under /accounts/rules with a stale if_updated_at answers 409)

The proxy is incapable of anything else: GET only, https, one pinned host, two fixed upstream paths chosen by us (the caller
supplies no URL, path or query), no cookies or credentials, no redirects, an 8 s timeout per phase and 8 s in total, a size cap, and a cache (5 minutes
fresh; the last good copy up to a day old is served, marked stale, when positronick.com is unreachable).

Documented surfaces only: FastAPI + httpx (both ship with Hermes). Handlers are plain `def`, which Hermes runs in a worker
thread, so a slow fetch never blocks its event loop. Imports no Hermes internals at module level; the ticket-meta storage
module (pure stdlib sqlite3) is loaded by file path because Hermes loads this file outside a package.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

PLUGIN_NAME = "positronick"
PLUGIN_VERSION = "0.12.0"
API_VERSION = 9
# app_chats and plan_mode are listed so the answer is complete (the app finds them by a 404 today, not by this list). memory_review is dropped
# below if Hermes's internals changed.
FEATURES = ["catalog", "ticket_meta", "pins", "proxy", "memory_review", "bot_delivery", "app_chats", "plan_mode", "quota", "usage", "quota_accounts", "litellm", "needs_you", "cards", "account_switch"]

PLUGIN_DIR = Path(__file__).resolve().parent.parent
HELPER_FILES = ("ticket_meta.py", "pins.py", "app_chats.py", "plan_mode.py", "proxy_settings.py", "proxy_runtime.py",
                "quota.py", "litellm.py", "usage.py", "needs_you.py", "memory_review.py", "delivery_watch.py",
                "cards.py", "account_rules.py", "account_state.py", "account_switch.py")


def _is_own_helper(module: Any, filename: str) -> bool:
    """True when *module* was loaded from this plugin folder's *filename*, also when that file has changed since (see ``_is_current``)."""
    file = getattr(module, "__file__", None)
    if not file:
        return False
    try:
        return Path(file).resolve() == (PLUGIN_DIR / filename).resolve()
    except OSError:
        return False


def _helper_namespace() -> str:
    """Module-name prefix for this API's helpers.

    Shared names (``positronick_ticket_meta`` ...) are used when nothing else holds them, so the test suite and the plugin half share one
    copy as before. When another plugin version (a bot profile's older copy in the gateway) already holds a shared name, this API uses
    its own folder-private names for every helper (``positronick__<folder id>__ticket_meta`` ...): it never returns or overwrites the other
    version's module objects.
    """
    for filename in HELPER_FILES:
        canonical = "positronick_" + Path(filename).stem
        if canonical in sys.modules and not _is_own_helper(sys.modules.get(canonical), filename):
            digest = hashlib.sha1(str(PLUGIN_DIR).encode("utf-8")).hexdigest()[:10]
            return f"positronick__{digest}__"
    return "positronick_"


HELPER_NAMESPACE = _helper_namespace()


def _is_current(module: Any, filename: str) -> bool:
    """True when *module* carries the fingerprint of *filename* as it is on disk now. A copy without one is old, or did not load to its end."""
    try:
        now = (PLUGIN_DIR / filename).stat()
    except OSError:
        return False
    return getattr(module, "_positronick_fingerprint", None) == (now.st_mtime_ns, now.st_size)


def _drop_old_helpers() -> None:
    """After an update in place, forget the helpers under this API's names that are not the files on disk any more, so they are loaded anew.

    Helpers hold on to each other from the moment they load, so one that holds an old helper, or one that was replaced meanwhile, goes too.
    What the bot half has just loaded is current and stays: both halves share it. The bot half may not run in this process, so the old
    proxy wrappers are taken off and the old watcher's thread is stopped here too.
    """
    names = {HELPER_NAMESPACE + Path(filename).stem: filename for filename in HELPER_FILES}
    loaded = {name: sys.modules[name] for name in names if name in sys.modules}
    old = {name for name, module in loaded.items() if not _is_current(module, names[name])}

    def holds_an_old_one(module: Any) -> bool:
        held = [value for value in list(vars(module).values()) if isinstance(value, types.ModuleType) and value.__name__ in names]
        return any(value.__name__ in old or sys.modules.get(value.__name__) is not value for value in held)

    while True:
        more = {name for name, module in loaded.items() if name not in old and holds_an_old_one(module)}
        if not more:
            break
        old |= more
    for stem, clean_up in (("proxy_runtime", "revert"), ("delivery_watch", "stop")):
        if HELPER_NAMESPACE + stem in old:
            try:
                getattr(loaded[HELPER_NAMESPACE + stem], clean_up)()
            except Exception:  # noqa: BLE001 - an old copy that cannot clean up must not stop the new one
                pass
    for name in old:
        sys.modules.pop(name, None)


_drop_old_helpers()


def _load_helper(filename: str):
    """Load a helper file from this plugin folder by path (Hermes loads this file outside a package).

    A cached module is reused only when it came from this folder and this API's namespace (``_drop_old_helpers`` has removed the old ones);
    helpers load each other under the same prefix (see their ``_sibling_module_name``)."""
    name = HELPER_NAMESPACE + Path(filename).stem
    module = sys.modules.get(name)
    if module is not None and _is_own_helper(module, filename):
        return module
    path = PLUGIN_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_helper("ticket_meta.py")
pins = _load_helper("pins.py")
app_chats = _load_helper("app_chats.py")
plan_mode = _load_helper("plan_mode.py")
proxy_settings = _load_helper("proxy_settings.py")
proxy_runtime = _load_helper("proxy_runtime.py")
quota = _load_helper("quota.py")
litellm = _load_helper("litellm.py")
usage = _load_helper("usage.py")
needs_you = _load_helper("needs_you.py")
cards = _load_helper("cards.py")
account_rules = _load_helper("account_rules.py")
account_state = _load_helper("account_state.py")
account_switch = _load_helper("account_switch.py")
memory_review = _load_helper("memory_review.py")
if memory_review.INTERNALS_MISSING:  # the startup check: the routes answer enabled:false, and the app sees no feature
    FEATURES.remove("memory_review")
delivery_watch = _load_helper("delivery_watch.py")

PRODUCTION_ORIGIN = "https://positronick.com"
STAGING_ORIGIN = "https://positronick.ns.midika.it"
ORIGIN_ENV = "POSITRONICK_CATALOG_ORIGIN"

CACHE_TTL_SECONDS = 300
MAX_STALE_SECONDS = 24 * 60 * 60
TIMEOUT_SECONDS = 8.0  # httpx's timeout, which is per phase (connect, each read, ...)
CATALOG_TOTAL_SECONDS = 8.0  # one catalog request in TOTAL, lock wait included: under the app's 15 s read limit
TIMED_OUT = "The catalog timed out."
MAX_BYTES: Dict[str, int] = {"listings": 4 * 1024 * 1024, "skill-index": 1024 * 1024}

# The only two things this plugin can fetch, by our own name for them. The caller never supplies a path.
UPSTREAM_PATHS: Dict[str, str] = {"listings": "/api/listings", "skill-index": "/.well-known/skills/index.json"}

router = APIRouter()
_log = logging.getLogger("positronick.plugin_api")


def resolve_origin(env: Optional[Dict[str, str]] = None) -> str:
    """Production, or the one known staging origin when POSITRONICK_CATALOG_ORIGIN names exactly it. Never anything else."""
    env = os.environ if env is None else env
    return STAGING_ORIGIN if env.get(ORIGIN_ENV) == STAGING_ORIGIN else PRODUCTION_ORIGIN


_origin_resolver: Callable[[], str] = resolve_origin
_client_factory: Callable[[], httpx.Client] = lambda: httpx.Client(
    follow_redirects=False,  # a redirect could lead off the pinned host
    trust_env=False,  # no netrc credentials, no proxy env: an anonymous request
    timeout=TIMEOUT_SECONDS,
    headers={"Accept": "application/json", "User-Agent": f"Positronick-Hermes-Plugin/{PLUGIN_VERSION}"},
)

_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
_locks: Dict[Tuple[str, str], threading.Lock] = {}
_guard = threading.Lock()


# -- test seams (module-level so a test can replace the network and the clock without touching the routes) --------------
def set_client_factory(factory: Callable[[], httpx.Client]) -> None:
    global _client_factory
    _client_factory = factory


def set_origin_resolver(resolver: Callable[[], str]) -> None:
    global _origin_resolver
    _origin_resolver = resolver


def reset_cache() -> None:
    global _origin_resolver
    _origin_resolver = resolve_origin
    with _guard:
        _cache.clear()
        _locks.clear()


def age_cache(seconds: float) -> None:
    """Pretend every cached entry is `seconds` older (tests)."""
    with _guard:
        for entry in _cache.values():
            entry["at"] -= seconds


def _hermes_version() -> str:
    """Hermes's version: ``hermes_cli.version_info.get_version_info().base_version`` first (since 1.0 the version lives in the install stamp, and the package
    metadata is whatever an old install left: one 1.0.6 install said 0.21.4), then the package metadata (0.23.x has no version_info), else "unknown". A source
    checkout reports 0.0.0 in the metadata: that reads as "unknown". Each source is tried inside its own try: any failure moves on, never an error."""
    try:
        from hermes_cli.version_info import get_version_info

        found = str(get_version_info().base_version or "").strip()
        if found and found != "0.0.0":
            return found
    except Exception:  # noqa: BLE001 - an older Hermes has no version_info
        pass
    try:
        from importlib.metadata import version

        found = version("hermes-agent")
    except Exception:  # noqa: BLE001 - any failure reads as "unknown", never an error
        return "unknown"
    return "unknown" if found in ("", "0.0.0") else found


@router.get("/health")
def health() -> Dict[str, Any]:
    return {"plugin": PLUGIN_NAME, "version": PLUGIN_VERSION, "api": API_VERSION,
            "hermes": _hermes_version(), "features": list(FEATURES)}


@router.get("/deliveries/{delivery_id}")
def get_delivery(delivery_id: str, bot: str = Query(...)) -> Dict[str, Any]:
    """How one ``message_agent`` send is getting on, for the bot that sent it (v0.5, D9').

    The owner gets ``{delivery_id, status, from, to, updated_at}``. A bad id, an unknown id, a bad bot name, a delivery of another
    bot and an unreadable receipt all get ``{delivery_id, status: null}``, so they cannot be told apart. Never the message, the
    reply, a principal or a home. Read-only; the dashboard's own auth sits in front of every plugin route.
    """
    shown = delivery_watch.owned_receipt(delivery_id, bot)
    return shown if shown is not None else {"delivery_id": delivery_id, "status": None}


class _Refused(Exception):
    """A fetch we will not use. `status` is what the caller is told (502 unless the origin itself answered 4xx)."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


def _fetch_body(factory: Callable[[], httpx.Client], url: str, cap: int, deadline: float) -> bytearray:
    """The body (at most ``cap`` bytes) of one GET, no redirect. Runs in ``_fetch``'s worker thread and hands its result to nobody but that call's own ``box``."""
    body = bytearray()
    with factory() as client:
        with client.stream("GET", url) as response:
            if 300 <= response.status_code < 400:
                raise _Refused("The catalog redirected, which is not followed.")
            if response.status_code != 200:
                raise _Refused(f"The catalog answered {response.status_code}.", 404 if response.status_code == 404 else 502)
            if "application/json" not in response.headers.get("content-type", "").lower():
                raise _Refused("The catalog answered an unexpected content type.")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise _Refused("The catalog answer is too large.")
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > cap:
                    raise _Refused("The catalog answer is too large.")
                if time.monotonic() > deadline:
                    raise _Refused(TIMED_OUT)
    return body


def _fetch(origin: str, name: str, deadline: Optional[float] = None) -> Any:
    """One catalog GET in ``CATALOG_TOTAL_SECONDS`` in TOTAL (or until ``deadline``, a ``time.monotonic()`` value, when the caller has spent part of the budget).

    httpx's timeout is per phase: a host that sends a byte every few seconds never trips it. So the GET runs in a daemon worker thread that the caller waits for at
    most the budget, and the body loop checks the same deadline per chunk. A thread left behind stops at its next chunk or at httpx's per-phase timeout; it writes
    only into its own local ``box``, which nobody reads after the deadline, and it never touches the cache (``_read`` writes it, after this returns)."""
    own = time.monotonic() + CATALOG_TOTAL_SECONDS
    deadline = own if deadline is None else min(own, deadline)
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Refused(TIMED_OUT)
    url = origin + UPSTREAM_PATHS[name]
    cap = MAX_BYTES[name]
    factory = _client_factory  # read here, in the caller: a thread left behind never looks at a seam that was changed later
    done = threading.Event()
    box: Dict[str, Any] = {}

    def work() -> None:
        try:
            box["body"] = _fetch_body(factory, url, cap, deadline)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller, which turns it into fixed text
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=work, name="positronick-catalog-get", daemon=True).start()
    if not done.wait(left):
        raise _Refused(TIMED_OUT)
    error = box.get("error")
    if isinstance(error, _Refused):
        raise error
    if isinstance(error, httpx.TimeoutException):
        raise _Refused(TIMED_OUT) from None
    if isinstance(error, httpx.HTTPError):
        raise _Refused("Could not reach the catalog.") from None
    if error is not None:
        raise error
    try:
        return json.loads(bytes(box["body"]))
    except ValueError:
        raise _Refused("The catalog answer is not valid JSON.") from None


def _answer(origin: str, entry: Dict[str, Any], *, cached: bool, stale: bool) -> Dict[str, Any]:
    return {
        "ok": True,
        "status": 200,
        "json": entry["json"],
        "origin": origin,
        "cached": cached,
        "stale": stale,
        "ageSeconds": max(0, int(time.time() - entry["at"])) if cached else 0,
    }


def _read(name: str) -> JSONResponse:
    origin = _origin_resolver()
    key = (origin, name)
    deadline = time.monotonic() + CATALOG_TOTAL_SECONDS  # one budget for the lock wait and the fetch together
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    acquired = lock.acquire(timeout=max(0.0, deadline - time.monotonic()))  # concurrent misses wait here and then find the cache filled: one upstream request
    try:
        entry = _cache.get(key)
        now = time.time()
        if entry and now - entry["at"] < CACHE_TTL_SECONDS:
            return JSONResponse(_answer(origin, entry, cached=True, stale=False))
        try:
            if not acquired:  # the holder is still fetching (a dripping host): this waiter answers like a fetch that timed out
                raise _Refused(TIMED_OUT)
            data = _fetch(origin, name, deadline)
        except _Refused as refused:
            if entry and now - entry["at"] < MAX_STALE_SECONDS and refused.status != 404:
                return JSONResponse(_answer(origin, entry, cached=True, stale=True))
            return JSONResponse({"ok": False, "status": refused.status, "error": refused.message, "origin": origin}, status_code=refused.status)
        entry = {"json": data, "at": time.time()}
        with _guard:  # the only cache write, here in the caller after the wait: a thread left behind never writes an entry
            _cache[key] = entry
        return JSONResponse(_answer(origin, entry, cached=False, stale=False))
    finally:
        if acquired:
            lock.release()


@router.get("/catalog/listings")
def catalog_listings() -> JSONResponse:
    return _read("listings")


@router.get("/catalog/skill-index")
def catalog_skill_index() -> JSONResponse:
    return _read("skill-index")


# -- ticket meta (v0.2) ------------------------------------------------------------------------------------------------
def _meta_error(message: str, status: int = 400) -> JSONResponse:
    # `detail` repeats the sentence: the app's transport surfaces that key, so a refusal reaches the person in words.
    return JSONResponse({"ok": False, "error": message, "detail": message}, status_code=status)


@router.get("/ticket-meta/export")
def ticket_meta_export(board: Optional[str] = None) -> JSONResponse:
    try:
        items = ticket_meta.export_items(board)
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"items": items})


@router.get("/ticket-meta")
def ticket_meta_list(board: Optional[str] = None, ids: Optional[str] = None) -> JSONResponse:
    if board is None:
        return _meta_error("board is required.")
    try:
        wanted = None
        if ids is not None:
            wanted = [part.strip() for part in ids.split(",") if part.strip()]
            if len(wanted) > 500:
                return _meta_error("ids is limited to 500 task ids.")
        items = ticket_meta.get_items(board, wanted)
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"items": items})


@router.post("/ticket-meta/prune")
def ticket_meta_prune(body: Dict[str, Any]) -> JSONResponse:
    if "board" not in body:
        return _meta_error("board is required.")
    try:
        result = ticket_meta.prune(
            body["board"],
            body.get("live_ids"),
            dry_run=body.get("dry_run", True),
            allow_empty=body.get("allow_empty", False),
        )
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse(result)


@router.put("/ticket-meta/{board}/{task_id}")
def ticket_meta_put(board: str, task_id: str, body: Dict[str, Any]) -> JSONResponse:
    payload = dict(body)
    if_updated_at = payload.pop("if_updated_at", None)
    try:
        item = ticket_meta.put_item(board, task_id, payload, if_updated_at=if_updated_at, updated_by="app")
    except ticket_meta.ConflictError as exc:
        return JSONResponse({"ok": False, "error": exc.message, "current": exc.current}, status_code=409)
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"ok": True, "item": item})


# -- needs you (v0.9) --------------------------------------------------------------------------------------------------
# A sign-in that names a shared credential, not a person (the dashboard's session token): its answers are signed like a loopback one.
_NON_PERSON_LOGINS = frozenset({"session-token"})


def _needs_you_error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "detail": message}, status_code=status)


def _answer_author(request: Request, client_author: Any) -> str:
    """Who an answer is from: the signed-in person (never an e-mail address: a comment is task context sent to model providers), else the
    name the client sent, else the OS account that runs this Hermes."""
    session = getattr(request.state, "session", None)
    if session is not None and getattr(session, "provider", "") not in _NON_PERSON_LOGINS:
        for attr in ("display_name", "user_id"):
            value = str(getattr(session, attr, "") or "").strip().partition("@")[0].strip()
            if value:
                return value[:80]
    return (client_author.strip()[:80] if isinstance(client_author, str) else "") or needs_you.host_user() or "dashboard"


@router.get("/needs-you")
def needs_you_list() -> JSONResponse:
    try:
        return JSONResponse(needs_you.list_items())
    except Exception as exc:  # noqa: BLE001 - stock's kanban missing or changed: a clear 503, never a 500 with a traceback
        _log.warning("needs-you list unavailable: %s", exc)
        return _needs_you_error("unavailable", f"The boards could not be read ({type(exc).__name__}).", 503)


@router.post("/needs-you/{board}/{task_id}/answer")
def needs_you_answer(board: str, task_id: str, request: Request, body: Optional[Dict[str, Any]] = None) -> JSONResponse:
    payload = body if isinstance(body, dict) else {}
    try:
        result = needs_you.answer(board, task_id, payload.get("text"), author=_answer_author(request, payload.get("author")),
                                  resume=payload.get("resume", True))
    except needs_you.NotFound as exc:
        return _needs_you_error("not_found", str(exc), 404)
    except needs_you.NotWaiting as exc:
        return _needs_you_error("not_waiting", str(exc), 409)
    except needs_you.NotResumed as exc:  # the comment is on the card; the unblock is not done
        if exc.failed:
            _log.warning("needs-you answer saved but not resumed: %s", exc)
        return JSONResponse({"ok": False, "error": "not_resumed", "detail": str(exc), "comment_saved": True, "status": exc.status},
                            status_code=503 if exc.failed else 409)
    except ValueError as exc:
        return _needs_you_error("bad_request", str(exc), 400)
    except Exception as exc:  # noqa: BLE001 - a board that cannot be written (locked, read-only, stock changed)
        _log.warning("needs-you answer failed: %s", exc)
        return _needs_you_error("unavailable", f"The card could not be updated ({type(exc).__name__}).", 503)
    return JSONResponse(result)


# -- pins (v0.3) -------------------------------------------------------------------------------------------------------
@router.get("/pins/export")
def pins_export() -> JSONResponse:
    try:
        return JSONResponse(pins.export_pins())
    except ValueError as exc:
        return _meta_error(str(exc))


@router.get("/pins")
def pins_list(chat: Optional[str] = None, since: Optional[int] = None,
              bot: Optional[str] = None) -> JSONResponse:
    try:
        result = pins.list_pins(chat=chat, since=since, include_deleted=False)
    except ValueError as exc:
        return _meta_error(str(exc))
    if bot is not None:
        result["pins"] = [pin for pin in result["pins"] if pin["bot"] == bot]
    return JSONResponse(result)


@router.put("/pins/{pin_id}")
def pins_put(pin_id: str, body: Dict[str, Any]) -> JSONResponse:
    payload = dict(body)
    if_updated_at = payload.pop("if_updated_at", None)
    try:
        pin = pins.put_pin(pin_id, payload, if_updated_at=if_updated_at, updated_by="app")
    except pins.ConflictError as exc:
        return JSONResponse({"ok": False, "error": exc.message, "current": exc.current}, status_code=409)
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"ok": True, "pin": pin})


@router.delete("/pins/{pin_id}")
def pins_delete(pin_id: str, if_updated_at: Optional[int] = None) -> JSONResponse:
    try:
        pin = pins.delete_pin(pin_id, if_updated_at=if_updated_at, updated_by="app")
    except pins.ConflictError as exc:
        return JSONResponse({"ok": False, "error": exc.message, "current": exc.current}, status_code=409)
    except ValueError as exc:
        return _meta_error(str(exc), 404 if "not found" in str(exc) else 400)
    return JSONResponse({"ok": True, "pin": pin})


@router.put("/pin-keep/{chat}")
def pin_keep_put(chat: str, body: Dict[str, Any]) -> JSONResponse:
    if "set_by_us" not in body:
        return _meta_error("set_by_us is required.")
    try:
        pins.set_keep(chat, body["set_by_us"])
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"ok": True})


@router.get("/pin-keep/{chat}")
def pin_keep_get(chat: str) -> JSONResponse:
    try:
        value = pins.get_keep(chat)
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({"set_by_us": value})


# -- proxy settings (v0.4) ---------------------------------------------------------------------------------------------
# Literal routes are declared before /proxy/bot/{name} so they are never swallowed by it.
@router.get("/proxy")
def proxy_get() -> JSONResponse:
    try:
        listed = proxy_settings.list_settings()
    except ValueError as exc:
        return _meta_error(str(exc))
    return JSONResponse({**listed, "defaults": proxy_settings.DEFAULTS})


@router.put("/proxy/global")
def proxy_put_global(body: Dict[str, Any]) -> JSONResponse:
    return _proxy_put("global", body)


@router.get("/proxy/effective")
def proxy_effective(bot: Optional[str] = None) -> JSONResponse:
    return JSONResponse({"effective": proxy_settings.effective(bot)})


@router.get("/proxy/status")
def proxy_status() -> JSONResponse:
    return JSONResponse(proxy_settings.runtime_status())


@router.put("/proxy/bot/{name}")
def proxy_put_bot(name: str, body: Dict[str, Any]) -> JSONResponse:
    return _proxy_put(f"bot:{name}", body)


@router.delete("/proxy/bot/{name}")
def proxy_delete_bot(name: str) -> JSONResponse:
    try:
        deleted = proxy_settings.delete_settings(f"bot:{name}")
    except ValueError as exc:
        return _meta_error(str(exc))
    _sync_proxy_runtime()
    return JSONResponse({"ok": True, "deleted": deleted})


def _sync_proxy_runtime() -> None:
    """Install the runtime wrappers in this process now that a proxy setting changed (or remove them when none is stored).

    Never raises: a setting is saved even if the runtime cannot be updated here; other processes pick it up on their next
    ``pre_llm_call``.
    """
    try:
        proxy_runtime.sync_with_store()
    except Exception:  # noqa: BLE001 - a runtime refresh must never fail the write
        pass


def _proxy_put(scope: str, body: Dict[str, Any]) -> JSONResponse:
    payload = dict(body)
    if_updated_at = payload.pop("if_updated_at", None)
    try:
        settings = proxy_settings.put_settings(scope, payload, if_updated_at=if_updated_at,
                                               updated_by="app")
    except proxy_settings.ConflictError as exc:
        return JSONResponse({"ok": False, "error": exc.message, "detail": exc.message, "current": exc.current},
                            status_code=409)
    except ValueError as exc:
        return _meta_error(str(exc))
    _sync_proxy_runtime()
    return JSONResponse({"ok": True, "settings": settings})


# -- quota (v0.7) -------------------------------------------------------------------------------------------------------
@router.get("/quota")
def get_quota(profile: Optional[str] = None, refresh: bool = False) -> JSONResponse:
    """The subscription numbers of Claude, SuperGrok and ChatGPT / Codex for the profile this route runs in. Hermes logins are per
    profile, so an explicit ``profile`` that is not the serving one answers 400 ``wrong_profile`` before anything is read or called. ``refresh=1``
    asks for new numbers but never makes an upstream call less than 300 s after the last one (at most every 5 minutes). Each row's ``login`` (Q2) is the login health, read only (see quota.py)."""
    own = ticket_meta.profile_name() or "default"
    if profile is not None and profile.strip():
        try:
            wanted = memory_review.normalize_profile(profile)
        except ValueError:  # not even a profile name: it is not this one either
            wanted = None
        if wanted is None or wanted != (own.strip().lower() if own.strip().lower() != "default" else "default"):
            return _wrong_profile(memory_review.WrongProfile(f"this process serves profile {own!r} only."))
    return JSONResponse(quota.build_answer(own, refresh=refresh))


# -- accounts: rules, state, undo ----------------------------------------------------------------------------------------
# No answer and no log line holds a key, a token, an email or a path: accounts are hashes, and an error is told by its kind or by our own sentence.
# Like /quota, the per-bot routes serve only the bot they run in; the global rules hold for every bot and can be written from any of them.
def _account_error(code: str, message: str, status: int, **more: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "detail": message, **more}, status_code=status)


def _accounts_answer(check: Callable[[], Any], work: Callable[[Any], Dict[str, Any]] = lambda answer: answer) -> JSONResponse:
    """*check* validates with our own sentences and may be all there is to do; *work* gets its answer and calls Hermes, whose error texts are never shown."""
    try:
        checked = check()
    except ValueError as exc:  # includes a bad bot name
        return _wrong_profile(exc) if isinstance(exc, memory_review.WrongProfile) else _meta_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _accounts_failure(exc)
    try:
        return JSONResponse(work(checked))
    except Exception as exc:  # noqa: BLE001
        return _accounts_failure(exc)


def _accounts_failure(error: Exception) -> JSONResponse:
    try:
        raise error
    except account_rules.ConflictError as exc:
        return _account_error("conflict", exc.message, 409, current=exc.current)
    except account_switch.UnknownAccount:
        return _account_error("unknown_account", "This bot has no such account.", 404)
    except account_switch.Inherited:
        return _account_error("inherited", "This account belongs to the default bot. Try it again there.", 409, bot="default")
    except account_switch.Unavailable as exc:
        return _account_error("unavailable", f"Not possible with this version of Hermes: {exc}.", 503)
    except account_state.Unreadable:
        return _account_error("accounts_unreadable", "Hermes's account file could not be read.", 503)
    except TimeoutError:
        return _account_error("busy", "Hermes is using its account file. Try again in a moment.", 503)
    except Exception as exc:  # noqa: BLE001 - one that got out would be logged with its message
        _log.warning("accounts: the request failed (%s)", type(exc).__name__)
        return _account_error("failed", "The accounts could not be read or changed. Try again in a moment.", 503)


def _put_rules(scope: str, body: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(body)
    if_updated_at = payload.pop("if_updated_at", None)
    return {"ok": True, "rules": account_rules.put_rules(scope, payload, if_updated_at=if_updated_at, updated_by="app")}


@router.get("/accounts/rules")
def accounts_rules_get() -> JSONResponse:
    return _accounts_answer(lambda: {**account_rules.list_rules(), "defaults": account_rules.DEFAULTS})


@router.put("/accounts/rules/global")
def accounts_rules_put_global(body: Dict[str, Any]) -> JSONResponse:
    return _accounts_answer(lambda: _put_rules("global", body))


@router.put("/accounts/rules/bot/{name}")
def accounts_rules_put_bot(name: str, body: Dict[str, Any]) -> JSONResponse:
    return _accounts_answer(lambda: _put_rules(_own_scope(name), body))


@router.delete("/accounts/rules/bot/{name}")
def accounts_rules_delete_bot(name: str, if_updated_at: Optional[int] = None) -> JSONResponse:
    return _accounts_answer(lambda: {"ok": True, "deleted": account_rules.delete_rules(_own_scope(name), if_updated_at=if_updated_at)})


def _accounts_bot(profile: Optional[str]) -> str:
    """The bot this route runs for. Raises ``memory_review.WrongProfile`` for another name and ``ValueError`` for one that is none."""
    own = ticket_meta.profile_name() or "default"
    if profile is not None and profile.strip() and memory_review.normalize_profile(profile) != own.strip().lower():
        raise memory_review.WrongProfile(f"this process serves profile {own!r} only.")
    return own


def _own_scope(name: str) -> str:
    account_rules.validate_scope(f"bot:{name}")  # a blank name is no bot, and not this one either
    return f"bot:{_accounts_bot(name)}"


@router.get("/accounts/state")
def accounts_state_get(profile: Optional[str] = None) -> JSONResponse:
    """``rules`` are the ones this bot goes by; ``switch`` says whether this Hermes has all that the switching for tickets needs."""
    def work(own: str) -> Dict[str, Any]:
        return {"profile": own, "rules": account_rules.effective(own), "switch": account_switch.status(), "early": "not yet",
                "providers": [{"provider": name, "accounts": account_state.states(own, name)} for name in account_state.providers(own)]}
    return _accounts_answer(lambda: _accounts_bot(profile), work)


@router.post("/accounts/undo")
def accounts_undo(profile: Optional[str] = None, body: Any = Body(None)) -> JSONResponse:
    """``undone`` is false when nothing held the account back (a second undo, for example)."""
    def check() -> Tuple[str, str]:
        _accounts_bot(profile)
        provider, account = (body.get("provider"), body.get("account")) if isinstance(body, dict) else (None, None)
        if not (isinstance(provider, str) and provider.strip() and isinstance(account, str) and account):
            raise ValueError("provider and account are required.")
        return provider.strip().lower(), account
    return _accounts_answer(check, lambda wanted: {"ok": True, "undone": account_switch.undo(*wanted, account_state)})


# -- usage (v0.8) -------------------------------------------------------------------------------------------------------
@router.get("/usage")
def get_usage(profile: Optional[str] = None, days: int = Query(30, ge=1, le=365)) -> JSONResponse:
    """The subscription / API split per route, per day, and the top chats of the profile this route runs in. ``state.db`` is opened
    read only (see usage.py). An explicit ``profile`` that is not the serving one answers 400 ``wrong_profile`` before the store is touched. A schema
    that lacks a column answers 200 ``{"ok": false, "error": "unsupported_schema", "missing": [...]}``; a store that cannot be read answers 503
    ``{"ok": false, "error": "state_unavailable"}`` (no path, no SQLite text). Cached 60 s per (profile, days)."""
    own = ticket_meta.profile_name() or "default"
    if profile is not None and profile.strip():
        try:
            wanted = memory_review.normalize_profile(profile)
        except ValueError:
            wanted = None
        if wanted is None or wanted != (own.strip().lower() if own.strip().lower() != "default" else "default"):
            return _wrong_profile(memory_review.WrongProfile(f"this process serves profile {own!r} only."))
    try:
        return JSONResponse(usage.build_answer(own, days))
    except usage.StateUnavailable:
        return JSONResponse({"ok": False, "error": "state_unavailable"}, status_code=503)


# -- memory review (v0.5) ----------------------------------------------------------------------------------------------
def _off_answer() -> Optional[JSONResponse]:
    """The answer of a disabled review (kill switch, or Hermes's internals changed), or None when it may run."""
    answer = memory_review.disabled_answer()
    return None if answer is None else JSONResponse(answer)


def _wrong_profile(exc: Exception) -> JSONResponse:
    # `ok: false` and `error` follow every other refusal; `error` is the code the app reads, `detail` the sentence.
    return JSONResponse({"ok": False, "error": "wrong_profile", "detail": str(exc)}, status_code=400)


def _review_unavailable(exc: Exception) -> JSONResponse:
    message = f"Memory review is not available here: {exc}"
    return JSONResponse({"ok": False, "error": message, "detail": message}, status_code=503)


@router.post("/memory-review/sweep")
def memory_review_sweep(profile: Optional[str] = None, dry_run: Optional[str] = None) -> JSONResponse:
    off = _off_answer()
    if off is not None:
        return off
    if dry_run is not None and dry_run.strip().lower() not in ("0", "1", "true", "false", ""):
        return _meta_error("dry_run must be 0, 1, true or false.")
    try:
        result = memory_review.sweep(profile or "", dry_run=(dry_run or "").strip().lower() in ("1", "true"))
    except memory_review.WrongProfile as exc:
        return _wrong_profile(exc)
    except memory_review.BadProfile as exc:
        return _meta_error(str(exc))
    except memory_review.Busy:
        return JSONResponse({"error": "busy", "detail": "A sweep of this profile is already running."}, status_code=409)
    except memory_review.Unavailable as exc:
        return _review_unavailable(exc)
    return JSONResponse(result)


@router.get("/memory-review/log")
def memory_review_log(profile: Optional[str] = None, since: Optional[float] = None) -> JSONResponse:
    off = _off_answer()
    if off is not None:
        return off
    try:
        rows = memory_review.log(profile or "", since)
    except memory_review.WrongProfile as exc:
        return _wrong_profile(exc)
    except ValueError as exc:  # includes BadProfile
        return _meta_error(str(exc))
    except memory_review.Unavailable as exc:
        return _review_unavailable(exc)
    return JSONResponse({"rows": rows})


@router.post("/memory-review/undo/{decision_id}")
def memory_review_undo(decision_id: str) -> JSONResponse:
    off = _off_answer()
    if off is not None:
        return off
    try:
        result = memory_review.undo(decision_id)
    except ValueError as exc:
        return _meta_error(str(exc))
    except memory_review.Unavailable as exc:
        return _review_unavailable(exc)
    return JSONResponse(result)


# -- cards (v0.12) -----------------------------------------------------------------------------------------------------
# The store is shared by every bot and the caller is the signed-in person, so these routes show and answer the cards of ALL bots, whichever
# profile they run in. The requests hold the person's words and the answers card text; neither goes into a log or an error sentence. So a body is
# taken as it comes (FastAPI's own 422 for a wrong type repeats it) and a failure is logged by its kind alone, without its message or a traceback.
def _cards_answer(work: Callable[[], Dict[str, Any]]) -> JSONResponse:
    try:
        return JSONResponse({"ok": True, **work()})
    except cards.Rejected as exc:
        return JSONResponse({"ok": False, "error": exc.code, "detail": exc.detail, **exc.data}, status_code=exc.status)
    except cards.Refused as exc:
        return JSONResponse({"ok": False, "error": exc.code, "detail": exc.fix}, status_code=400)
    except Exception as exc:  # noqa: BLE001 - one that got out would be logged with its message
        if cards.is_busy(exc):
            return JSONResponse({"ok": False, "error": "store_busy", "detail": "The card store is busy. Try again in a moment."}, status_code=503)
        _log.warning("cards: the store could not be used (%s)", type(exc).__name__)
        return JSONResponse({"ok": False, "error": "store_unavailable", "detail": "The card store could not be used."}, status_code=503)


@router.get("/cards")
def cards_list(state: str = "all", bot: Optional[str] = None, since: Optional[str] = None) -> JSONResponse:
    return _cards_answer(lambda: cards.app_list(state, bot, since, cards._now_ms()))


@router.get("/cards/{bot}/{card_id}")
def cards_get(bot: str, card_id: str) -> JSONResponse:
    return _cards_answer(lambda: cards.app_card(bot, card_id, cards._now_ms()))


@router.post("/cards/{bot}/{card_id}/choice")
def cards_choice(bot: str, card_id: str, body: Any = Body(None)) -> JSONResponse:
    return _cards_answer(lambda: cards.app_choose(bot, card_id, body, cards._now_ms()))


@router.post("/cards/{bot}/{card_id}/undelivered")
def cards_undelivered(bot: str, card_id: str) -> JSONResponse:
    return _cards_answer(lambda: cards.app_undelivered(bot, card_id, cards._now_ms()))


@router.post("/cards/{bot}/{card_id}/reply")
def cards_reply(bot: str, card_id: str, body: Any = Body(None)) -> JSONResponse:
    return _cards_answer(lambda: cards.app_reply(bot, card_id, body, cards._now_ms()))


@router.post("/cards/{bot}/{card_id}/seen")
def cards_seen(bot: str, card_id: str, body: Any = Body(None)) -> JSONResponse:
    return _cards_answer(lambda: cards.app_seen(bot, card_id, body, cards._now_ms()))


@router.post("/cards/{bot}/{card_id}/read")
def cards_read(bot: str, card_id: str) -> JSONResponse:
    return _cards_answer(lambda: cards.app_read(bot, card_id, cards._now_ms()))


# -- app chats (D-C8) --------------------------------------------------------------------------------------------------
# The app writes the chat's stored session id here right after it created the chat. The mark only adds prompt text (the render hint);
# it never unlocks anything. A bad id is 400 {"error": "bad_session_id"}; a store that cannot be read or written is 503, never "not marked".
def _app_chat_error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse({"ok": False, "error": code, "detail": message}, status_code=status)


@router.put("/app-chats/{session_id}")
def app_chat_put(session_id: str, body: Optional[Dict[str, Any]] = None) -> JSONResponse:
    try:
        app_chats.validate_session_id(session_id)
    except ValueError as exc:
        return _app_chat_error("bad_session_id", str(exc), 400)
    try:
        version = app_chats.validate_version((body or {}).get("version"))
    except ValueError as exc:
        return _app_chat_error("bad_version", str(exc), 400)
    try:
        return JSONResponse(app_chats.mark(session_id, version))
    except sqlite3.Error as exc:
        return _app_chat_error("store_unavailable", f"The plugin's database could not be written: {exc}", 503)


@router.get("/app-chats/{session_id}")
def app_chat_get(session_id: str) -> JSONResponse:
    try:
        app_chats.validate_session_id(session_id)
    except ValueError as exc:
        return _app_chat_error("bad_session_id", str(exc), 400)
    try:
        return JSONResponse({"marked": app_chats.is_app_chat(session_id)})
    except sqlite3.Error as exc:
        return _app_chat_error("store_unavailable", f"The plugin's database could not be read: {exc}", 503)


# -- plan mode (D-C2) --------------------------------------------------------------------------------------------------
# The app switches plan mode for a chat's stored session id (before it sends a prompt, and off again on Approve). The flag is read by the
# plugin's pre_tool_call hook in whichever process runs the chat. A bad id is 400 {"error": "bad_session_id"}; a store (database or marker) that
# cannot be read or written is 503, never "off": the app must not show plan mode as off when the answer is unknown. ON on the Codex runtime is
# 409 {"error": "plan_mode_unsupported_runtime"}; OFF for an id that is in no plan-mode lineage is 404 {"error": "not_in_plan_mode"}.
@router.put("/plan-mode/{session_id}")
def plan_mode_put(session_id: str, body: Optional[Dict[str, Any]] = None) -> JSONResponse:
    try:
        plan_mode.validate_session_id(session_id)
    except ValueError as exc:
        return _app_chat_error("bad_session_id", str(exc), 400)
    try:
        on = plan_mode.validate_on((body or {}).get("on"))
    except ValueError as exc:
        return _app_chat_error("bad_on", str(exc), 400)
    try:
        if on:
            # Codex's own shell and apply_patch skip pre_tool_call, so plan mode cannot hold there: refuse rather than show "on". ANY Codex selector in
            # the live config counts (a provider or fallback entry, active or not: stock picks the provider per chat), AND the route stored on the chat's row (a resumed chat keeps its Codex route after /codex-runtime auto). This sees
            # only this dashboard's own config and state.db: a bot of another profile is covered by the pre_llm_call veto, not by this 409.
            reason = _codex_reason(session_id)
            if reason:
                return _app_chat_error("plan_mode_unsupported_runtime",
                                       f"{plan_mode.CODEX_REFUSAL} Found: {reason}. Remove it (or switch with /codex-runtime auto and open a new chat: "
                                       "a chat that already ran on Codex keeps its Codex route, and its turns are refused while plan mode is on).", 409)
            return JSONResponse(plan_mode.set_mode(session_id, True))
        if not plan_mode.turn_off(session_id):
            return _app_chat_error("not_in_plan_mode", "No chat of this id's lineage is in plan mode, so nothing was switched off.", 404)
        return JSONResponse(plan_mode.get_mode(session_id))
    except sqlite3.Error:
        _log.warning("plan mode PUT %r: the plugin's database could not be written", session_id, exc_info=True)
        return _app_chat_error("store_unavailable", "The plugin's database could not be written. See the dashboard log.", 503)
    except OSError:
        _log.warning("plan mode PUT %r: the marker could not be written or removed", session_id, exc_info=True)
        return _app_chat_error("store_unavailable", "The plan-mode marker could not be written or removed. See the dashboard log.", 503)


def _codex_reason(session_id: str) -> Optional[str]:
    """Why this chat runs on the Codex runtime (live config or stored route), or None. A config or route that cannot be read is not a refusal
    here: the chat's turns are vetoed in pre_llm_call (which treats unknown as Codex), so "on" never reaches a model unguarded."""
    try:
        return plan_mode.codex_reason(session_id)
    except Exception:  # noqa: BLE001
        return None


@router.get("/plan-mode/{session_id}")
def plan_mode_get(session_id: str) -> JSONResponse:
    try:
        plan_mode.validate_session_id(session_id)
    except ValueError as exc:
        return _app_chat_error("bad_session_id", str(exc), 400)
    try:
        return JSONResponse(plan_mode.get_mode(session_id))
    except sqlite3.Error:
        _log.warning("plan mode GET %r: the plugin's database could not be read", session_id, exc_info=True)
        return _app_chat_error("store_unavailable", "The plugin's database could not be read. See the dashboard log.", 503)
