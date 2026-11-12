"""Positronick plugin API, mounted by Hermes at /api/plugins/positronick/ (behind the dashboard's normal auth).

Routes (v0.1, all GET):
  /health                 -> {plugin, version, api, hermes}   (the app's feature test: 404 means "not installed")
  /catalog/listings       -> positronick.com /api/listings, cached
  /catalog/skill-index    -> positronick.com /.well-known/skills/index.json, cached

The proxy is incapable of anything else: GET only, https, one pinned host, two fixed upstream paths chosen by us (the caller
supplies no URL, path or query), no cookies or credentials, no redirects, an 8 s timeout, a size cap, and a cache (5 minutes
fresh; the last good copy up to a day old is served, marked stale, when positronick.com is unreachable).

Documented surfaces only: FastAPI + httpx (both ship with Hermes). Handlers are plain `def`, which Hermes runs in a worker
thread, so a slow fetch never blocks its event loop. Imports no Hermes internals at module level.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse

PLUGIN_NAME = "positronick"
PLUGIN_VERSION = "0.1.0"
API_VERSION = 1

PRODUCTION_ORIGIN = "https://positronick.com"
STAGING_ORIGIN = "https://positronick.ns.midika.it"
ORIGIN_ENV = "POSITRONICK_CATALOG_ORIGIN"

CACHE_TTL_SECONDS = 300
MAX_STALE_SECONDS = 24 * 60 * 60
TIMEOUT_SECONDS = 8.0
MAX_BYTES: Dict[str, int] = {"listings": 4 * 1024 * 1024, "skill-index": 1024 * 1024}

# The only two things this plugin can fetch, by our own name for them. The caller never supplies a path.
UPSTREAM_PATHS: Dict[str, str] = {"listings": "/api/listings", "skill-index": "/.well-known/skills/index.json"}

router = APIRouter()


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
    """Hermes's version from its public package metadata. A source checkout reports 0.0.0 there: that reads as "unknown".

    No Hermes internals are imported (catalog rule 9); the app already learns the real version from Hermes's own status route.
    """
    try:
        from importlib.metadata import version

        found = version("hermes-agent")
    except Exception:  # noqa: BLE001 - any failure reads as "unknown", never an error
        return "unknown"
    return "unknown" if found in ("", "0.0.0") else found


@router.get("/health")
def health() -> Dict[str, Any]:
    return {"plugin": PLUGIN_NAME, "version": PLUGIN_VERSION, "api": API_VERSION, "hermes": _hermes_version()}


class _Refused(Exception):
    """A fetch we will not use. `status` is what the caller is told (502 unless the origin itself answered 4xx)."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


def _fetch(origin: str, name: str) -> Any:
    url = origin + UPSTREAM_PATHS[name]
    try:
        with _client_factory() as client:
            with client.stream("GET", url) as response:
                if 300 <= response.status_code < 400:
                    raise _Refused("The catalog redirected, which is not followed.")
                if response.status_code != 200:
                    raise _Refused(f"The catalog answered {response.status_code}.", 404 if response.status_code == 404 else 502)
                if "application/json" not in response.headers.get("content-type", "").lower():
                    raise _Refused("The catalog answered an unexpected content type.")
                declared = response.headers.get("content-length")
                cap = MAX_BYTES[name]
                if declared and declared.isdigit() and int(declared) > cap:
                    raise _Refused("The catalog answer is too large.")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > cap:
                        raise _Refused("The catalog answer is too large.")
    except _Refused:
        raise
    except httpx.TimeoutException:
        raise _Refused("The catalog timed out.") from None
    except httpx.HTTPError:
        raise _Refused("Could not reach the catalog.") from None
    try:
        return json.loads(bytes(body))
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
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:  # concurrent misses wait here and then find the cache filled: one upstream request
        entry = _cache.get(key)
        now = time.time()
        if entry and now - entry["at"] < CACHE_TTL_SECONDS:
            return JSONResponse(_answer(origin, entry, cached=True, stale=False))
        try:
            data = _fetch(origin, name)
        except _Refused as refused:
            if entry and now - entry["at"] < MAX_STALE_SECONDS and refused.status != 404:
                return JSONResponse(_answer(origin, entry, cached=True, stale=True))
            return JSONResponse({"ok": False, "status": refused.status, "error": refused.message, "origin": origin}, status_code=refused.status)
        entry = {"json": data, "at": time.time()}
        with _guard:
            _cache[key] = entry
        return JSONResponse(_answer(origin, entry, cached=False, stale=False))


@router.get("/catalog/listings")
def catalog_listings() -> JSONResponse:
    return _read("listings")


@router.get("/catalog/skill-index")
def catalog_skill_index() -> JSONResponse:
    return _read("skill-index")
