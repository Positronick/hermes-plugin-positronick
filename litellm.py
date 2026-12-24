"""LiteLLM keys in ``GET /quota`` (0.9.0, A5 of the accounts spec, decisions D1, D3, D9 and D13): what each LiteLLM key a route uses has spent, and its budget.

Pure stdlib plus the sibling ``quota.py`` (loaded by path, like ``usage.py`` does); no FastAPI and no Hermes import at module level.

Candidates: every distinct ``(base URL origin, key)`` among ``model``, ``providers.*`` and ``custom_providers`` of this process's config (``quota._read_config``), http(s)
only (the URL of a ``providers.*`` / ``custom_providers`` entry is its ``api``, else ``url``, else ``base_url``, as stock's route resolver reads it; the ``model`` section's ``base_url`` only: its ``api`` is a key), with an ``api_key`` (a literal or ``${VAR}``) or a ``key_env`` / ``api_key_env`` that resolves in this profile (``quota._env_value``: the process environment,
then the profile's ``.env``). The key is resolved IN-PROCESS and lives in a local for the one request: never ``/api/env/reveal`` or any dashboard route. A native Claude
route on the literal loopback (TeamClaude) is not a candidate: its proxy key goes only to the TeamClaude readers of ``quota.py``. At most 8 candidates.

Detection (D9): ``GET <origin>/key/info`` with the route's OWN key answers 200 and JSON ``{"key": <string>, "info": {"spend": <number>, "status": <string>}}``
(LiteLLM ``key_management_endpoints.py:6190-6214``). The ``x-litellm-version`` header (Alpha shows none behind Cloudflare), ``/health/readiness`` and the URL never
count; the header is shown as ``version`` when it comes. A 404 or 401 means "not LiteLLM, or a key LiteLLM does not know": no row, no retry for 6 hours. Anything
else that is not an answer of that shape is no row either, and the next read comes after the floor.

How it calls: GET only, no body, no query, 5 s in TOTAL per request (a wall clock: an upstream that drips a byte every few seconds is cut at 5 s, and its worker thread
stops at its next chunk), 64 KB cap, no redirect, JSON only (NaN and Infinity refused), at most once per 300 s per candidate
(``refresh=1`` or not, failure included). A good read is shown for as long as reads fail, marked ``stale`` with fixed text, up to 6 hours.

Never called: a master key, an admin route, ``/global/*``, ``/spend/logs``, ``/user/info``, ``/health/*``, a POST. Never written: nothing. Never in an answer, an error
text or a log: the key (the account ``id`` holds only ``sha256(origin + "\\n" + sha256(key))``) and anything an upstream said (every failure is the HTTP status with its
standard reason phrase, or our own fixed text, or the exception's class name). This module logs nothing and keeps no raw key in any cache.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = Path(__file__).stem
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + Path(filename).stem


def _load_quota():
    """quota.py by path, reusing sys.modules under this module's prefix (plugin_api loads it first; this is for a caller that did not)."""
    name = _sibling_module_name("quota.py")
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / "quota.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


quota = _load_quota()

MAX_CANDIDATES = 8
TIMEOUT_SECONDS = 5.0
MAX_BYTES = 64 * 1024
MIN_INTERVAL_SECONDS = 300.0           # the shortest time between two requests for one candidate, refresh or not, failure included
STALE_KEEP_SECONDS = 6 * 3600.0        # the last good numbers survive failed reads this long
NOT_LITELLM_SECONDS = 6 * 3600.0       # a 404 or a 401: no retry for this long
MAX_ROUTES = 16
LABEL = "LiteLLM key"
WHY_PREFIX = "LiteLLM key usage not readable: "
TOO_SLOW = "LiteLLM did not answer in time"

_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,99})\}")
_KEY_RE = re.compile(r"[\x21-\x7e]{1,512}")  # printable ASCII, no space, no control character: what may sit in an Authorization header
_ROUTE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}")
_DURATION_RE = re.compile(r"(\d{1,6})(mo|s|m|h|d|w)")
_DURATION_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "mo": 30 * 86400}  # LiteLLM's ``budget_duration`` units; a month is 30 days


def normalise_base_url(base_url: Any) -> str:
    """D13: scheme + host + port + path of an http(s) URL, scheme and host lower-case, trailing ``/`` removed, no userinfo, query or fragment; '' for anything else."""
    if not isinstance(base_url, str) or not base_url.strip() or len(base_url) > 512 or any(ch.isspace() for ch in base_url):
        return ""
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return ""
    if port is not None and not 1 <= port <= 65535:
        return ""
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme.lower()}://{shown}{f':{port}' if port is not None else ''}{parts.path.rstrip('/')}"


def _origin(normalised: str) -> str:
    parts = urlsplit(normalised)
    return f"{parts.scheme}://{parts.netloc}"


def _resolve_key(entry: Dict[str, Any]) -> str:
    """The key of one route entry, or '' (none, not resolvable, or not fit for a header). Literal ``api_key``, ``${VAR}``, or ``key_env`` / ``api_key_env``."""
    raw = entry.get("api_key")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        found = _PLACEHOLDER_RE.fullmatch(text)
        value = quota._env_value(found.group(1)) if found else "" if "${" in text else text
    else:
        value = ""
        for name in ("key_env", "api_key_env"):
            env = entry.get(name)
            if isinstance(env, str) and _ENV_NAME_RE.fullmatch(env.strip()):
                value = quota._env_value(env.strip())
                if value:
                    break
    value = value.strip() if isinstance(value, str) else ""
    return value if _KEY_RE.fullmatch(value) else ""


def _route_entries(cfg: Any) -> List[Tuple[str, Dict[str, Any], bool]]:
    """``(route name, entry, is the model section)`` in the order Hermes reads them: ``model``, ``providers.*``, ``custom_providers``."""
    out: List[Tuple[str, Dict[str, Any], bool]] = []
    if not isinstance(cfg, dict):
        return out
    model = cfg.get("model")
    if isinstance(model, dict):
        out.append((str(model.get("provider") or "model").strip(), model, True))
    named = cfg.get("providers")
    if isinstance(named, dict):
        out.extend((str(name).strip(), entry, False) for name, entry in named.items() if isinstance(entry, dict))
    listed = cfg.get("custom_providers")
    if isinstance(listed, list):
        out.extend((str(entry.get("name") or "").strip(), entry, False) for entry in listed if isinstance(entry, dict))
    return out


def _holds_key(text: str, key: str) -> bool:
    """True when ``text`` holds the key or any 8-character window of it (the whole key when it is shorter than 8). One rule for every name that may reach an answer:
    an alias or a route name with a piece of the key in it is the key's own leak. A 7-character coincidence is only a word."""
    size = min(8, len(key))
    return size > 0 and any(key[i:i + size] in text for i in range(len(key) - size + 1))


def _entry_url(entry: Dict[str, Any], is_model: bool) -> Any:
    """The URL of one route entry, read the way stock's route resolver reads it, so the plugin asks the host the bot really sends to. A ``providers.*`` or
    ``custom_providers`` entry: ``api``, else ``url``, else ``base_url`` (the first one that is set, as stock's ``api or url or base_url``:
    hermes_cli/runtime_provider_custom.py:188, agent/agent_init.py:1437); a refused first value is not replaced by the next.
    The ``model`` section: ``base_url`` ONLY, because stock reads ``model.api`` there as an API KEY (runtime_provider_backends.py:240), never as a URL."""
    if is_model:
        return entry.get("base_url")
    return entry.get("api") or entry.get("url") or entry.get("base_url")


def _is_teamclaude_route(entry: Dict[str, Any], base_url: str, is_model: bool) -> bool:
    return is_model and str(entry.get("provider") or "").strip().lower() == "anthropic" and quota._loopback_origin(base_url) is not None


def _candidates(cfg: Any) -> List[Dict[str, Any]]:
    """Distinct ``(origin, key)`` candidates, at most ``MAX_CANDIDATES``. Each holds the raw key in a LOCAL list that this call's caller drops after the requests."""
    found: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for name, entry, is_model in _route_entries(cfg):
        base_url = normalise_base_url(_entry_url(entry, is_model))
        if not base_url or _is_teamclaude_route(entry, base_url, is_model):
            continue
        key = _resolve_key(entry)
        if not key:
            continue
        slot = found.get((_origin(base_url), key))
        if slot is None:
            if len(found) >= MAX_CANDIDATES:
                continue
            slot = found[(_origin(base_url), key)] = {"origin": _origin(base_url), "key": key, "routes": [], "base_urls": []}
        routes: List[str] = slot["routes"]
        urls: List[str] = slot["base_urls"]
        if name and _ROUTE_RE.fullmatch(name) and not _holds_key(name, key) and name not in routes and len(routes) < MAX_ROUTES:
            routes.append(name)
        if base_url not in urls:
            urls.append(base_url)
    return list(found.values())


def _account_id(origin: str, key: str) -> str:
    return "llm:" + hashlib.sha256((origin + "\n" + hashlib.sha256(key.encode("utf-8")).hexdigest()).encode("utf-8")).hexdigest()[:16]


# -- the one request ------------------------------------------------------------------------------------------------------------
def _fetch(origin: str, key: str, deadline: float) -> Tuple[bytearray, Optional[str]]:
    """The body (at most 64 KB) and ``x-litellm-version`` of one ``GET <origin>/key/info``. Raises ``quota._Unreadable`` with fixed text (a non-200 carries its status)."""
    body = bytearray()
    version: Optional[str] = None
    with quota._client_factory() as client:
        with client.stream("GET", origin + "/key/info", headers={"Accept": "application/json", "Authorization": "Bearer " + key}, timeout=TIMEOUT_SECONDS) as response:
            code = response.status_code
            if code != 200:  # includes every 3xx: a redirect is never followed
                raise quota._Unreadable(f"HTTP {code} {httpx.codes.get_reason_phrase(code)}".rstrip(), code)
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_BYTES:
                raise quota._Unreadable("answer too large")
            seen = response.headers.get("x-litellm-version")
            if isinstance(seen, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,39}", seen.strip()):
                version = seen.strip()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise quota._Unreadable("answer too large")
                if time.monotonic() > deadline:
                    raise quota._Unreadable(TOO_SLOW)
    return body, version


def _get_key_info(origin: str, key: str, deadline: Optional[float] = None) -> Tuple[Dict[str, Any], Optional[str]]:
    """``(info payload, x-litellm-version or None)`` of one ``GET <origin>/key/info`` with ``key``, in ``TIMEOUT_SECONDS`` in TOTAL. httpx's timeout is per phase and a
    server that sends a byte every few seconds never trips it, so the request runs in a worker thread that the caller waits for, at most the 5 s. A thread that is
    left behind stops at its next chunk (the same deadline) or at httpx's own per-phase timeout, and holds nothing but its own local key. Raises ``quota._Unreadable``."""
    own = time.monotonic() + TIMEOUT_SECONDS
    deadline = own if deadline is None else min(own, deadline)  # the whole /quota answer's deadline (quota.build_answer), when there is one
    left = deadline - time.monotonic()
    if left <= 0:
        raise quota._Unreadable(TOO_SLOW)  # its turn came after the deadline: no request
    done = threading.Event()
    box: Dict[str, Any] = {}

    def work() -> None:
        try:
            box["result"] = _fetch(origin, key, deadline)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller, which turns it into fixed text
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=work, name="positronick-litellm-get", daemon=True).start()
    if not done.wait(left):
        raise quota._Unreadable(TOO_SLOW)
    if "error" in box:
        raise box["error"]
    body, version = box["result"]

    def refuse(_name: str) -> Any:
        raise ValueError("non-finite number")

    try:
        payload = json.loads(bytes(body).decode("utf-8"), parse_constant=refuse)
    except (ValueError, UnicodeDecodeError):
        raise quota._Unreadable("answer is not JSON") from None
    info = payload.get("info") if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or not isinstance(payload.get("key"), str) or not isinstance(info, dict) \
            or quota._number(info.get("spend")) is None or not isinstance(info.get("status"), str):
        raise quota._Unreadable("answer is not a LiteLLM key")
    return info, version


def _duration_seconds(value: Any) -> Optional[int]:
    found = _DURATION_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    seconds = int(found.group(1)) * _DURATION_SECONDS[found.group(2)] if found else 0
    return seconds if seconds > 0 else None


def _label(alias: Any, key: str) -> str:
    """``key_alias`` (D3), cut at 60 characters; the fixed label when it is missing, blank, not text, or holds the key."""
    text = alias.strip() if isinstance(alias, str) else ""
    if text and not _holds_key(text, key):  # an alias that holds the key, or any 8 characters of it, is the key's own leak
        return text[:60]
    return LABEL


def _account(origin: str, key: str, info: Dict[str, Any], version: Optional[str], now: float, cand: Dict[str, Any]) -> Dict[str, Any]:
    """The D9 account. ``key`` is used for the id and to keep the alias honest only; it is not stored."""
    spend = float(quota._number(info.get("spend")) or 0.0)
    limit = quota._number(info.get("max_budget"))
    budget = float(limit) if limit is not None and limit > 0 else None
    resets_at = quota._parse_time(info.get("budget_reset_at"))
    windows: List[Dict[str, Any]] = []
    if budget is not None:
        window: Dict[str, Any] = {"id": "budget", "label": "Budget", "used_percent": quota._percent(spend / budget * 100.0), "resets_at": resets_at, "scope": "account"}
        length = _duration_seconds(info.get("budget_duration"))
        if length is not None:
            window["length_seconds"] = length
        windows.append(window)
    return {"id": _account_id(origin, key), "email": None, "label": _label(info.get("key_alias"), key), "active": False, "inherited": False, "plan": None, "state": "ok",
            "windows": windows, "as_of": quota._iso(now), "reason": None, "login": dict(quota.LOGIN_UNKNOWN), "spend_usd": round(spend, 6),
            "budget_usd": budget, "resets_at": resets_at, "version": version, "routes": list(cand["routes"]), "base_url": cand["base_urls"][0]}


# -- the cache: per profile and account id --------------------------------------------------------------------------------------
class _Entry:
    __slots__ = ("last_attempt", "good", "good_at", "failure", "not_until", "base_urls", "routes")

    def __init__(self) -> None:
        self.last_attempt = 0.0
        self.good: Optional[Dict[str, Any]] = None
        self.good_at = 0.0
        self.failure: Optional[str] = None
        self.not_until = 0.0
        self.base_urls: List[str] = []
        self.routes: List[str] = []


_entries: Dict[Tuple[str, str], _Entry] = {}
_guard = threading.Lock()
_read_lock = threading.Lock()  # one read at a time: a second caller waits and finds the answers cached


def reset() -> None:
    """Forget everything (tests)."""
    with _guard:
        _entries.clear()


def _due(entry: _Entry, now: float) -> bool:
    if entry.last_attempt == 0.0:
        return True
    age = now - entry.last_attempt
    if age < 0:  # a clock that moved back: read again
        return True
    return age >= MIN_INTERVAL_SECONDS and now >= entry.not_until


def _probe(cand: Dict[str, Any], now: float, deadline: Optional[float] = None) -> Tuple[Optional[Dict[str, Any]], Optional[BaseException]]:
    try:
        info, version = _get_key_info(cand["origin"], cand["key"], deadline=deadline)
        return _account(cand["origin"], cand["key"], info, version, now, cand), None
    except Exception as exc:  # noqa: BLE001 - every failure becomes fixed text; the exception itself is dropped
        return None, exc


def _settle(entry: _Entry, account: Optional[Dict[str, Any]], failure: Optional[BaseException], now: float, cand: Dict[str, Any]) -> None:
    entry.last_attempt = now
    entry.base_urls, entry.routes = list(cand["base_urls"]), list(cand["routes"])
    if account is not None:
        entry.good, entry.good_at, entry.failure, entry.not_until = account, now, None, 0.0
        return
    status, detail = quota.describe(failure) if failure is not None else (None, "LiteLLM did not answer")
    if status in (401, 404):  # not LiteLLM, or a key it does not know: no row, no retry for six hours
        entry.good, entry.failure, entry.not_until = None, None, now + NOT_LITELLM_SECONDS
    else:
        entry.failure = quota._sentence(WHY_PREFIX + detail)


def read(profile: str, refresh: bool = False, deadline: Optional[float] = None) -> List[Dict[str, Any]]:
    """The detected keys of ``profile`` as D9 accounts (a good read; ``stale`` with fixed text while reads fail, up to 6 h), in the order the config lists them.
    ``refresh`` changes nothing: the 300 s floor stands. Never raises: a config that cannot be read, or a request that fails, is no account."""
    try:
        cfg = quota._read_config()
    except Exception:  # noqa: BLE001
        return []
    candidates = _candidates(cfg)
    if not candidates:
        with _guard:
            for stale in [k for k in _entries if k[0] == profile]:
                del _entries[stale]
        return []
    with _read_lock:
        now = quota._clock()
        wanted = [(cand, _account_id(cand["origin"], cand["key"])) for cand in candidates]
        with _guard:
            for old in [k for k in _entries if k[0] == profile and k[1] not in {aid for _c, aid in wanted}]:
                del _entries[old]
            entries = {aid: _entries.setdefault((profile, aid), _Entry()) for _c, aid in wanted}
            due = [(cand, aid) for cand, aid in wanted if _due(entries[aid], now)]
        if len(due) > 1:
            with ThreadPoolExecutor(max_workers=len(due), thread_name_prefix="positronick-litellm") as pool:
                results = list(pool.map(lambda item: _probe(item[0], now, deadline=deadline), due))
        else:
            results = [_probe(cand, now, deadline=deadline) for cand, _aid in due]
        with _guard:
            for (cand, aid), (account, failure) in zip(due, results):
                _settle(entries[aid], account, failure, quota._clock(), cand)
            # a candidate that is not due keeps its routes up to date with the config (the same key can gain a route without a new request)
            for cand, aid in wanted:
                if all(aid != d[1] for d in due):
                    entries[aid].base_urls, entries[aid].routes = list(cand["base_urls"]), list(cand["routes"])
            out: List[Dict[str, Any]] = []
            for cand, aid in wanted:
                entry = entries[aid]
                if entry.good is None:
                    continue
                if entry.failure is not None:  # the newest read failed: the last good numbers, marked stale, for 6 hours
                    if now - entry.good_at >= STALE_KEEP_SECONDS:
                        entry.good = None
                        continue
                    shown = dict(entry.good, state="stale", reason=entry.failure)
                else:
                    shown = dict(entry.good)
                shown["routes"], shown["base_url"] = list(entry.routes), entry.base_urls[0] if entry.base_urls else shown["base_url"]
                shown["windows"] = [dict(w) for w in shown["windows"]]
                shown["login"] = dict(shown["login"])
                out.append(shown)
    return out


def build_row(profile: str, refresh: bool = False, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The ``litellm`` provider row, or None when no key was detected (then the answer has no such row)."""
    accounts = read(profile, refresh, deadline=deadline)
    if not accounts:
        return None
    ok = [a for a in accounts if a["state"] == "ok"]
    as_of = max(a["as_of"] for a in accounts if a.get("as_of"))
    return {"id": "litellm", "label": "LiteLLM", "connected": True, "source": "litellm", "route": None, "account_key": None, "plan": None, "windows": [],
            "as_of": as_of, "state": "ok" if ok else "stale", "reason": None if ok else accounts[0]["reason"], "login": dict(quota.LOGIN_UNKNOWN),
            "warn_used_percent": None, "accounts": accounts[:quota.MAX_ACCOUNTS]}


def keys_by_base_url(profile: str) -> Dict[str, str]:
    """D13, for ``usage.py``: ``{normalised base URL: account id}`` of the keys a ``/quota`` read detected and that are under 6 h old. A read of the cache ONLY: no
    request, no config read, no key. ``/usage`` never fetches (a slow LiteLLM must not slow it); the age check matters because nothing else prunes the cache for it."""
    now = quota._clock()
    found: Dict[str, str] = {}
    with _guard:
        for (owner, aid), entry in _entries.items():
            if owner != profile or entry.good is None or now - entry.good_at >= STALE_KEEP_SECONDS:  # a clock moved back is a negative age: kept
                continue
            for url in entry.base_urls:
                found.setdefault(url, aid)
    return found


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
