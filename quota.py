"""Quota (v0.7, spec t_8e347a6f section 7 Q1): the subscription numbers of Claude, SuperGrok and ChatGPT / Codex for ``GET /quota``.

Pure functions plus one cache, no FastAPI and no Hermes import at module level (Hermes loads ``dashboard/plugin_api.py`` outside a package,
and this file is loaded by path the same way ``ticket_meta.py`` is). Three readers, one per provider:

* ``read_anthropic`` (Q1b): the route decides the source. A TeamClaude loopback route (``model.provider: anthropic`` on the literal ``127.0.0.1``):
  TeamClaude's ``GET <origin>/teamclaude/quota`` (2 s, no key, no cookie, no redirect) ONLY; Hermes's fetcher is never called there (stock would
  send the proxy's ``cc-`` key to Anthropic, or read Claude Code's own login). Any other route: Hermes's own
  ``agent.account_usage.fetch_account_usage("anthropic", api_key=<token>)`` only, with a login Hermes ITSELF holds passed EXPLICITLY (0.8.1, M3): an env or
  ``.env`` ``sk-ant-oat`` key (``ANTHROPIC_TOKEN`` / ``CLAUDE_CODE_OAUTH_TOKEN``), an ``sk-ant-api`` ``ANTHROPIC_API_KEY``, or an ``anthropic`` OAuth pool row
  (``last_status`` None or ok, source neither ``claude_code`` nor ``env:*``). Stock never resolves a Claude credential here, so Claude Code's own login
  (``~/.claude/.credentials.json``, the Keychain) is never read, refreshed or rewritten; with no such key the row is ``not_connected`` and the fetcher is not called.
  A failed read, or a config that cannot be read, is a failed read (``stale`` after a good one).
* ``read_codex``: ``fetch_account_usage("openai-codex")``.
* ``read_supergrok``: our own GET of ``https://cli-chat-proxy.grok.com/v1/billing?format=credits`` (fixed URL, 8 s, 64 KB cap, no redirect)
  with the bearer of ``hermes_cli.auth_xai.resolve_xai_http_credentials()``, only when that is an ``xai-oauth`` login. That resolver runs
  ``load_pool().select()``, which refreshes and saves (0.8.1, M1/M2): it is called only when THIS home's own ``auth.json`` holds an xAI login (a
  profile never borrows the root's grant), and a ``not_connected`` row obeys the 300 s floor like the others.

Cache (per profile and provider): a good read is fresh for 5 minutes; anything else is read again after 5 minutes; no call reaches an upstream
less than 300 s after the last one, ``refresh=1`` or not; the last good numbers survive a failed read for 6 hours and are served as ``stale``.
Every failure becomes fixed text (the HTTP status and its standard reason phrase, or the exception's class name): an upstream body, header,
URL or exception message never reaches the answer. The status of the last failed read is kept per provider for Q2 (``last_failure``).

Every provider row also carries ``warn_used_percent`` (Q1b): the warn threshold of that provider's ``account_usage_policy()`` when its
``display_mode`` is ``persistent``, else ``null`` (also on a Hermes without ``normalize_account_usage_policy``, v0.23.6). It is read when the
answer is built and is not part of the cache.

Login health (Q2, spec D8): every row's ``login`` object. Read only, never a write: no ``select()``, no refresh, no auth-store save. The route decides
the source, as for the numbers. A TeamClaude loopback route: ONLY TeamClaude's ``GET <origin>/teamclaude/status``, read inside the same call (so the same
300 s floor and the same cache entry) as ``/teamclaude/quota``; the Anthropic pool and ``get_provider_auth_state("anthropic")`` are never touched there,
and a config that cannot be read is ``unknown``. Every other row: the persisted pool rows' ``last_status``, the auth store's ``last_auth_error`` and Q1's
recorded 401/403. Those two are local file reads, made on every poll. A ``not_connected`` row is NOT local for Claude (Hermes route) and Codex: stock's resolvers behind
a ``None`` can refresh (Claude Code's token POST, ``load_pool().select()``). So inside the 300 s floor such a row re-checks only the PRESENCE of a
credential (pool rows, a stored token, a Hermes-owned env key: file reads, never a resolver, never a refresh; Claude Code's credentials file does not count)
and calls the fetcher again only when one appeared that was not there at the last read. SuperGrok's row is the same (its resolver refreshes too): the presence
is read from this home's own ``auth.json`` only. An upstream read never comes sooner than 300 s after the last one otherwise.

Never raises into the route: a reader that blows up is one row of ``unknown``.
"""
from __future__ import annotations

import json
import math
import os
import re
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
TEAMCLAUDE_STATUS_MAX_BYTES = 1024 * 1024  # /teamclaude/status also lists sessions and a fleet timeline: 14 KB for two accounts today

LOGIN_UNKNOWN = {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None}
EXPIRING_WITHIN_SECONDS = 72 * 3600.0
# The fixed ``why`` texts of spec D8. Nothing an upstream said reaches a ``login`` field, except a ``code`` that is a short snake_case word and a
# TeamClaude remedy that matches ``_REMEDY_RE``.
WHY_DEAD = "Sign-in was revoked or expired"
WHY_REFUSED = "Refresh was refused"
WHY_TEAMCLAUDE = "TeamClaude: account needs a new login"
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{1,39}")  # Hermes's and TeamClaude's codes look like this; a token or free text does not, and is dropped
_REMEDY_RE = re.compile(r"teamclaude [a-z -]+")  # spec D8, used with fullmatch (a trailing newline does not slip through)
_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
TEAMCLAUDE_DEFAULT_REMEDY = "teamclaude login"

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


def _default_usage_fetcher(provider: str, on_error: Callable[[BaseException], None], api_key: Optional[str] = None) -> Any:
    """Stock ``agent.account_usage.fetch_account_usage`` (v0.23.6 :686-730): a snapshot, or None (no login, or it failed: ``on_error`` got it).
    With ``api_key`` the credential is passed EXPLICITLY (0.8.1, M3): stock then neither resolves a credential (no Claude Code file, no Keychain) nor
    refreshes one nor touches the pool (``_fetch_anthropic_account_usage``: ``explicit`` skips ``resolve_anthropic_token`` and the 401 refresh path).
    A stock whose ``fetch_account_usage`` cannot take ``api_key`` is not called at all (it would resolve a credential of its own)."""
    import inspect

    from agent.account_usage import fetch_account_usage

    try:  # ``on_error`` arrived after v0.23.0 (the dev fork has none): without it a failed fetch cannot be told from "no login"
        params = inspect.signature(fetch_account_usage).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: Dict[str, Any] = {}
    if "on_error" in params:
        kwargs["on_error"] = on_error
    if api_key is not None:
        if "api_key" not in params:
            raise ImportError("this Hermes cannot fetch usage with an explicit key")
        kwargs["api_key"] = api_key
    return fetch_account_usage(provider, **kwargs)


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


def _default_pool_entries(pid: str) -> Any:
    """The persisted credential-pool rows of ``pid`` (dicts with ``last_status``, ``last_status_at``, ``last_error_reason``), read from auth.json by stock
    ``hermes_cli.auth.read_credential_pool`` (v0.23.6 :936, v1.0.3 :931). NOT ``load_pool(pid).entries()``: ``load_pool`` seeds from singletons and the
    environment and calls ``pool._persist()`` when that changed anything (v0.23.6 credential_pool.py :2803-2870), and that is a write."""
    if pid == "xai-oauth":  # 0.8.1: this home's OWN rows only; stock's read falls back to the ROOT's grant for a named profile
        rows = _own_auth_store().get("credential_pool")
        rows = rows.get(pid) if isinstance(rows, dict) else None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    from hermes_cli.auth import read_credential_pool

    return read_credential_pool(pid)


def _default_auth_state(pid: str) -> Any:
    """Stock ``hermes_cli.auth.get_provider_auth_state`` (v0.23.6 :1189, v1.0.3 :1178): the persisted state of ``pid`` (``last_auth_error`` lives in it), a read."""
    if pid == "xai-oauth":  # 0.8.1: this home's OWN state only (same reason as ``_default_pool_entries``)
        state = _own_auth_store().get("providers")
        state = state.get(pid) if isinstance(state, dict) else None
        return state if isinstance(state, dict) else None
    from hermes_cli.auth import get_provider_auth_state

    return get_provider_auth_state(pid)


_clock: Callable[[], float] = _default_clock
_client_factory: Callable[[], httpx.Client] = _default_client_factory
_usage_fetcher: Callable[[str, Callable[[BaseException], None]], Any] = _default_usage_fetcher
_xai_credentials: Callable[[], Any] = _default_xai_credentials
_xai_headers: Callable[[], Dict[str, str]] = _default_xai_headers
_read_config: Callable[[], Any] = _default_read_config
_warn_percent: Callable[[str], Optional[float]] = _default_warn_percent
_pool_entries: Callable[[str], Any] = _default_pool_entries
_auth_state: Callable[[str], Any] = _default_auth_state


def _home_dir() -> str:
    """THIS process's Hermes home (stock ``get_hermes_home``: for a bot profile ``<root>/profiles/<name>``), else ``$HERMES_HOME``, else ``~/.hermes``."""
    try:
        from hermes_constants import get_hermes_home

        return str(get_hermes_home())
    except Exception:  # noqa: BLE001
        return (os.environ.get("HERMES_HOME") or "").strip() or os.path.join(os.path.expanduser("~"), ".hermes")


def _own_auth_store() -> Dict[str, Any]:
    """THIS home's own ``<home>/auth.json`` parsed, opened read-only; ``{}`` when it is missing, unreadable or not a JSON object. NOT stock's
    ``read_credential_pool`` / ``get_provider_auth_state``, which fall back to the ROOT's login for a named profile."""
    try:
        with open(os.path.join(_home_dir(), "auth.json"), encoding="utf-8-sig") as handle:
            store = json.load(handle)
    except (OSError, ValueError):
        return {}
    return store if isinstance(store, dict) else {}


def _env_value(name: str) -> str:
    """``name`` from the process environment, else from the profile's ``.env``; '' when unset or blank. The caller keeps it in a local only."""
    value = (os.environ.get(name) or "").strip().strip("\"'")
    if value:
        return value
    try:
        with open(os.path.join(_home_dir(), ".env"), encoding="utf-8", errors="replace") as handle:
            for line in handle:
                key, sep, text = line.strip().partition("=")
                if sep and key.removeprefix("export ").strip() == name and text.strip().strip("\"'"):
                    return text.strip().strip("\"'")
    except OSError:
        pass
    return ""


def _claude_env_token() -> Optional[str]:
    """A HERMES-OWNED key in the environment or the profile's ``.env`` (0.8.1, M3), by prefix: first an ``sk-ant-oat`` in ``ANTHROPIC_TOKEN`` /
    ``CLAUDE_CODE_OAUTH_TOKEN``, then an ``sk-ant-api`` in ``ANTHROPIC_API_KEY``. Any other value (TeamClaude's ``cc-`` key, a proxy key) is not one."""
    for name in ("ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        value = _env_value(name)
        if value.startswith("sk-ant-oat"):
            return value
    value = _env_value("ANTHROPIC_API_KEY")
    return value if value.startswith("sk-ant-api") else None


def _claude_pool_token() -> Optional[str]:
    """The token of the first ``anthropic`` pool row that Hermes owns and that is usable as it is: ``auth_type: oauth``, a non-empty access token,
    ``last_status`` None or ``ok`` (a dead or exhausted row is one stock skips before it falls back to Claude Code's login), and a ``source`` that is
    neither ``claude_code`` (Claude Code's file, borrowed) nor ``env:*`` (an env key, judged by ``_claude_env_token``). A file read, never ``load_pool``."""
    try:
        rows = _pool_entries("anthropic")
    except Exception:  # noqa: BLE001 - an unreadable pool says nothing
        return None
    for row in rows if isinstance(rows, (list, tuple)) else ():
        source = str(_field(row, "source") or "").strip().lower()
        status = _field(row, "last_status")
        token = str(_field(row, "access_token") or "").strip()
        if (str(_field(row, "auth_type") or "").strip().lower() == "oauth" and token and (status is None or str(status).strip().lower() == "ok")
                and source != "claude_code" and not source.startswith("env:")):
            return token
    return None


def _default_claude_token() -> Optional[str]:
    """The HERMES-OWNED Claude credential to hand to stock EXPLICITLY, or None (0.8.1, M3). Claude Code's own ``~/.claude/.credentials.json`` and the macOS
    Keychain are never one. The value lives only in the caller's local for one fetch: never in the cache, the fingerprint, the answer or a log."""
    return _claude_env_token() or _claude_pool_token()


def _default_claude_owned() -> Dict[str, bool]:
    """Which HERMES-OWNED Claude credentials exist (booleans only; the Q2 presence fingerprint). Files and environment only."""
    return {"pool": _claude_pool_token() is not None, "env": _claude_env_token() is not None}


def _default_xai_own() -> Dict[str, bool]:
    """What THIS home's OWN ``auth.json`` holds for ``xai-oauth`` (0.8.1, M1/M2): ``pool`` (credential-pool rows), ``state`` (a provider-state block, even a
    tokenless one: stock's own quarantine leaves ``{tokens: {}, last_auth_error}`` there), ``token`` (a stored access or refresh token). Booleans only; a
    missing or unreadable file is all False. Only ``pool`` and ``token`` are a login."""
    out = {"pool": False, "state": False, "token": False}
    store = _own_auth_store()
    pool, providers = store.get("credential_pool"), store.get("providers")
    rows = pool.get("xai-oauth") if isinstance(pool, dict) else None
    state = providers.get("xai-oauth") if isinstance(providers, dict) else None
    out["pool"] = isinstance(rows, list) and bool(rows)
    if isinstance(state, dict) and state:
        tokens = state.get("tokens")
        out["state"] = True
        out["token"] = any(isinstance(box, dict) and bool(box.get("access_token") or box.get("refresh_token")) for box in (tokens, state))
    return out


_claude_token: Callable[[], Optional[str]] = _default_claude_token
_claude_owned: Callable[[], Dict[str, bool]] = _default_claude_owned
_xai_own: Callable[[], Dict[str, bool]] = _default_xai_own


def _default_presence(pid: str) -> Dict[str, bool]:
    """Which local credentials exist for ``pid`` (booleans only; no value is read into the answer). Every source is a file or the environment: NEVER a
    stock resolver (those refresh) and never the fetcher. Used only to decide whether a ``not_connected`` row may skip the 300 s floor. Claude: only a
    HERMES-OWNED credential counts (Claude Code's own file does not). SuperGrok: only THIS home's own ``auth.json`` counts (never the root's grant)."""
    if pid == "xai-oauth":
        own = _xai_own()
        return {"pool": bool(own.get("pool")), "token": bool(own.get("token"))}
    if pid == "anthropic":
        return {str(k): bool(v) for k, v in _claude_owned().items()}
    found: Dict[str, bool] = {}
    try:
        found["pool"] = bool(_pool_entries(pid))
    except Exception:  # noqa: BLE001
        found["pool"] = False
    try:
        state = _auth_state(pid)
        tokens = state.get("tokens") if isinstance(state, dict) else None
        found["token"] = any(isinstance(box, dict) and bool(box.get("access_token") or box.get("refresh_token")) for box in (tokens, state))
    except Exception:  # noqa: BLE001
        found["token"] = False
    return found


_presence: Callable[[str], Dict[str, bool]] = _default_presence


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
            detail: Optional[str] = None, route: Optional[str] = None, tc_accounts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    # Claude only: ``route`` is where its login health comes from. "hermes" (the pool rows and the auth store), "teamclaude" (``tc_accounts``, read from
    # /teamclaude/status inside the same call as the numbers; None when that read failed) or "unreadable" (the config could not be read). Anything else,
    # including a reader that blew up before it knew the route, is ``unknown``: no source is asked.
    return {"id": pid, "state": state, "connected": connected, "source": source, "account_key": account_key, "plan": plan,
            "windows": windows or [], "reason": reason, "failed": failed, "status": status, "detail": detail, "as_of": None,
            "route": route, "tc_accounts": tc_accounts}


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


_tc_attempts: Dict[str, Tuple[float, Optional[bool]]] = {}  # origin -> (when the last request to it started, did TeamClaude answer well; None until known)


def claim_teamclaude_attempt(origin: str) -> Tuple[bool, Optional[bool]]:
    """The ONE 300 s floor per TeamClaude origin, shared by ``/quota`` and ``/usage``: ``(True, None)`` and the origin is stamped now when nobody has asked
    it in the last ``MIN_INTERVAL_SECONDS`` (success or failure); else ``(False, answer of that last attempt)`` and the caller makes NO request."""
    with _guard:
        now = _clock()
        last = _tc_attempts.get(origin)
        if last is not None and 0 <= now - last[0] < MIN_INTERVAL_SECONDS:
            return False, last[1]
        _tc_attempts[origin] = (now, None)
        return True, None


def note_teamclaude_result(origin: str, ok: bool) -> None:
    """Record whether the attempt that ``claim_teamclaude_attempt`` just granted found TeamClaude (a good ``/teamclaude/quota`` answer)."""
    with _guard:
        last = _tc_attempts.get(origin)
        if last is not None:
            _tc_attempts[origin] = (last[0], bool(ok))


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


def _vetted_code(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _CODE_RE.fullmatch(value) else None


def _vetted_remedy(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and len(value) <= 80 and _REMEDY_RE.fullmatch(value) else None


def _tc_accounts(payload: Any) -> List[Dict[str, Any]]:
    """The Claude accounts of a ``/teamclaude/status`` answer, cut down to what login health needs (no name, no token, no free text). An account that is
    disabled on purpose, or that serves another provider (a Codex account), is not part of Claude's login. Raises when the answer has no account list."""
    raw = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise _Unreadable("unexpected answer shape")
    accounts = []
    for item in raw[:64]:
        if not isinstance(item, dict) or item.get("disabled") is True:
            continue
        provider = item.get("provider")
        if isinstance(provider, str) and provider.strip().lower() != "anthropic":
            continue
        reason = item.get("errorReason") if isinstance(item.get("errorReason"), dict) else {}
        lost = bool(item.get("subscriptionLost"))
        dead = item.get("status") == "error" or lost
        code = _vetted_code(reason.get("code")) if dead else None
        accounts.append({
            "dead": dead,
            "code": code or ("subscription_lost" if dead and lost else None),
            "remedy": _vetted_remedy(reason.get("remedy")) if dead else None,
            "since_ms": _number(item.get("lastRefreshAt")) if dead else None,
            "expires_ms": _number(item.get("refreshTokenExpiresAt")),
        })
    return accounts


def _read_teamclaude_status(origin: str) -> Optional[List[Dict[str, Any]]]:
    """Login health's one extra upstream read: TeamClaude's ``GET <origin>/teamclaude/status`` (same origin, 2 s, no key, no redirect). None when it cannot be
    read; login health then says ``unknown`` and nothing of the failure is kept."""
    try:
        return _tc_accounts(_get_json(origin + "/teamclaude/status", {"Accept": "application/json"}, TEAMCLAUDE_TIMEOUT, TEAMCLAUDE_STATUS_MAX_BYTES))
    except Exception:  # noqa: BLE001 - nothing of the failure is used
        return None


def _read_teamclaude(origin: str, hostport: str) -> Dict[str, Any]:
    """The TeamClaude result for a loopback route (asked after Hermes, see ``read_anthropic``). A read that fails is a FAILED read: the stale rule
    keeps the last good numbers. The login-health read (``/teamclaude/status``) belongs to this same call: one poll is one read of TeamClaude for the cache's
    floor, and it is made whether or not the numbers could be read (a dead login is when the numbers fail). The origin's attempt stamp is shared with ``/usage``
    (``claim_teamclaude_attempt``): when ``/usage`` asked this origin less than 300 s ago, no request is made here and the read is a failed one."""
    claimed, _last = claim_teamclaude_attempt(origin)
    if not claimed:
        result = _failed("anthropic", _Unreadable("TeamClaude was asked a moment ago"))
        result["route"], result["tc_accounts"] = "teamclaude", None
        return result
    accounts = _read_teamclaude_status(origin)
    try:
        payload = _get_json(origin + "/teamclaude/quota", {"Accept": "application/json"}, TEAMCLAUDE_TIMEOUT, TEAMCLAUDE_MAX_BYTES)
        aggregate = payload.get("aggregate") if isinstance(payload, dict) else None
        if not isinstance(aggregate, dict):
            raise _Unreadable("unexpected answer shape")
        windows = _teamclaude_windows(aggregate)
        if not windows:
            raise _Unreadable("no usage windows")
    except Exception as exc:  # noqa: BLE001 - every failure is fixed text
        result = _failed("anthropic", exc)
    else:
        result = _result("anthropic", "ok", connected=True, source="teamclaude", account_key=f"teamclaude@{hostport}", windows=windows)
    note_teamclaude_result(origin, result["state"] == "ok")
    result["route"], result["tc_accounts"] = "teamclaude", accounts
    return result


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


def _read_hermes(pid: str, api_key: Optional[str] = None) -> Dict[str, Any]:
    errors: List[BaseException] = []
    try:
        snapshot = _usage_fetcher(pid, errors.append) if api_key is None else _usage_fetcher(pid, errors.append, api_key=api_key)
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
    loopback to ask. One call here is one read for the cache's 300 s floor. Claude's numbers on a direct route come only from a login Hermes itself holds,
    passed to stock EXPLICITLY (0.8.1, M3): an owned env or ``.env`` key, or an owned OAuth pool row (``_default_claude_token``). Stock is never asked to
    resolve a credential, so Claude Code's own login (its file, the Keychain) is never read, refreshed or rewritten; without an owned key the row is
    ``not_connected`` and the fetcher is not called. The key lives in a local for the one call only."""
    try:
        found = _teamclaude_origin()
    except Exception:  # noqa: BLE001 - the exception's text is never used
        result = _failed("anthropic", _Unreadable("config unreadable"), connected=False)
        result["route"] = "unreadable"
        return result
    if found is None:
        try:
            token = _claude_token()
        except Exception:  # noqa: BLE001 - cannot tell: fail closed, no stock call
            token = None
        result = _read_hermes("anthropic", api_key=token) if token else _not_connected("anthropic")
        token = None
        result["route"] = "hermes"
        return result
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
    try:  # 0.8.1 (M2): only a login in THIS home's own auth.json. The resolver below runs ``select()`` (refresh + save), and a named profile would borrow the root's grant
        own = _xai_own()
        has_own = bool(own.get("pool") or own.get("token"))  # a tokenless ``state`` (stock's own quarantine leaves one) is no login
    except Exception:  # noqa: BLE001 - cannot tell: fail closed, no resolver call
        has_own = False
    if not has_own:
        return _not_connected(pid)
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


# -- login health (Q2, spec D8) ----------------------------------------------------------------------------------------------------
def _login(state: str = "unknown", *, since: Optional[str] = None, code: Optional[str] = None, why: Optional[str] = None,
           expires_at: Optional[str] = None, command: Optional[str] = None) -> Dict[str, Any]:
    return {"state": state, "since": since, "code": code, "why": why, "expires_at": expires_at, "command": command}


def _auth_add_command(profile: str, pid: str) -> Optional[str]:
    """``hermes auth add <id>``, with ``-p <profile>`` for a profile that is not the default one (stock's own commands, web_server_oauth.py:238-260)."""
    if profile == "default":
        return f"hermes auth add {pid}"
    return f"hermes -p {profile} auth add {pid}" if _PROFILE_RE.fullmatch(profile or "") else None


def _field(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def _any_time(value: Any) -> Optional[str]:
    """An epoch (seconds), an ISO-8601 string, or None, as ``YYYY-MM-DDTHH:MM:SSZ``."""
    number = _number(value)
    if number is not None and number > 0:
        try:
            return _iso(number)
        except (OverflowError, OSError, ValueError):
            return None
    return _parse_time(value)


def _teamclaude_login(accounts: Optional[List[Dict[str, Any]]], now: float) -> Dict[str, Any]:
    """Claude behind TeamClaude (D8): ``relogin`` only when EVERY account is dead; else ``expiring`` for the soonest refresh-token expiry within 72 h
    among the accounts still alive; else ``ok`` when one is alive. Nothing readable: ``unknown``."""
    if not accounts:
        return _login()
    alive = [a for a in accounts if not a["dead"]]
    if not alive:
        first = accounts[0]
        remedy = next((a["remedy"] for a in accounts if a["remedy"]), None) or TEAMCLAUDE_DEFAULT_REMEDY
        return _login("relogin", since=_ms_to_iso(first["since_ms"]), code=first["code"], why=WHY_TEAMCLAUDE, command=remedy)
    soonest = min((a["expires_ms"] for a in alive if a["expires_ms"] is not None and a["expires_ms"] > 0), default=None)
    if soonest is not None and soonest / 1000.0 - now <= EXPIRING_WITHIN_SECONDS:
        stamp = _ms_to_iso(soonest)
        if stamp is not None:
            verb = "expires" if soonest / 1000.0 > now else "expired"
            return _login("expiring", why=f"Login {verb} {stamp[:10]} {stamp[11:16]} UTC", expires_at=stamp, command=TEAMCLAUDE_DEFAULT_REMEDY)
    return _login("ok")


def _hermes_login(profile: str, pid: str, connected: bool, failure: Optional[Dict[str, Any]], denied_since: Optional[str]) -> Dict[str, Any]:
    """A provider that Hermes itself signs in (D8): the persisted pool rows, the persisted auth state, then Q1's recorded 401/403. Every source is a file
    read of what Hermes already stored: no ``select()``, no refresh, no auth-store save. A source that cannot be read says nothing."""
    command = _auth_add_command(profile, pid)
    try:  # (a) a pool row Hermes marked dead
        rows = _pool_entries(pid)
        dead = next((r for r in rows if _field(r, "last_status") == "dead"), None) if isinstance(rows, (list, tuple)) else None
    except Exception:  # noqa: BLE001
        dead = None
    if dead is not None:
        return _login("relogin", since=_any_time(_field(dead, "last_status_at")), code=_vetted_code(_field(dead, "last_error_reason")), why=WHY_DEAD,
                      command=command)
    try:  # (b) the marker Hermes leaves when it quarantines a login whose refresh was refused
        state = _auth_state(pid)
        marker = state.get("last_auth_error") if isinstance(state, dict) else None
        tokens = state.get("tokens") if isinstance(state, dict) else None
        # Stock clears the tokens when it writes the marker, and a later login puts tokens back without removing it: a marker next to a token is stale.
        has_token = any(isinstance(box, dict) and (box.get("access_token") or box.get("refresh_token")) for box in (tokens, state))
    except Exception:  # noqa: BLE001
        marker, has_token = None, False
    if isinstance(marker, dict) and marker.get("relogin_required") is True and not has_token:
        code = _vetted_code(marker.get("code"))
        return _login("relogin", since=_any_time(marker.get("at")), code=code, why=f"{WHY_REFUSED} ({code})" if code else WHY_REFUSED, command=command)
    status = failure.get("status") if failure else None  # (c) the usage or billing read answered 401/403
    if status in (401, 403):
        return _login("relogin", since=denied_since, code=f"http_{status}", why=f"Usage check answered {status}", command=command)
    return _login("ok") if connected else _login()


def read_login(profile: str, pid: str, result: Dict[str, Any], failure: Optional[Dict[str, Any]], denied_since: Optional[str], now: float) -> Dict[str, Any]:
    """The ``login`` object of one row (spec D8). Route first: on a TeamClaude route Claude's login is TeamClaude's ``/status`` ONLY (read with the numbers);
    an unreadable config gives ``unknown`` with no source asked; every other row reads Hermes's stored state. Never raises, never a write."""
    try:
        if pid == "anthropic":
            if result.get("route") == "teamclaude":
                return _teamclaude_login(result.get("tc_accounts"), now)
            if result.get("route") != "hermes":  # "unreadable", or a reader that failed before it knew the route: no source is asked
                return _login()
        return _hermes_login(profile, pid, bool(result["connected"]), failure, denied_since)
    except Exception:  # noqa: BLE001 - login health is one more field, never a reason to lose the row
        return _login()


# -- the cache ---------------------------------------------------------------------------------------------------------------------
class _Entry:
    __slots__ = ("result", "last_attempt", "good", "good_at", "failure", "denied_since", "presence")

    def __init__(self) -> None:
        self.result: Optional[Dict[str, Any]] = None
        self.last_attempt = 0.0
        self.good: Optional[Dict[str, Any]] = None
        self.good_at = 0.0
        self.failure: Optional[Dict[str, Any]] = None
        self.presence: Dict[str, bool] = {}  # which local credentials existed when the fetcher was last called (booleans; see ``_default_presence``)
        self.denied_since: Optional[str] = None  # when the first poll of an unbroken run of 401/403 answers saw one (login health ``since``)


_entries: Dict[Tuple[str, str], _Entry] = {}
_key_locks: Dict[Tuple[str, str], threading.Lock] = {}
_guard = threading.Lock()


def reset() -> None:
    """Forget everything (tests)."""
    with _guard:
        _entries.clear()
        _key_locks.clear()
        _tc_attempts.clear()


def last_failure(profile: str, pid: str) -> Optional[Dict[str, Any]]:
    """``{status, detail, at}`` of the last failed read of this provider (``status`` None for a transport error), or None after a good read."""
    with _guard:
        entry = _entries.get((profile, pid))
        return dict(entry.failure) if entry is not None and entry.failure is not None else None


def teamclaude_confirmed(profile: str, hostport: str) -> bool:
    """Does Q1's cache hold a good TeamClaude read of ``hostport`` (e.g. ``127.0.0.1:3456``) for this profile, under 6 h old? A read of the cache only: no
    request, no config read. ``usage.py`` asks it before it probes an origin itself (U1)."""
    with _guard:
        entry = _entries.get((profile, "anthropic"))
        good = entry.good if entry is not None else None
        fresh = entry is not None and good is not None and 0 <= _clock() - entry.good_at < STALE_KEEP_SECONDS
        return bool(fresh and good["source"] == "teamclaude" and good["account_key"] == f"teamclaude@{hostport}")


def _appeared(before: Dict[str, bool], now: Dict[str, bool]) -> bool:
    """Is some local credential present now that was not at the last read?"""
    return any(present and not before.get(name) for name, present in now.items())


def _safe_presence(pid: str) -> Dict[str, bool]:
    try:
        found = _presence(pid)
        return {str(k): bool(v) for k, v in found.items()} if isinstance(found, dict) else {}
    except Exception:  # noqa: BLE001 - an unreadable source says nothing
        return {}


def _reusable(entry: _Entry, now: float, refresh: bool, presence: Optional[Dict[str, bool]] = None) -> bool:
    """May the last attempt be served instead of asking upstream? A clock that moved back makes the age negative: read again.
    A ``not_connected`` row may skip the floor in one case only: stock's resolvers behind a ``None`` can refresh (Claude Code's token POST, ``select()`` for
    Codex and for xAI), so the floor stands unless a local presence check (``presence``, file reads only) finds a credential that was not there at the last
    read (0.8.1, M1: SuperGrok is no exception any more)."""
    if entry.result is None:
        return False
    if entry.result["state"] == "not_connected":
        if presence is not None and _appeared(entry.presence, presence):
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
    if result["failed"] and result["status"] in (401, 403) and result["route"] != "teamclaude":
        entry.denied_since = entry.denied_since or _iso(now)
    else:
        entry.denied_since = None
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
        gone = entry.result is not None and entry.result["state"] == "not_connected"
        if not _reusable(entry, now, refresh, _safe_presence(pid) if gone else None):
            result = _safe_read(pid)
            # Only a not_connected row needs the fingerprint, and only then is a local presence read made (never on a TeamClaude route: the Anthropic
            # pool is not touched there).
            seen = _safe_presence(pid) if result["state"] == "not_connected" else {}
            now = _clock()
            with _guard:
                _settle(entry, result, now)
                entry.presence = seen
        with _guard:
            row = _row(entry, now)
            result, failure, denied_since = entry.result, dict(entry.failure) if entry.failure else None, entry.denied_since
    row["warn_used_percent"] = _warn_threshold(pid)
    row["login"] = read_login(profile, pid, result, failure, denied_since, now)  # local reads only; outside the lock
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
