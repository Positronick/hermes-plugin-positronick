"""Quota (v0.7, spec t_8e347a6f section 7 Q1): the subscription numbers of Claude, SuperGrok and ChatGPT / Codex for ``GET /quota``.

Pure functions plus one cache, no FastAPI and no Hermes import at module level (Hermes loads ``dashboard/plugin_api.py`` outside a package,
and this file is loaded by path the same way ``ticket_meta.py`` is). Three readers, one per provider:

* ``read_anthropic`` (Q1b): the route decides the source. A TeamClaude loopback route (``model.provider: anthropic`` on the literal ``127.0.0.1``):
  TeamClaude's ``GET <origin>/teamclaude/quota`` (2 s, no key, no cookie, no redirect) ONLY; Hermes's fetcher is never called there (stock would
  send the proxy's ``cc-`` key to Anthropic, or read Claude Code's own login). Any other route: Hermes's own
  ``agent.account_usage.fetch_account_usage("anthropic")`` only. A failed read, or a config that cannot be read, is a failed read (``stale`` after a good one).
* ``read_codex``: ``fetch_account_usage("openai-codex")``.
* ``read_supergrok``: our own GET of ``https://cli-chat-proxy.grok.com/v1/billing?format=credits`` (fixed URL, 8 s, 64 KB cap, no redirect)
  with the bearer of ``hermes_cli.auth_xai.resolve_xai_http_credentials()``, only when that is an ``xai-oauth`` login.

Cache (per profile and provider): a good read is fresh for 5 minutes; anything else is read again after 5 minutes; no call reaches an upstream
less than 300 s after the last one, ``refresh=1`` or not; the last good numbers survive a failed read for 6 hours and are served as ``stale``.
Every failure becomes fixed text (the HTTP status and its standard reason phrase, or the exception's class name): an upstream body, header,
URL or exception message never reaches the answer. The status of the last failed read is kept per provider for Q2 (``last_failure``).

Every provider row also carries ``warn_used_percent`` (Q1b): the warn threshold of that provider's ``account_usage_policy()`` when its
``display_mode`` is ``persistent``, else ``null`` (also on a Hermes without ``normalize_account_usage_policy``, v0.23.6). It is read when the
answer is built and is not part of the cache.

Never raises into the route: a reader that blows up is one row of ``unknown``.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

PROVIDERS: Tuple[Tuple[str, str], ...] = (("anthropic", "Claude"), ("xai-oauth", "SuperGrok"), ("openai-codex", "ChatGPT / Codex"))
_LABELS = dict(PROVIDERS)

FRESH_SECONDS = 300.0        # a good read is served as it is for this long
MIN_INTERVAL_SECONDS = 300.0  # the shortest time between two upstream reads of one provider, refresh or not; also how long a non-good read stands (Nick, 14 Dec: at most every 5 minutes)
STALE_KEEP_SECONDS = 6 * 3600.0

GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
GROK_PROXY_BASE = "https://cli-chat-proxy.grok.com/v1"
GROK_TIMEOUT = 8.0
GROK_MAX_BYTES = 64 * 1024
# What pi-supergrok-usage sends; used only when this Hermes has no xai_grok_proxy_headers_for (before 1.0.3). Spec D2.
GROK_FALLBACK_HEADERS = {"x-grok-client-mode": "cli", "x-grok-client-version": "1.0.4"}
TEAMCLAUDE_TIMEOUT = 2.0
TEAMCLAUDE_MAX_BYTES = 256 * 1024

LOGIN_UNKNOWN = {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None}  # Q2 fills it

# Hermes labels (agent/account_usage.py v0.23.6 :693-694 for Anthropic, :415 for Codex) -> our wire ids.
_HERMES_IDS = {
    "anthropic": {"Current session": "five_hour", "Current week": "week", "Opus week": "opus_week", "Sonnet week": "sonnet_week"},
    "openai-codex": {"Session": "session", "Weekly": "week"},
}
_WINDOW_LABELS = {"five_hour": "5 hours", "session": "Session", "week": "Week", "opus_week": "Opus week", "sonnet_week": "Sonnet week",
                  "fable_week": "Fable week"}
# TeamClaude aggregate keys, in the order the answer lists them (spec D2).
_TEAMCLAUDE_BUCKETS: Tuple[Tuple[str, str, str], ...] = (
    ("fiveHour", "five_hour", "account"), ("weeklyShared", "week", "account"),
    ("weeklySonnet", "sonnet_week", "model"), ("weeklyFable", "fable_week", "model"),
)


# -- test seams (module level, replaced by tests; the defaults are the only code that touches Hermes or the network) ------------------
def _default_clock() -> float:
    return time.time()


def _default_client_factory() -> httpx.Client:
    # trust_env=False: no proxy variable and no netrc; follow_redirects=False: a redirect could lead off the pinned host.
    return httpx.Client(follow_redirects=False, trust_env=False)


def _default_usage_fetcher(provider: str, on_error: Callable[[BaseException], None]) -> Any:
    """Stock ``agent.account_usage.fetch_account_usage`` (v0.23.6 :686-730): a snapshot, or None (no login, or it failed: ``on_error`` got it)."""
    import inspect

    from agent.account_usage import fetch_account_usage

    try:  # ``on_error`` arrived after v0.23.0 (the dev fork has none): without it a failed fetch cannot be told from "no login"
        takes_on_error = "on_error" in inspect.signature(fetch_account_usage).parameters
    except (TypeError, ValueError):
        takes_on_error = False
    return fetch_account_usage(provider, on_error=on_error) if takes_on_error else fetch_account_usage(provider)


def _default_xai_credentials() -> Any:
    """Stock ``hermes_cli.auth_xai.resolve_xai_http_credentials`` (v0.23.6 :683): ``{provider, api_key, base_url}``."""
    from hermes_cli.auth_xai import resolve_xai_http_credentials

    return resolve_xai_http_credentials()


def _default_xai_headers() -> Dict[str, str]:
    """Hermes's own Grok Build headers for the proxy host when this Hermes has them (>= 1.0.3), else the pi pair (spec D2)."""
    try:
        from hermes_cli.auth_xai import xai_grok_proxy_headers_for

        found = xai_grok_proxy_headers_for(GROK_PROXY_BASE)
        if isinstance(found, dict) and found and all(isinstance(k, str) and isinstance(v, str) for k, v in found.items()):
            return dict(found)
    except Exception:  # noqa: BLE001 - an older Hermes has no such function: the fixed pair
        pass
    return dict(GROK_FALLBACK_HEADERS)


def _default_read_config() -> Any:
    """This process's Hermes config, read without side effects (stock ``load_config_readonly``, else ``load_config``)."""
    import hermes_cli.config as config_module

    read = getattr(config_module, "load_config_readonly", None) or config_module.load_config
    cfg = read()
    if getattr(cfg, "read_error", None) is not None:
        raise RuntimeError("config unreadable")
    return cfg


# Our row id -> stock's provider-profile name where they differ. Stock 1.0.3 has no profile ``xai-oauth`` (providers/__init__.py:292 lists it among the ids
# without one); SuperGrok's profile is named ``xai`` (plugins/model-providers/xai/__init__.py:8).
_PROFILE_NAMES = {"xai-oauth": "xai"}


def _default_warn_percent(pid: str) -> Optional[float]:
    """The warn threshold of ``pid``'s provider profile when its ``account_usage_policy()`` says ``display_mode: persistent``, else None.
    Stock ``agent.account_usage.normalize_account_usage_policy`` (v1.0.3 :132; absent in v0.23.6, then None) over ``providers.get_provider_profile``."""
    try:
        from agent.account_usage import normalize_account_usage_policy
    except ImportError:  # 0.23.6 has no policy at all
        return None
    from providers import get_provider_profile

    profile = get_provider_profile(_PROFILE_NAMES.get(pid, pid))
    hook = getattr(profile, "account_usage_policy", None) if profile is not None else None
    policy = normalize_account_usage_policy(hook() if callable(hook) else None)
    if not isinstance(policy, dict) or policy.get("display_mode") != "persistent":
        return None
    return _number(policy.get("warn_used_percent"))


_clock: Callable[[], float] = _default_clock
_client_factory: Callable[[], httpx.Client] = _default_client_factory
_usage_fetcher: Callable[[str, Callable[[BaseException], None]], Any] = _default_usage_fetcher
_xai_credentials: Callable[[], Any] = _default_xai_credentials
_xai_headers: Callable[[], Dict[str, str]] = _default_xai_headers
_read_config: Callable[[], Any] = _default_read_config
_warn_percent: Callable[[str], Optional[float]] = _default_warn_percent


# -- small helpers -----------------------------------------------------------------------------------------------------------------
class _Unreadable(Exception):
    """An answer we will not use. ``detail`` is OUR fixed text; ``status`` the upstream HTTP status when there was one."""

    def __init__(self, detail: str, status: Optional[int] = None):
        super().__init__(detail)
        self.detail = detail
        self.status = status


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_dt(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _number(value: Any) -> Optional[float]:
    """A finite real number (never a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _percent(value: float) -> float:
    return round(max(0.0, min(100.0, value)), 2)


def _parse_time(value: Any) -> Optional[str]:
    """An ISO-8601 string (``Z`` or an offset, fractional seconds allowed) as ``YYYY-MM-DDTHH:MM:SSZ``, else None."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return _iso_dt(datetime.fromisoformat(text))
    except ValueError:
        return None


def _ms_to_iso(value: Any) -> Optional[str]:
    number = _number(value)
    if number is None or number <= 0:
        return None
    try:
        return _iso(number / 1000.0)
    except (OverflowError, OSError, ValueError):
        return None


def _window(wid: str, used: float, resets_at: Optional[str], scope: str) -> Dict[str, Any]:
    return {"id": wid, "label": _WINDOW_LABELS[wid], "used_percent": _percent(used), "resets_at": resets_at, "scope": scope}


def describe(exc: BaseException) -> Tuple[Optional[int], str]:
    """(HTTP status or None, fixed text): the status with its STANDARD reason phrase, our own fixed text, or the class name.
    The exception's message is free text a transport or a server chose and can hold a credential: it is never used."""
    if isinstance(exc, _Unreadable):
        return exc.status, exc.detail
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code, f"HTTP {code} {httpx.codes.get_reason_phrase(code)}".rstrip()
    return None, type(exc).__name__


def _result(pid: str, state: str, *, connected: bool, source: Optional[str] = None, account_key: Optional[str] = None, plan: Optional[str] = None,
            windows: Optional[List[Dict[str, Any]]] = None, reason: Optional[str] = None, failed: bool = False, status: Optional[int] = None,
            detail: Optional[str] = None) -> Dict[str, Any]:
    return {"id": pid, "state": state, "connected": connected, "source": source, "account_key": account_key, "plan": plan,
            "windows": windows or [], "reason": reason, "failed": failed, "status": status, "detail": detail, "as_of": None}


def _not_connected(pid: str) -> Dict[str, Any]:
    return _result(pid, "not_connected", connected=False)


def _failed(pid: str, exc: BaseException, *, connected: bool = True) -> Dict[str, Any]:
    status, detail = describe(exc)
    return _result(pid, "unknown", connected=connected, failed=True, status=status, detail=detail,
                   reason=f"{_LABELS[pid]} usage not readable: {detail}")


def _get_json(url: str, headers: Dict[str, str], timeout: float, cap: int) -> Any:
    """One GET, no redirects, a size cap, JSON only (NaN and Infinity refused). Raises _Unreadable with fixed text."""
    body = bytearray()
    with _client_factory() as client:
        with client.stream("GET", url, headers=headers, timeout=timeout) as response:
            code = response.status_code
            if code != 200:  # includes every 3xx: a redirect is never followed
                raise _Unreadable(f"HTTP {code} {httpx.codes.get_reason_phrase(code)}".rstrip(), code)
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise _Unreadable("answer too large")
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > cap:
                    raise _Unreadable("answer too large")

    def refuse(_name: str) -> Any:
        raise ValueError("non-finite number")

    try:
        return json.loads(bytes(body).decode("utf-8"), parse_constant=refuse)
    except (ValueError, UnicodeDecodeError):
        raise _Unreadable("answer is not JSON") from None


# -- Claude ------------------------------------------------------------------------------------------------------------------------
def _loopback_origin(base_url: Any) -> Optional[Tuple[str, str]]:
    """``(origin, "127.0.0.1[:port]")`` when ``base_url`` is an http(s) URL on the literal IPv4 loopback, else None. Same rule as the proxy
    setting (``proxy_settings.validate_base_url``): ``localhost``, ``::1``, any other host, userinfo and a bad port are refused."""
    if not isinstance(base_url, str) or not base_url.strip() or len(base_url) > 512 or any(ch.isspace() for ch in base_url):
        return None
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if (parts.hostname or "").lower() != "127.0.0.1" or (port is not None and not 1 <= port <= 65535):
        return None
    hostport = "127.0.0.1" + (f":{port}" if port is not None else "")
    return f"{parts.scheme}://{hostport}", hostport


def _teamclaude_windows(aggregate: Dict[str, Any]) -> List[Dict[str, Any]]:
    windows = []
    for key, wid, scope in _TEAMCLAUDE_BUCKETS:
        bucket = aggregate.get(key)
        used = _number(bucket.get("utilization")) if isinstance(bucket, dict) else None
        if used is not None:  # a null bucket (fiveHour: null) is skipped
            windows.append(_window(wid, used * 100.0, _ms_to_iso(bucket.get("nextResetAt")), scope))
    return windows


def _teamclaude_origin() -> Optional[Tuple[str, str]]:
    """``(origin, hostport)`` when this profile's Anthropic route is a TeamClaude loopback, None when it provably is not (no ``model`` section, another
    provider, another host). RAISES when the config cannot be read: the route cannot be told, and ``read_anthropic`` must not guess it is not TeamClaude."""
    cfg = _read_config()
    model = cfg.get("model") if isinstance(cfg, dict) else None
    if not isinstance(model, dict) or str(model.get("provider") or "").strip().lower() != "anthropic":
        return None
    return _loopback_origin(model.get("base_url"))


def _read_teamclaude(origin: str, hostport: str) -> Dict[str, Any]:
    """The TeamClaude result for a loopback route (asked after Hermes, see ``read_anthropic``). A read that fails is a FAILED read: the stale rule
    keeps the last good numbers."""
    try:
        payload = _get_json(origin + "/teamclaude/quota", {"Accept": "application/json"}, TEAMCLAUDE_TIMEOUT, TEAMCLAUDE_MAX_BYTES)
        aggregate = payload.get("aggregate") if isinstance(payload, dict) else None
        if not isinstance(aggregate, dict):
            raise _Unreadable("unexpected answer shape")
        windows = _teamclaude_windows(aggregate)
        if not windows:
            raise _Unreadable("no usage windows")
    except Exception as exc:  # noqa: BLE001 - every failure is fixed text
        return _failed("anthropic", exc)
    return _result("anthropic", "ok", connected=True, source="teamclaude", account_key=f"teamclaude@{hostport}", windows=windows)


def _snapshot_windows(pid: str, snapshot: Any) -> List[Dict[str, Any]]:
    ids = _HERMES_IDS[pid]
    windows = []
    for item in getattr(snapshot, "windows", None) or ():
        wid = ids.get(getattr(item, "label", None))
        used = _number(getattr(item, "used_percent", None))
        if wid is None or used is None:
            continue
        reset = getattr(item, "reset_at", None)
        scope = "model" if getattr(item, "scope", "account") == "model" else "account"
        windows.append(_window(wid, used, _iso_dt(reset) if isinstance(reset, datetime) else None, scope))
    return windows


def _read_hermes(pid: str) -> Dict[str, Any]:
    errors: List[BaseException] = []
    try:
        snapshot = _usage_fetcher(pid, errors.append)
    except ImportError:
        return _result(pid, "unknown", connected=False, reason=f"this Hermes cannot read {_LABELS[pid]} usage")
    if errors:
        return _failed(pid, errors[0])
    if snapshot is None:
        return _not_connected(pid)
    if getattr(snapshot, "unavailable_reason", None):
        if pid == "anthropic":  # stock's only reason here: an API key has no OAuth usage (account_usage.py :566-568)
            return _result(pid, "unknown", connected=True, source="hermes", reason="API key, no plan limits")
        return _result(pid, "unknown", connected=True, source="hermes", reason=f"{_LABELS[pid]} usage is not available", failed=True,
                       detail="usage not available")
    windows = _snapshot_windows(pid, snapshot)
    if not windows:
        return _result(pid, "unknown", connected=True, source="hermes", reason=f"{_LABELS[pid]} reported no usage windows", failed=True,
                       detail="no usage windows")
    plan = getattr(snapshot, "plan", None)
    identity = getattr(snapshot, "identity", None) if pid == "openai-codex" else None
    return _result(pid, "ok", connected=True, source="hermes", windows=windows,
                   plan=plan[:40] if isinstance(plan, str) and plan.strip() else None,
                   account_key=identity[:200] if isinstance(identity, str) and identity.strip() else None)


def read_anthropic() -> Dict[str, Any]:
    """Route first, then source (Q1b). On a TeamClaude loopback route (``model.provider: anthropic`` and the literal ``127.0.0.1``) the ONLY source is
    TeamClaude's ``/teamclaude/quota``: Hermes's fetcher is never called there, not even after a TeamClaude failure. Why: stock's resolver counts the
    proxy's ``cc-`` key as OAuth and would send it to api.anthropic.com every 5 minutes, and with no env key it reads (and can refresh) Claude Code's
    own login, which is not the account TeamClaude serves. A failed TeamClaude read is a failed read: the stale rule keeps the last good numbers.
    A config that cannot be read is a failed read too (we cannot prove the route is not TeamClaude), with no call to either source.
    On every other route Hermes's ``fetch_account_usage("anthropic")`` is the only source (an API key gives ``unknown`` with its reason); there is no
    loopback to ask. One call here is one read for the cache's 300 s floor."""
    try:
        found = _teamclaude_origin()
    except Exception:  # noqa: BLE001 - the exception's text is never used
        return _failed("anthropic", _Unreadable("config unreadable"), connected=False)
    if found is None:
        return _read_hermes("anthropic")
    return _read_teamclaude(*found)


def read_codex() -> Dict[str, Any]:
    return _read_hermes("openai-codex")


# -- SuperGrok ---------------------------------------------------------------------------------------------------------------------
def _grok_window(payload: Any) -> Dict[str, Any]:
    """``config.creditUsagePercent`` (0..100) and ``config.currentPeriod.end`` (else ``config.billingPeriodEnd``) -> the one ``week`` window.
    A percent that is missing while a ``currentPeriod`` with an end is present reads as 0 (xAI omits it at 0 %: t3code#15878); else unusable."""
    config = payload.get("config") if isinstance(payload, dict) else None
    if not isinstance(config, dict):
        raise _Unreadable("unexpected answer shape")
    period = config.get("currentPeriod")
    end = _parse_time(period.get("end")) if isinstance(period, dict) else None
    end = end or _parse_time(config.get("billingPeriodEnd"))
    if "creditUsagePercent" in config:
        used = _number(config["creditUsagePercent"])
    else:
        used = 0.0 if isinstance(period, dict) and end else None
    if used is None:
        raise _Unreadable("unexpected answer shape")
    return _window("week", used, end, "account")


def read_supergrok() -> Dict[str, Any]:
    pid = "xai-oauth"
    try:
        creds = _xai_credentials()
    except ImportError:
        return _result(pid, "unknown", connected=False, reason="this Hermes cannot read SuperGrok usage")
    except Exception as exc:  # noqa: BLE001 - credentials that cannot be resolved: unknown, and nothing of the message
        return _failed(pid, exc, connected=False)
    token = str(creds.get("api_key") or "").strip() if isinstance(creds, dict) else ""
    if not isinstance(creds, dict) or creds.get("provider") != "xai-oauth" or not token:
        return _not_connected(pid)  # an XAI_API_KEY alone is the pay-per-token API: no subscription pool
    try:
        headers = {**_xai_headers(), "Accept": "application/json", "Authorization": f"Bearer {token}"}
        payload = _get_json(GROK_BILLING_URL, headers, GROK_TIMEOUT, GROK_MAX_BYTES)
        window = _grok_window(payload)
    except Exception as exc:  # noqa: BLE001 - every failure is fixed text
        return _failed(pid, exc)
    return _result(pid, "ok", connected=True, source="grok-billing", windows=[window])


_READERS: Dict[str, Callable[[], Dict[str, Any]]] = {"anthropic": read_anthropic, "xai-oauth": read_supergrok, "openai-codex": read_codex}


def _safe_read(pid: str) -> Dict[str, Any]:
    try:
        return _READERS[pid]()
    except Exception as exc:  # noqa: BLE001 - one provider's bug is one row of unknown, never a 500 for the other two
        return _failed(pid, exc, connected=False)


# -- the cache ---------------------------------------------------------------------------------------------------------------------
class _Entry:
    __slots__ = ("result", "last_attempt", "good", "good_at", "failure")

    def __init__(self) -> None:
        self.result: Optional[Dict[str, Any]] = None
        self.last_attempt = 0.0
        self.good: Optional[Dict[str, Any]] = None
        self.good_at = 0.0
        self.failure: Optional[Dict[str, Any]] = None


_entries: Dict[Tuple[str, str], _Entry] = {}
_key_locks: Dict[Tuple[str, str], threading.Lock] = {}
_guard = threading.Lock()


def reset() -> None:
    """Forget everything (tests)."""
    with _guard:
        _entries.clear()
        _key_locks.clear()


def last_failure(profile: str, pid: str) -> Optional[Dict[str, Any]]:
    """``{status, detail, at}`` of the last failed read of this provider (``status`` None for a transport error), or None after a good read."""
    with _guard:
        entry = _entries.get((profile, pid))
        return dict(entry.failure) if entry is not None and entry.failure is not None else None


def _reusable(entry: _Entry, now: float, refresh: bool) -> bool:
    """May the last attempt be served instead of asking upstream? A clock that moved back makes the age negative: read again."""
    if entry.result is None:
        return False
    age = now - entry.last_attempt
    if age < 0:
        return False
    limit = MIN_INTERVAL_SECONDS if refresh or entry.result["state"] != "ok" else FRESH_SECONDS
    return age < limit


def _settle(entry: _Entry, result: Dict[str, Any], now: float) -> None:
    result["as_of"] = _iso(now)
    entry.result = result
    entry.last_attempt = now
    if result["state"] == "ok":
        entry.good, entry.good_at, entry.failure = result, now, None
    elif result["failed"]:
        entry.failure = {"status": result["status"], "detail": result["detail"], "at": _iso(now)}
    else:  # a definite "not connected" / "API key": the old numbers belong to a login that is gone
        entry.good, entry.failure = None, None


def _row(entry: _Entry, now: float) -> Dict[str, Any]:
    """The D4 row for one provider from its cache entry; a failed read in front of a good one under 6 h old is ``stale`` with the old numbers."""
    result = entry.result
    assert result is not None
    shown, state = result, result["state"]
    if result["failed"]:
        if entry.good is not None and now - entry.good_at < STALE_KEEP_SECONDS:
            shown, state = entry.good, "stale"
        else:
            entry.good = None
    return {
        "id": result["id"], "label": _LABELS[result["id"]], "connected": shown["connected"], "source": shown["source"],
        "account_key": shown["account_key"], "plan": shown["plan"], "windows": [dict(w) for w in shown["windows"]],
        "as_of": shown["as_of"] if state in ("ok", "stale") else None, "state": state,
        "reason": result["reason"] if state in ("stale", "unknown") else None, "login": dict(LOGIN_UNKNOWN),
    }


def _warn_threshold(pid: str) -> Optional[float]:
    """``warn_used_percent`` of a row: a finite number clamped to 0..100, or None. Never raises: a Hermes without the policy, or a provider
    hook that blows up, is None (the threshold is a decoration, never a reason to lose the row)."""
    try:
        number = _number(_warn_percent(pid))
    except Exception:  # noqa: BLE001
        return None
    return _percent(number) if number is not None else None


def _provider(profile: str, pid: str, refresh: bool) -> Dict[str, Any]:
    key = (profile, pid)
    with _guard:
        entry = _entries.setdefault(key, _Entry())
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:  # one read of a provider at a time: a second caller waits and then finds it cached
        now = _clock()
        if not _reusable(entry, now, refresh):
            result = _safe_read(pid)
            now = _clock()
            with _guard:
                _settle(entry, result, now)
        with _guard:
            row = _row(entry, now)
    row["warn_used_percent"] = _warn_threshold(pid)
    return row


def build_answer(profile: str, refresh: bool = False) -> Dict[str, Any]:
    """The D4 answer for ``profile`` (the one this process serves; the route checks that before it calls). The three providers are read at the same
    time, so the slowest one bounds the call, not their sum."""
    with ThreadPoolExecutor(max_workers=len(PROVIDERS), thread_name_prefix="positronick-quota") as pool:
        futures = [pool.submit(_provider, profile, pid, refresh) for pid, _text in PROVIDERS]
        rows = [future.result() for future in futures]
    return {"profile": profile, "fetched_at": _iso(_clock()), "providers": rows}


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
