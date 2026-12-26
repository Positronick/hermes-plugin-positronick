"""Quota (v0.7): the subscription numbers of Claude, SuperGrok and ChatGPT / Codex for ``GET /quota``.

Pure functions plus one cache, no FastAPI and no Hermes import at module level (Hermes loads ``dashboard/plugin_api.py`` outside a package,
and this file is loaded by path the same way ``ticket_meta.py`` is). Three readers, one per provider:

* ``read_anthropic`` (Q1b): the route decides the source. A TeamClaude loopback route (``model.provider: anthropic`` on the literal ``127.0.0.1``):
  TeamClaude's ``GET <origin>/teamclaude/quota`` (2 s per phase and 5 s in total, no key, no cookie, no redirect) ONLY; Hermes's fetcher is never called there (stock would
  send the proxy's ``cc-`` key to Anthropic, or read Claude Code's own login). Any other route: Hermes's own
  ``agent.account_usage.fetch_account_usage("anthropic", api_key=<token>)`` only, with a login Hermes ITSELF holds passed EXPLICITLY (0.8.1, M3): an env or
  ``.env`` ``sk-ant-oat`` key (``ANTHROPIC_TOKEN`` / ``CLAUDE_CODE_OAUTH_TOKEN``), an ``sk-ant-api`` ``ANTHROPIC_API_KEY``, or an ``anthropic`` OAuth pool row
  (``last_status`` None or ok, source neither ``claude_code`` nor ``env:*``). Stock never resolves a Claude credential here, so Claude Code's own login
  (``~/.claude/.credentials.json``, the Keychain) is never read, refreshed or rewritten; with no such key the row is ``not_connected`` and the fetcher is not called.
  A failed read, or a config that cannot be read, is a failed read (``stale`` after a good one).
* ``read_codex``: ``fetch_account_usage("openai-codex", api_key=<this home's own Codex token, read from the file>, base_url=<its host>, read_only=True)`` (0.9.0: never a resolver, a refresh or a pool select; a 401 is an old token, never ``relogin``), at most 5 s per request and 10 s per answer (A5b: a call not back in time, or one whose turn comes after the deadline, is ``TOO_SLOW`` and counts as attempted; the stock call runs in a worker thread that, being read only, can write nothing when left behind), and (0.9.0, A2) ``accounts``: the account read, from the snapshot's ``identity`` (id hashed), then the other pool rows ``unknown``.
* ``read_supergrok``: our own GET of ``https://cli-chat-proxy.grok.com/v1/billing?format=credits`` (fixed URL, 8 s per phase and 5 s in total for all the logins together, 64 KB cap, no redirect), once per ``xai-oauth``
  pool row (stock ``read_credential_pool``: this profile's rows, else the default profile's, read only), with THAT row's own access token (0.9.0, A2, D12). The resolver
  ``resolve_xai_http_credentials`` (``load_pool().select()``: refreshes and saves) is never called, nor ``load_pool``, ``select()``, a refresh or a save; a ``not_connected``
  row obeys the 300 s floor like the others.

Cache (per profile and provider): a good read is fresh for 5 minutes; anything else is read again after 5 minutes; no call reaches an upstream
less than 300 s after the last one, ``refresh=1`` or not; the last good numbers survive a failed read for 6 hours and are served as ``stale``.
Each account that was read well is also saved in our own database (``quota_seen``, ``_save_readings``), for ``account_state.py``; the answer never comes from there.
The reads of Claude Code logins are shared by all bots through that database too (``login_reads``, ``_SharedReads``), and those numbers do reach the answer.
Every failure becomes fixed text (the HTTP status and its standard reason phrase, or the exception's class name): an upstream body, header,
URL or exception message never reaches the answer. The status of the last failed read is kept per provider for Q2 (``last_failure``).

Every provider row also carries ``warn_used_percent`` (Q1b): the warn threshold of that provider's ``account_usage_policy()`` when its
``display_mode`` is ``persistent``, else ``null`` (also on a Hermes without ``normalize_account_usage_policy``, v0.23.6). It is read when the
answer is built and is not part of the cache.

Login health (Q2): every row's ``login`` object. Read only, never a write: no ``select()``, no refresh, no auth-store save. The route decides
the source, as for the numbers. A TeamClaude loopback route: ONLY TeamClaude's ``GET <origin>/teamclaude/status``, read inside the same call (so the same
300 s floor and the same cache entry) as ``/teamclaude/quota``; the Anthropic pool and ``get_provider_auth_state("anthropic")`` are never touched there,
and a config that cannot be read is ``unknown``. Every other row: the persisted pool rows' ``last_status``, the auth store's ``last_auth_error`` and Q1's
recorded 401/403. Those two are local file reads, made on every poll. A ``not_connected`` row is NOT local for Claude (Hermes route) and Codex: stock's resolvers behind
a ``None`` can refresh (Claude Code's token POST, ``load_pool().select()``). So inside the 300 s floor such a row re-checks only the PRESENCE of a
credential (pool rows, a stored token, a Hermes-owned env key: file reads, never a resolver, never a refresh; Claude Code's credentials file does not count)
and calls the fetcher again only when one appeared that was not there at the last read. SuperGrok's presence is a pool row with a token that is not dead (the default profile's included, A2). An upstream read never comes sooner than 300 s after the last one otherwise.

Never raises into the route: a reader that blows up is one row of ``unknown``.

0.9.0 (A1): every row also carries ``accounts`` (the D1 list, Claude only for now). TeamClaude: from the two answers it already reads.
Hermes route: one EXPLICIT-key ``fetch_account_usage`` per owned pool row (inherited rows listed and marked), never ``load_pool`` / ``select()`` / a refresh /
a write. External-process route: the provider's own usage hook by slug, once per login of this profile's list with that login's own reference (``_read_process``). An account's ``id`` is a hash or a pool row id, never an email. Each account
has its own ``login``; the provider ``login`` is ``relogin`` only when every account is dead, else ``expiring`` "1 of 2 …" (Hermes and TeamClaude routes alike; fresh verdicts only: a stale or unknown account counts as neither). An account's ``reason`` is one sentence that ends with a full stop.
A failed read keeps an account's old numbers (``stale``) but never its old login verdict. An env key is ``env:<hash>``, not a pool row, and its 401 is ``relogin``.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import importlib
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("positronick.quota")

PROVIDERS: Tuple[Tuple[str, str], ...] = (("anthropic", "Claude"), ("xai-oauth", "SuperGrok"), ("openai-codex", "ChatGPT / Codex"))
_LABELS = dict(PROVIDERS)

FRESH_SECONDS = 300.0        # a good read is served as it is for this long
MIN_INTERVAL_SECONDS = 300.0  # the shortest time between two upstream reads of one provider, refresh or not; also how long a non-good read stands (at most every 5 minutes)
STALE_KEEP_SECONDS = 6 * 3600.0

GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
GROK_PROXY_BASE = "https://cli-chat-proxy.grok.com/v1"
GROK_TIMEOUT = 8.0
GROK_MAX_BYTES = 64 * 1024
GET_TOTAL_SECONDS = 5.0  # one Grok billing or TeamClaude GET, in TOTAL (httpx's timeouts are per phase: a server that drips a byte every 3 s never trips them)
TOO_SLOW = "did not answer in time"  # the fixed text of a GET cut at GET_TOTAL_SECONDS
QUOTA_TOTAL_SECONDS = 10.0  # ONE deadline for the whole /quota answer, shared by every reader; the app's read limit is 15 s, so 5 s are left for local work and the network
# What pi-supergrok-usage sends; used only when this Hermes has no xai_grok_proxy_headers_for (before 1.0.3).
GROK_FALLBACK_HEADERS = {"x-grok-client-mode": "cli", "x-grok-client-version": "1.0.4"}
TEAMCLAUDE_TIMEOUT = 2.0
TEAMCLAUDE_MAX_BYTES = 256 * 1024
TEAMCLAUDE_STATUS_MAX_BYTES = 1024 * 1024  # /teamclaude/status also lists sessions and a fleet timeline: 14 KB for two accounts today

PROCESS_READS_PER_ANSWER = 4  # each read of an external-process login starts a program on the server
PROCESS_OUT_KEEP_SECONDS = 900.0  # how old the numbers beside a "Usage limit" window may be (the app calls numbers older than 15 minutes stale)
MAX_ACCOUNTS = 16           # D1: at most 16 accounts per provider row
WHY_RENEWS = "Not read: its sign-in renews when Hermes next uses it"  # D4: a 401 on one pool row is not a dead login
_EMAIL_RE = re.compile(r"[^\s@]{1,64}@[^\s@]{1,190}")  # D3: a full match, and at most 254 characters
_ROW_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_TIER_RE = re.compile(r"(?:default_)?claude_(max|pro|team|enterprise)(?:_(\d+x))?")
COOLDOWN_SECONDS = 3600.0   # how long a set-aside row without a return time is out when Hermes's own rule cannot be asked (``_out_until``)
CLAIM_WAIT_MS = 1000        # the same wait when a read of a login is claimed, or its result saved for the other bots; after one failure the answer goes on without our database
READ_LASTS_SECONDS = 15.0   # a claimed read that is not back after this long never will be (a read is cut at GET_TOTAL_SECONDS): its process is gone
SAVE_WAIT_MS = 500          # SQLite's wait for our database when a reading is saved. The answer waits too, and on a Mac SQLite's short sleeps can take over twice this

LOGIN_UNKNOWN = {"state": "unknown", "since": None, "code": None, "why": None, "expires_at": None, "command": None}
EXPIRING_WITHIN_SECONDS = 72 * 3600.0
# The fixed ``why`` texts of ``login``. Nothing an upstream said reaches a ``login`` field, except a ``code`` that is a short snake_case word and a
# TeamClaude remedy that matches ``_REMEDY_RE``.
WHY_DEAD = "Sign-in was revoked or expired"
WHY_REFUSED = "Refresh was refused"
WHY_TEAMCLAUDE = "TeamClaude: account needs a new login"
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{1,39}")  # Hermes's and TeamClaude's codes look like this; a token or free text does not, and is dropped
_REMEDY_RE = re.compile(r"teamclaude [a-z -]+")  # used with fullmatch (a trailing newline does not slip through)
_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
TEAMCLAUDE_DEFAULT_REMEDY = "teamclaude login"

# Hermes labels (agent/account_usage.py v0.23.6 :693-694 for Anthropic, :415 for Codex) -> our wire ids.
_HERMES_IDS = {
    "anthropic": {"Current session": "five_hour", "Current week": "week", "Opus week": "opus_week", "Sonnet week": "sonnet_week",
                  "Fable week": "fable_week"},  # 0.9.0 (D11): an external-process route reports "Fable week"
    "openai-codex": {"Session": "session", "Weekly": "week"},
}
_WINDOW_LABELS = {"five_hour": "5 hours", "session": "Session", "week": "Week", "opus_week": "Opus week", "sonnet_week": "Sonnet week",
                  "fable_week": "Fable week",
                  "limit": "Usage limit"}  # a login Hermes set aside for a usage limit: 100 % until the time Hermes stored
# TeamClaude aggregate keys, in the order the answer lists them.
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


def _default_usage_fetcher(provider: str, on_error: Callable[[BaseException], None], api_key: Optional[str] = None, base_url: Optional[str] = None,
                           read_only: bool = False) -> Any:
    """Stock ``agent.account_usage.fetch_account_usage`` (v0.23.6 :686-730): a snapshot, or None (no login, or it failed: ``on_error`` got it).
    With ``api_key`` the credential is passed EXPLICITLY (0.8.1, M3): stock then neither resolves a credential (no Claude Code file, no Keychain) nor
    refreshes one nor touches the pool (``_fetch_anthropic_account_usage``: ``explicit`` skips ``resolve_anthropic_token`` and the 401 refresh path;
    Codex: ``_resolve_codex_usage_credentials`` returns an explicit key as it is, v1.0.6 account_usage.py :368-370).
    ``read_only=True`` (0.9.0, Codex) makes a 401 an error that is reported, never repaired by a forced refresh (v1.0.6 :519-521, v0.23.6 :360-362).
    ``base_url`` is the host the key belongs to (a gateway key must not go to chatgpt.com).
    A stock whose ``fetch_account_usage`` cannot take ``api_key``, or ``base_url`` when one is asked, or ``read_only`` when it is asked, is not called at
    all (it would resolve, refresh or send the key somewhere else)."""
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
    if base_url:
        if "base_url" not in params:
            raise ImportError("this Hermes cannot fetch usage from a given host")
        kwargs["base_url"] = base_url
    if read_only:
        if "read_only" not in params:
            raise ImportError("this Hermes cannot fetch usage without refreshing")
        kwargs["read_only"] = True
    return fetch_account_usage(provider, **kwargs)


def _default_xai_headers() -> Dict[str, str]:
    """Hermes's own Grok Build headers for the proxy host when this Hermes has them (>= 1.0.3), else the pi pair."""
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
    error = getattr(cfg, "read_error", None)
    if error is not None:
        raise RuntimeError("config unreadable") from (error if isinstance(error, BaseException) else None)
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


def _default_process_route(cfg: Any) -> Optional[Tuple[str, str, bool]]:
    """``(slug, display name, is_main)`` of the first Claude route that runs through an external process (D11), or None: ``model.provider``,
    then the providers of ``fallback_model`` (a dict or a chain list). Decided by the registered ``auth_type == "external_process"`` and a ``claude-`` slug,
    never by a ``process://`` URL (stock keys every such rule on ``auth_type``: v1.0.3 hermes_cli/auth_plugin_providers.py :327-330)."""
    from hermes_cli.auth_plugin_providers import registry_lookup

    model = cfg.get("model") if isinstance(cfg, dict) else None
    chain = cfg.get("fallback_model") if isinstance(cfg, dict) else None
    chain = [chain] if isinstance(chain, dict) else chain if isinstance(chain, list) else []
    candidates = [(model.get("provider") if isinstance(model, dict) else None, True)] + [(e.get("provider"), False) for e in chain[:8] if isinstance(e, dict)]
    for raw, is_main in candidates:
        slug = str(raw or "").strip().lower()
        if not slug.startswith("claude-") or not _SLUG_RE.fullmatch(slug):
            continue
        if getattr(registry_lookup(slug), "auth_type", "") != "external_process":
            continue
        display = slug
        try:
            from providers import get_provider_profile

            display = str(getattr(get_provider_profile(slug), "display_name", "") or slug).strip() or slug
        except Exception:  # noqa: BLE001 - the slug is a name too
            pass
        return slug, display[:60], is_main
    return None


def _default_pool_entries(pid: str) -> Any:
    """The persisted credential-pool rows of ``pid`` (dicts with ``last_status``, ``last_status_at``, ``last_error_reason``), read from auth.json by stock
    ``hermes_cli.auth.read_credential_pool`` (v0.23.6 :936, v1.0.3 :931: this profile's rows, else the default profile's, read only, :945-949). NOT ``load_pool(pid).entries()``: ``load_pool`` seeds from singletons and the
    environment and calls ``pool._persist()`` when that changed anything (v0.23.6 credential_pool.py :2803-2870), and that is a write."""
    from hermes_cli.auth import read_credential_pool

    return read_credential_pool(pid)


def _process_rows(slug: str) -> List[Any]:
    """This profile's OWN login rows of an external-process provider, by the same read-only reader. Stock never lends the default profile's rows of such a
    provider to a named one (v1.0.8 hermes_cli/auth.py :942-946 with auth_plugin_providers.py :327-330, v0.23.6 auth.py :956-960). A Hermes without that rule
    (``pool_is_per_profile``) has no such lists, and one that cannot be read says nothing: ``[]`` for both."""
    try:
        from hermes_cli.auth_plugin_providers import pool_is_per_profile  # noqa: F401 - its presence is the question

        rows = _pool_entries(slug)
    except Exception:  # noqa: BLE001
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, (list, tuple)) else []


def _default_auth_state(pid: str) -> Any:
    """Stock ``hermes_cli.auth.get_provider_auth_state`` (v0.23.6 :1189, v1.0.3 :1178): the persisted state of ``pid`` (``last_auth_error`` lives in it), a read."""
    from hermes_cli.auth import get_provider_auth_state

    return get_provider_auth_state(pid)


_clock: Callable[[], float] = _default_clock
_client_factory: Callable[[], httpx.Client] = _default_client_factory
_usage_fetcher: Callable[[str, Callable[[BaseException], None]], Any] = _default_usage_fetcher
_xai_headers: Callable[[], Dict[str, str]] = _default_xai_headers
_read_config: Callable[[], Any] = _default_read_config
_warn_percent: Callable[[str], Optional[float]] = _default_warn_percent
_pool_entries: Callable[[str], Any] = _default_pool_entries
_process_route: Callable[[Any], Optional[Tuple[str, str, bool]]] = _default_process_route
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


def _epoch(value: Any) -> Optional[float]:
    """An epoch (seconds) or an ISO-8601 string as epoch seconds, else None."""
    number = _number(value)
    if number is not None:
        return number if number > 0 else None
    stamp = _parse_time(value)
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else None


def _pool_epoch(value: Any) -> Optional[float]:
    """``_epoch`` for a Codex pool row's cooldown, with stock's ms rule: a number above 1e12 is epoch MILLISECONDS (stock ``_parse_absolute_timestamp``,
    agent/credential_pool_timestamps.py:9-24; v0.23.6, 1.0.4 and 1.0.6 have it, #103349). Copied, not imported, so an older Hermes keeps working.
    Only the Codex cooldown uses it: A1's ``reset_at`` / ``status_at`` keep ``_epoch`` as it was."""
    stamp = _epoch(value)
    return stamp / 1000.0 if stamp is not None and stamp > 1_000_000_000_000 else stamp


def _default_claude_accounts() -> List[Dict[str, Any]]:
    """The HERMES-OWNED Claude logins, in the order stock serves them (0.9.0, A1): a Hermes-owned env or ``.env`` key first, then the ``anthropic`` pool
    rows by ``priority``, the dead ones included (their state is the point). A row is owned when it is ``auth_type: oauth`` and its ``source`` is neither
    ``claude_code`` (Claude Code's file, borrowed) nor ``env:*``. The rows come from stock ``read_credential_pool`` (v1.0.3 hermes_cli/auth.py :931-948, a read
    of this home's ``auth.json`` with the default profile's as a read-only fallback, ``_load_global_auth_store`` :506): NEVER ``load_pool`` / ``select()``,
    which seed, refresh and save. ``inherited`` is True for rows that this home's own ``auth.json`` does not hold. Each dict carries the access token for ONE
    fetch: the caller reads it into a local and drops it, it is never stored or answered."""
    out: List[Dict[str, Any]] = []
    env = _claude_env_token()
    if env:
        out.append({"key": "@env", "env": True, "label": "Environment key", "token": env, "status": None, "status_at": None, "status_reason": None, "reset_at": None,
                    "inherited": False, "dead": False, "rid": None})
    rows = _pool_entries("anthropic")
    own = _own_auth_store().get("credential_pool")
    own = own.get("anthropic") if isinstance(own, dict) else None
    inherited = not (isinstance(own, list) and own)
    found = []
    for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
        source = str(_field(row, "source") or "").strip().lower()
        if str(_field(row, "auth_type") or "").strip().lower() != "oauth" or source == "claude_code" or source.startswith("env:"):
            continue
        priority = _number(_field(row, "priority"))
        found.append((priority if priority is not None else float(index), index, row))
    for _priority, index, row in sorted(found, key=lambda item: item[:2]):
        rid = str(_field(row, "id") or "").strip()
        status = _field(row, "last_status")
        status = str(status).strip().lower() if status is not None else None
        out.append({"key": rid if _ROW_ID_RE.fullmatch(rid) else hashlib.sha256(f"row{index}".encode()).hexdigest()[:8],
                    "label": _field(row, "label"), "token": str(_field(row, "access_token") or "").strip(), "status": status,
                    "status_at": _field(row, "last_status_at"), "status_reason": _field(row, "last_error_reason"),
                    "reset_at": _field(row, "last_error_reset_at"), "inherited": inherited, "dead": status == "dead", **_mark_fields(row, rows)})
    if env:  # Hermes lists the same key as a row that holds only its fingerprint
        print_ = "sha256:" + hashlib.sha256(env.encode("utf-8")).hexdigest()[:16]
        out[0]["rid"] = next((_field(row, "id") for row in (rows if isinstance(rows, (list, tuple)) else ()) if _field(row, "secret_fingerprint") == print_), None)
    return out


def _default_claude_owned() -> Dict[str, bool]:
    """Which HERMES-OWNED Claude credentials exist (booleans only; the Q2 presence fingerprint). Files and environment only. A dead row is not usable."""
    rows = _default_claude_accounts()
    return {"pool": any(r["token"] and not r["dead"] for r in rows if not r.get("env")), "env": any(r.get("env") for r in rows)}


def _jwt_claims(token: Any) -> Dict[str, Any]:
    """The claims of a JWT, decoded by this plugin's own stdlib code (0.9.0, D3): DISPLAY ONLY, no signature check, never a decision about validity. ``{}`` for
    anything that is not a three-part token with a JSON object payload (an opaque token, a blank, an oversized string)."""
    if not isinstance(token, str) or len(token) > 16384 or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode((payload + "=" * (-len(payload) % 4)).encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _default_xai_accounts() -> List[Dict[str, Any]]:
    """The SuperGrok logins this profile would use, in the order stock serves them (0.9.0, A2, D12): the ``xai-oauth`` pool rows from stock
    ``read_credential_pool("xai-oauth")``, which gives THIS profile's rows, else the DEFAULT profile's (v1.0.3 hermes_cli/auth.py :945-949, a read-only fallback:
    ``_load_global_auth_store`` :508; the desktop payload's :928-946 is the same, `_load_global_auth_store` :508), dead ones included. ``inherited`` is True when this home's own ``auth.json``
    holds none. A login held ONLY as this home's own provider state (``providers.xai-oauth.tokens.access_token``, no pool row) is one more account, first,
    ``inherited`` False (0.8.1's reading kept); never the root's state token. A row is a subscription login when it is ``auth_type: oauth``. Each dict carries that row's access token and the ``id_token`` candidates (the row's
    own, then ``providers.xai-oauth.tokens.id_token`` from the same read-only fallback) for ONE read: the caller keeps them in locals and drops them, they are
    never stored or answered. NEVER ``resolve_xai_http_credentials`` / ``load_pool`` / ``select()`` / a refresh / a save: the resolver runs
    ``load_pool("xai-oauth").select()`` (desktop payload hermes_cli/auth_xai.py :790-792), which refreshes a row and writes the auth store, the ROOT's included
    for an inherited row."""
    out: List[Dict[str, Any]] = []
    rows = _pool_entries("xai-oauth")
    own = _own_auth_store().get("credential_pool")
    own = own.get("xai-oauth") if isinstance(own, dict) else None
    inherited = not (isinstance(own, list) and own)
    state_id = None
    try:
        state = _auth_state("xai-oauth")
        tokens = state.get("tokens") if isinstance(state, dict) else None
        state_id = tokens.get("id_token") if isinstance(tokens, dict) else None
    except Exception:  # noqa: BLE001 - an email is a decoration
        state_id = None
    found = []
    for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
        if str(_field(row, "auth_type") or "").strip().lower() != "oauth":
            continue  # an API-key row is the pay-per-token API: no subscription pool
        priority = _number(_field(row, "priority"))
        found.append((priority if priority is not None else float(index), index, row))
    for _priority, index, row in sorted(found, key=lambda item: item[:2]):
        rid = str(_field(row, "id") or "").strip()
        status = _field(row, "last_status")
        status = str(status).strip().lower() if status is not None else None
        token = str(_field(row, "access_token") or "").strip()
        sub = _jwt_claims(token).get("sub")
        sub = sub.strip() if isinstance(sub, str) and 0 < len(sub.strip()) <= 200 else None
        email = None
        for candidate in (_field(row, "id_token"), state_id) if sub else ():  # D3: an id_token's email counts only when its ``sub`` is this row's
            claims = _jwt_claims(candidate)
            if claims.get("sub") == sub and _account_email(claims.get("email")):
                email = _account_email(claims.get("email"))
                break
        out.append({"key": rid if _ROW_ID_RE.fullmatch(rid) else hashlib.sha256(f"row{index}".encode()).hexdigest()[:8],
                    "label": _field(row, "label"), "token": token, "sub": sub, "email": email,
                    "status": status, "status_at": _field(row, "last_status_at"), "status_reason": _field(row, "last_error_reason"),
                    "reset_at": _field(row, "last_error_reset_at"), "inherited": inherited, "dead": status == "dead", **_mark_fields(row, rows)})
    # Kept from 0.8.1: a login stored ONLY as this home's own provider state, ``providers.xai-oauth.tokens.access_token`` of its OWN auth.json (never the
    # root's: stock's fallback is not this bot's login), is one more account, ``inherited: False``. A pool row wins: the state token is skipped when a listed
    # row holds the same token or the same ``sub`` (stock mirrors the singleton into the pool), so one login is never listed twice. Its token is read
    # from the file here and passed to the billing GET like any row's: no resolver, no refresh, no write.
    own_state = _own_auth_store().get("providers")
    own_state = own_state.get("xai-oauth") if isinstance(own_state, dict) else None
    own_tokens = own_state.get("tokens") if isinstance(own_state, dict) else None
    own_tokens = own_tokens if isinstance(own_tokens, dict) else {}
    state_token = own_tokens.get("access_token")
    state_token = state_token.strip() if isinstance(state_token, str) else ""
    if state_token and inherited:  # own pool rows win: with them listed, the state token is never added (stock mirrors it there)
        sub = _jwt_claims(state_token).get("sub")
        sub = sub.strip() if isinstance(sub, str) and 0 < len(sub.strip()) <= 200 else None
        if not any(r["token"] == state_token or (sub and r["sub"] == sub) for r in out):
            email = None
            if sub:  # D3: the state's own id_token, only when its ``sub`` is this login's
                claims = _jwt_claims(own_tokens.get("id_token"))
                email = _account_email(claims.get("email")) if claims.get("sub") == sub else None
            out.insert(0, {"key": "@state", "label": None, "token": state_token, "sub": sub, "email": email, "status": None, "status_at": None,
                        "status_reason": None, "reset_at": None, "inherited": False, "dead": False})
    return out


def _codex_principal(token: Any) -> Optional[str]:
    """``<chatgpt_account_id>:<user id>`` of a Codex access token (the part after ``codex:`` of stock's snapshot identity, v1.0.3 agent/credential_pool.py
    :331-346: ``chatgpt_user_id``, else ``sub``), or None. Decoded for display only; it is hashed before it leaves (D1), never sent."""
    claims = _jwt_claims(token)
    auth = claims.get("https://api.openai.com/auth")
    account = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    user = auth.get("chatgpt_user_id") if isinstance(auth, dict) else None
    subject = user if isinstance(user, str) and user.strip() else claims.get("sub")
    if isinstance(account, str) and account.strip() and isinstance(subject, str) and subject.strip():
        return f"{account.strip()}:{subject.strip()}"
    return None


def _default_codex_accounts() -> List[Dict[str, Any]]:
    """The Codex logins Hermes holds (0.9.0, A2): the ``openai-codex`` pool rows from stock ``read_credential_pool`` (this profile's, else the default
    profile's, read only), by ``priority``, dead ones included, then the singleton login when its principal is none of theirs. Each dict carries NO token: the
    token is decoded in a local here (its principal and its ``https://api.openai.com/profile`` email claim, D3) and dropped. NEVER ``load_pool`` / ``select()`` /
    a refresh / a save."""
    out: List[Dict[str, Any]] = []
    rows = _pool_entries("openai-codex")
    own = _own_auth_store().get("credential_pool")
    own = own.get("openai-codex") if isinstance(own, dict) else None
    inherited = not (isinstance(own, list) and own)
    found = []
    for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
        if str(_field(row, "auth_type") or "").strip().lower() != "oauth":
            continue
        priority = _number(_field(row, "priority"))
        found.append((priority if priority is not None else float(index), index, row))

    def entry(key: str, label: Any, token: Any, status: Any, status_at: Any, status_reason: Any, is_inherited: bool) -> Dict[str, Any]:
        profile = _jwt_claims(token).get("https://api.openai.com/profile")
        status = str(status).strip().lower() if status is not None else None
        return {"key": key, "label": label, "principal": _codex_principal(token), "email": _account_email(profile.get("email")) if isinstance(profile, dict) else None,
                "status": status, "status_at": status_at, "status_reason": status_reason, "inherited": is_inherited, "dead": status == "dead"}

    for _priority, index, row in sorted(found, key=lambda item: item[:2]):
        rid = str(_field(row, "id") or "").strip()
        out.append(entry(rid if _ROW_ID_RE.fullmatch(rid) else hashlib.sha256(f"row{index}".encode()).hexdigest()[:8], _field(row, "label"),
                         _field(row, "access_token"), _field(row, "last_status"), _field(row, "last_status_at"), _field(row, "last_error_reason"), inherited))
        out[-1]["rid"] = _field(row, "id")
    try:
        state = _auth_state("openai-codex")
        tokens = state.get("tokens") if isinstance(state, dict) else None
        single = entry("singleton", None, tokens.get("access_token") if isinstance(tokens, dict) else None, None, None, None, False)
        if single["principal"] and all(r["principal"] != single["principal"] for r in out):
            out.append(single)
    except Exception:  # noqa: BLE001 - the singleton is an addition
        pass
    return out


_claude_accounts: Callable[[], List[Dict[str, Any]]] = _default_claude_accounts
_claude_owned: Callable[[], Dict[str, bool]] = _default_claude_owned
_xai_accounts: Callable[[], List[Dict[str, Any]]] = _default_xai_accounts
_codex_accounts: Callable[[], List[Dict[str, Any]]] = _default_codex_accounts


def _codex_route_base(row_base: Any) -> Optional[str]:
    """The host a Codex credential belongs to, by stock's own rule for a pool row (``hermes_cli.auth_codex._codex_pool_route_base_url``, v0.23.6 :93-111,
    v1.0.6 :108-126: ``HERMES_CODEX_BASE_URL``, else ``model.base_url`` while the row still carries the canonical URL, else the row's own URL): a gateway key
    must not go to chatgpt.com (upstream #121486). That helper only READS (``load_config_readonly``, ``get_secret_str``, a pure URL rule), so it is called as it is,
    when this Hermes has it. A Hermes without it: the row's own URL, else None (stock's default host)."""
    base = row_base.strip() if isinstance(row_base, str) and row_base.strip() else None
    try:
        from hermes_cli.auth_codex import _codex_pool_route_base_url

        routed = _codex_pool_route_base_url(base or "")
        return routed.strip() if isinstance(routed, str) and routed.strip() else base
    except Exception:  # noqa: BLE001 - no such helper (an older Hermes), or it could not read the config: the row's own URL
        return base


def _default_codex_credential() -> Optional[Dict[str, Any]]:
    """The ONE Codex login that ``/quota`` reads numbers for (0.9.0, D12): ``{"token", "base_url", "principal"}``, read from the files, or None when this home
    holds no Codex token at all, or ``{"token": None, "why": <fixed text>}`` when it holds logins but none can be read now (all dead or cooling down). The token goes
    to stock's ``fetch_account_usage(api_key=..., read_only=True)`` and nowhere else. Order = the one stock's resolver takes for one login (v1.0.6
    ``resolve_codex_runtime_credentials`` hermes_cli/auth_codex.py :643-790): the singleton ``providers.openai-codex.tokens`` (access AND refresh token present, as
    ``_read_codex_tokens`` demands :146-165) from stock's profile-first read (this home's own ``auth.json``, else the default profile's, read only), else the
    pool rows ``oauth``, not dead and not in a cooldown that has not ended (``_pool_codex_credential`` :1180-1208), in A2's ``priority`` order. NEVER
    ``resolve_codex_runtime_credentials`` (it refreshes an expiring token and writes it back), ``load_pool`` / ``select()``, a refresh or a save: an expired token
    is read as it is and answers 401."""

    def text(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    def singleton(state: Any) -> Optional[str]:
        tokens = state.get("tokens") if isinstance(state, dict) else None
        if isinstance(tokens, dict) and text(tokens.get("access_token")) and text(tokens.get("refresh_token")):
            return text(tokens.get("access_token"))
        return None

    own = _own_auth_store().get("providers")
    token = singleton(own.get("openai-codex") if isinstance(own, dict) else None)
    if token is None:
        try:
            token = singleton(_auth_state("openai-codex"))
        except Exception:  # noqa: BLE001 - the singleton is one source of two
            token = None
    if token is not None:
        return {"token": token, "base_url": _codex_route_base(None), "principal": _codex_principal(token)}
    now = _clock()
    rows = _pool_entries("openai-codex")
    found = []
    for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
        if str(_field(row, "auth_type") or "").strip().lower() != "oauth" or not text(_field(row, "access_token")):
            continue
        priority = _number(_field(row, "priority"))
        found.append((priority if priority is not None else float(index), index, row))
    if not found:
        return None
    for _priority, _index, row in sorted(found, key=lambda item: item[:2]):
        reset = _pool_epoch(_field(row, "last_error_reset_at"))
        if str(_field(row, "last_status") or "").strip().lower() == "dead" or (reset is not None and reset > now):
            continue
        token = text(_field(row, "access_token"))
        return {"token": token, "base_url": _codex_route_base(_field(row, "base_url")), "principal": _codex_principal(token)}
    return {"token": None, "why": "no sign-in can be read now"}


_codex_credential: Callable[[], Optional[Dict[str, Any]]] = _default_codex_credential


def _default_presence(pid: str) -> Dict[str, bool]:
    """Which local credentials exist for ``pid`` (booleans only; no value is read into the answer). Every source is a file or the environment: NEVER a
    stock resolver (those refresh) and never the fetcher. Used only to decide whether a ``not_connected`` row may skip the 300 s floor. Claude: only a
    HERMES-OWNED credential counts (Claude Code's own file does not). SuperGrok: a pool row with a token and not dead, the default profile's included (D12)."""
    if pid == "xai-oauth":
        return {"pool": any(r.get("token") and not r.get("dead") for r in _xai_accounts() if isinstance(r, dict))}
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
            detail: Optional[str] = None, route: Optional[str] = None, tc_accounts: Optional[List[Dict[str, Any]]] = None,
            accounts: Optional[List[Dict[str, Any]]] = None, process_route: Optional[str] = None) -> Dict[str, Any]:
    # Claude only: ``route`` is where its login health comes from. "hermes" (the pool rows and the auth store), "teamclaude" (``tc_accounts``, read from
    # /teamclaude/status inside the same call as the numbers; None when that read failed) or "unreadable" (the config could not be read). Anything else,
    # including a reader that blew up before it knew the route, is ``unknown``: no source is asked.
    return {"id": pid, "state": state, "connected": connected, "source": source, "account_key": account_key, "plan": plan,
            "windows": windows or [], "reason": reason, "failed": failed, "status": status, "detail": detail, "as_of": None,
            "route": route, "tc_accounts": tc_accounts, "accounts": accounts or [], "process_route": process_route, "has_env": False,
            "per_login": False,  # True: ``state``, ``windows`` and ``as_of`` already are one account's own, old numbers included (``_process_row``)
            "look_again": False}  # True: the next poll reads again whatever the age of this answer (``_reusable``)


def _not_connected(pid: str) -> Dict[str, Any]:
    return _result(pid, "not_connected", connected=False)


def _failed(pid: str, exc: BaseException, *, connected: bool = True) -> Dict[str, Any]:
    status, detail = describe(exc)
    return _result(pid, "unknown", connected=connected, failed=True, status=status, detail=detail,
                   reason=f"{_LABELS[pid]} usage not readable: {detail}")


def _fetch_body(factory: Callable[[], httpx.Client], url: str, headers: Dict[str, str], timeout: float, cap: int, deadline: float) -> bytearray:
    """The body (at most ``cap`` bytes) of one GET, no redirect. Runs in ``_get_json``'s worker thread and returns its result to nobody but that call's own ``box``."""
    body = bytearray()
    with factory() as client:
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
                if time.monotonic() > deadline:
                    raise _Unreadable(TOO_SLOW)
    return body


def _get_json(url: str, headers: Dict[str, str], timeout: float, cap: int, deadline: Optional[float] = None) -> Any:
    """One GET, no redirects, a size cap, JSON only (NaN and Infinity refused), in ``GET_TOTAL_SECONDS`` in TOTAL. Raises _Unreadable with fixed text.

    ``deadline`` (a ``time.monotonic()`` value) is the whole answer's (``build_answer``): this request waits ``min(GET_TOTAL_SECONDS, deadline - now)``. Omitted, it gets
    ``GET_TOTAL_SECONDS``. A deadline already passed raises TOO_SLOW without any request.

    ``timeout`` is httpx's, which is per phase: a server that sends a byte every few seconds never trips it. So the request runs in a worker thread that the caller
    waits for at most ``GET_TOTAL_SECONDS``, and the body loop checks the same monotonic deadline per chunk. A thread left behind stops at its next chunk or at httpx's
    per-phase timeout; it writes only into its own local ``box``, which nobody reads after the deadline, so it can change no cache and no answer."""
    own = time.monotonic() + GET_TOTAL_SECONDS
    deadline = own if deadline is None else min(own, deadline)
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Unreadable(TOO_SLOW)
    done = threading.Event()
    box: Dict[str, Any] = {}
    factory = _client_factory  # read here, in the caller: a thread left behind never looks at a seam that was changed later

    def work() -> None:
        try:
            box["body"] = _fetch_body(factory, url, headers, timeout, cap, deadline)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller, which turns it into fixed text
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=work, name="positronick-quota-get", daemon=True).start()
    if not done.wait(left):
        raise _Unreadable(TOO_SLOW)
    if "error" in box:
        raise box["error"]
    body = box["body"]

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


def _teamclaude_windows(aggregate: Dict[str, Any], reset_key: str = "nextResetAt") -> List[Dict[str, Any]]:
    windows = []
    for key, wid, scope in _TEAMCLAUDE_BUCKETS:
        bucket = aggregate.get(key)
        used = _number(bucket.get("utilization")) if isinstance(bucket, dict) else None
        if used is not None:  # a null bucket (fiveHour: null) is skipped
            windows.append(_window(wid, used * 100.0, _ms_to_iso(bucket.get(reset_key)), scope))
    return windows


def _teamclaude_origin() -> Optional[Tuple[str, str]]:
    """``(origin, hostport)`` when this profile's Anthropic route is a TeamClaude loopback, None when it provably is not (no ``model`` section, another
    provider, another host). RAISES when the config cannot be read: the route cannot be told, and ``read_anthropic`` must not guess it is not TeamClaude."""
    return _origin_of(_read_config())


def _origin_of(cfg: Any) -> Optional[Tuple[str, str]]:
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
        name = item.get("name")
        tier = item.get("tier") if isinstance(item.get("tier"), dict) else {}
        accounts.append({
            "name": name if isinstance(name, str) and 0 < len(name) <= 254 else None,
            "dead": dead,
            "code": code or ("subscription_lost" if dead and lost else None),
            "remedy": _vetted_remedy(reason.get("remedy")) if dead else None,
            "since_ms": _number(item.get("lastRefreshAt")) if dead else None,
            "expires_ms": _number(item.get("refreshTokenExpiresAt")),
        })
    return accounts


def _tc_current(payload: Any) -> Optional[str]:
    """``currentAccounts.anthropic`` of a status answer (the account new requests go to), or None."""
    current = payload.get("currentAccounts") if isinstance(payload, dict) else None
    name = current.get("anthropic") if isinstance(current, dict) else None
    return name if isinstance(name, str) and 0 < len(name) <= 254 else None


def _read_teamclaude_status(origin: str, deadline: Optional[float] = None) -> Optional[Tuple[List[Dict[str, Any]], Optional[str]]]:
    """Login health's one extra upstream read: TeamClaude's ``GET <origin>/teamclaude/status`` (same origin, 2 s, no key, no redirect). None when it cannot be
    read; login health then says ``unknown`` and nothing of the failure is kept."""
    try:
        payload = _get_json(origin + "/teamclaude/status", {"Accept": "application/json"}, TEAMCLAUDE_TIMEOUT, TEAMCLAUDE_STATUS_MAX_BYTES, deadline=deadline)
        return _tc_accounts(payload), _tc_current(payload)
    except Exception:  # noqa: BLE001 - nothing of the failure is used
        return None


def _account_email(value: Any) -> Optional[str]:
    """D3: ``value`` when it is, as a whole, an email address (at most 254 characters), else None. Nothing is looked up."""
    if isinstance(value, str) and len(value) <= 254 and _EMAIL_RE.fullmatch(value):
        return value
    return None


def _tier_plan(value: Any) -> Optional[str]:
    """``default_claude_max_20x`` -> ``Max 20x``; anything else None."""
    found = _TIER_RE.fullmatch(value.strip().lower()) if isinstance(value, str) else None
    return None if found is None else f"{found.group(1).capitalize()}{' ' + found.group(2) if found.group(2) else ''}"


def _hash_id(prefix: str, text: str) -> str:
    return f"{prefix}:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"


def _account(aid: str, *, email: Optional[str] = None, label: Optional[str] = None, active: bool = False, plan: Optional[str] = None,
             state: str = "unknown", windows: Optional[List[Dict[str, Any]]] = None, as_of: Optional[str] = None, reason: Optional[str] = None,
             inherited: bool = False, src: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One D1 account entry. ``src`` is private (what its login is computed from, at answer time); ``_finish_accounts`` removes it."""
    return {"id": aid, "email": email, "label": label[:60] if isinstance(label, str) and label.strip() else None, "active": active, "plan": plan,
            "state": state, "windows": windows or [], "as_of": as_of, "reason": reason, "inherited": inherited, "login": dict(LOGIN_UNKNOWN), "_src": src or {}}


def _tc_account_login(src: Dict[str, Any], now: float) -> Dict[str, Any]:
    if src.get("dead"):
        return _login("relogin", since=_ms_to_iso(src.get("since_ms")), code=src.get("code"), why=WHY_TEAMCLAUDE, command=src.get("remedy") or TEAMCLAUDE_DEFAULT_REMEDY)
    expires = src.get("expires_ms")
    if expires is not None and expires > 0 and expires / 1000.0 - now <= EXPIRING_WITHIN_SECONDS:
        stamp = _ms_to_iso(expires)
        if stamp is not None:
            verb = "expires" if expires / 1000.0 > now else "expired"
            return _login("expiring", why=f"Login {verb} {stamp[:10]} {stamp[11:16]} UTC", expires_at=stamp, command=TEAMCLAUDE_DEFAULT_REMEDY)
    return _login("ok") if src.get("known") else _login()


def _teamclaude_account_entries(hostport: str, quota_accounts: Any, status: Optional[Tuple[List[Dict[str, Any]], Optional[str]]], as_of_pending: bool = True) -> List[Dict[str, Any]]:
    """D1 entries from ``/teamclaude/quota`` ``accounts[].buckets`` (``resetAt``) matched by ``name`` with ``/teamclaude/status`` (email, dead, current).
    An account the status answer does not list is not Claude's (a Codex account) when the status answer was read; with no status answer every enabled quota
    account is listed and none is ``active``. No extra request: both answers were read by ``_read_teamclaude`` already."""
    if not isinstance(quota_accounts, list):
        return []
    by_name = {a["name"]: a for a in status[0] if a.get("name")} if status is not None else {}
    current = status[1] if status is not None else None
    out: List[Dict[str, Any]] = []
    for item in quota_accounts[:64]:
        if not isinstance(item, dict) or item.get("disabled") is True:
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 254:
            continue
        src = by_name.get(name)
        if status is not None and src is None:
            continue
        email = _account_email(name)
        org = None
        if email is None:  # "email (Org)": TeamClaude's name when one person is in several orgs
            head, sep, tail = name.partition(" (")
            email = _account_email(head) if sep else None
            org = tail.rstrip(")") if email and "@" not in tail else None
        label = org if email else name  # a name that is no email is the source's own name
        buckets = item.get("buckets") if isinstance(item.get("buckets"), dict) else {}
        windows = _teamclaude_windows(buckets, "resetAt")
        tier = item.get("tier") if isinstance(item.get("tier"), dict) else {}
        dead = bool(src and src.get("dead"))
        state, reason = ("ok", None) if windows and not dead else ("unknown", WHY_TEAMCLAUDE if dead else "No usage windows yet")
        out.append(_account(_hash_id("tc", hostport + "\n" + name), email=email, label=label, active=bool(current and name == current), plan=_tier_plan(tier.get("rateLimitTier")),
                            state=state, windows=windows if not dead else [], reason=reason, src=dict(src or {}, known=src is not None, name=name)))
    out.sort(key=lambda a: not a["active"])
    return out[:MAX_ACCOUNTS]


def _read_teamclaude(origin: str, hostport: str, deadline: Optional[float] = None) -> Dict[str, Any]:
    """The TeamClaude result for a loopback route (asked after Hermes, see ``read_anthropic``). A read that fails is a FAILED read: the stale rule
    keeps the last good numbers. The login-health read (``/teamclaude/status``) belongs to this same call: one poll is one read of TeamClaude for the cache's
    floor, and it is made whether or not the numbers could be read (a dead login is when the numbers fail). The origin's attempt stamp is shared with ``/usage``
    (``claim_teamclaude_attempt``): when ``/usage`` asked this origin less than 300 s ago, no request is made here and the read is a failed one."""
    claimed, _last = claim_teamclaude_attempt(origin)
    if not claimed:
        result = _failed("anthropic", _Unreadable("TeamClaude was asked a moment ago"))
        result["route"], result["tc_accounts"] = "teamclaude", None
        return result
    status = _read_teamclaude_status(origin, deadline=deadline)
    accounts = status[0] if status is not None else None
    entries: List[Dict[str, Any]] = []
    try:
        payload = _get_json(origin + "/teamclaude/quota", {"Accept": "application/json"}, TEAMCLAUDE_TIMEOUT, TEAMCLAUDE_MAX_BYTES, deadline=deadline)
        aggregate = payload.get("aggregate") if isinstance(payload, dict) else None
        if not isinstance(aggregate, dict):
            raise _Unreadable("unexpected answer shape")
        windows = _teamclaude_windows(aggregate)
        if not windows:
            raise _Unreadable("no usage windows")
        try:
            entries = _teamclaude_account_entries(hostport, payload.get("accounts"), status)
        except Exception:  # noqa: BLE001 - the per-account list is an addition: never a reason to lose the aggregate
            entries = []
    except Exception as exc:  # noqa: BLE001 - every failure is fixed text
        result = _failed("anthropic", exc)
    else:
        result = _result("anthropic", "ok", connected=True, source="teamclaude", account_key=f"teamclaude@{hostport}", windows=windows, accounts=entries)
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


def _read_hermes(pid: str, api_key: Optional[str] = None, base_url: Optional[str] = None, read_only: bool = False, deadline: Optional[float] = None) -> Dict[str, Any]:
    extra: Dict[str, Any] = {}  # only what is asked: a stub or an older reader never sees a keyword it does not know
    if api_key is not None:
        extra["api_key"] = api_key
    if base_url:
        extra["base_url"] = base_url
    if read_only:
        extra["read_only"] = True
    try:
        snapshot, errors = _fetch_snapshot(pid, extra, deadline=deadline)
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


_row_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}  # (profile, pool row key) -> that row's last good numbers (D4: its own 6 h stale window)


def _fetch_snapshot(slug: str, extra: Dict[str, Any], deadline: Optional[float] = None) -> Tuple[Any, List[BaseException]]:
    """One stock ``fetch_account_usage`` call as ``(snapshot, errors)``, in at most ``min(GET_TOTAL_SECONDS, deadline - now)``. Stock's call has no deadline of its own, so
    it runs in a worker thread; a call that is not back in time is ``(None, [_Unreadable(TOO_SLOW)])``, and one whose turn comes after the deadline is never started.
    The thread left behind writes only into its own local ``errors`` and ``box``, which nobody reads after the deadline.
    Anything else the call raises (an ImportError included) is raised here, as when it ran in the caller's thread."""
    own = time.monotonic() + GET_TOTAL_SECONDS
    left = (own if deadline is None else min(own, deadline)) - time.monotonic()
    if left <= 0:
        return None, [_Unreadable(TOO_SLOW)]
    kwargs = dict(extra)  # a copy: the thread left behind never sees a later change
    fetcher = _usage_fetcher  # read here, in the caller: a thread left behind never looks at a seam that was changed later
    errors: List[BaseException] = []
    box: Dict[str, Any] = {}
    done = threading.Event()

    def work() -> None:
        try:
            box["snapshot"] = fetcher(slug, errors.append, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            box["error"] = exc
        finally:
            done.set()

    # In a copy of the caller's context: the provider plugin asks Hermes for the bot's secrets, and with several bots Hermes gives them out only there.
    threading.Thread(target=contextvars.copy_context().run, args=(work,), name="positronick-quota-usage", daemon=True).start()
    if not done.wait(left):
        return None, [_Unreadable(TOO_SLOW)]
    if "error" in box:
        raise box["error"]
    return box["snapshot"], list(errors)


def _mark_fields(row: Any, rows: Any) -> Dict[str, Any]:
    """What ``_out_until`` needs of a row beside its status and times, its cooldowns for single models, and its id in Hermes's list."""
    alive = sum(1 for other in rows if str(_field(other, "last_status") or "").strip().lower() != "dead")
    return {"rid": _field(row, "id"), "code": _field(row, "last_error_code"), "failure_reason": _field(row, "failure_reason"), "cooldown_kind": _field(row, "cooldown_kind"),
            "transient_strikes": _field(row, "transient_strikes"), "sole": alive <= 1, "model_cooldowns": _field(row, "model_cooldowns")}


def _out_until(item: Dict[str, Any]) -> Optional[float]:
    """Until when Hermes leaves this row out (epoch seconds; it can lie in the past), or None when it is not set aside. The time Hermes stored, else Hermes's own wait for
    this kind of refusal: ``_exhausted_until`` (v1.0.8 agent/credential_pool/entries.py :350-365, v0.23.6 agent/credential_pool.py :419), for example 30 s to 5 minutes for a short
    throttle, 5 minutes for a 401 and an hour for a spent allowance. A Hermes without that function, or with another one: the hour. ``account_state`` uses this rule too."""
    if item.get("status") != "exhausted":
        return None
    reset, since = _pool_epoch(item.get("reset_at")), _epoch(item.get("status_at"))
    try:
        from agent.credential_pool import _exhausted_until

        row = SimpleNamespace(last_status="exhausted", last_error_reset_at=reset, last_status_at=since, last_error_code=item.get("code"),
                              failure_reason=item.get("failure_reason"), cooldown_kind=item.get("cooldown_kind"), transient_strikes=item.get("transient_strikes"))
        return _number(_exhausted_until(row, sole_credential=bool(item.get("sole"))))
    except Exception:  # noqa: BLE001
        return reset if reset is not None else since + COOLDOWN_SECONDS if since is not None else None


def _cooling(item: Dict[str, Any], now: float) -> bool:
    """Is this row set aside by Hermes right now?"""
    until = _out_until(item)
    return until is not None and until > now


def _strategy_is_fill_first(cfg: Any, pid: str = "anthropic") -> bool:
    strategies = cfg.get("credential_pool_strategies") if isinstance(cfg, dict) else None
    value = strategies.get(pid) if isinstance(strategies, dict) else None
    return str(value or "fill_first").strip().lower() == "fill_first"


def _active_key(rows: List[Dict[str, Any]], cfg: Any, pid: str, now: float) -> Optional[str]:
    """The ``key`` of the login in use: under ``fill_first`` the first row that is neither dead nor set aside; under another strategy None (it cannot be told)."""
    if not _strategy_is_fill_first(cfg, pid):
        return None
    return next((str(r.get("key")) for r in rows if not r.get("dead") and not _cooling(r, now)), None)


def _pool_row_entry(aid: str, common: Dict[str, Any], src: Dict[str, Any], snapshot: Any, errors: List[BaseException], now: float, profile: str,
                    key: str, renewable: bool = True) -> Dict[str, Any]:
    """One Hermes-route account from its read. ``renewable`` is True for a pool row (Hermes refreshes it the next time it uses it, so a 401 is an old
    token, D4) and False for an env or ``.env`` key (nothing ever renews it: a 401 stays a failed read and the login says ``relogin``, as in 0.8.2)."""
    if not errors and snapshot is not None and getattr(snapshot, "unavailable_reason", None):
        return _account(aid, state="unknown", reason="API key, no plan limits", src=src, **common)
    if not errors and snapshot is None:  # stock found no login to read (as in 0.8.2: not a failure)
        return _account(aid, state="unknown", reason=None, src=dict(src, none_answer=True), **common)
    status, detail = describe(errors[0]) if errors else (None, "")
    if not errors:
        windows = _snapshot_windows("anthropic", snapshot)
        if windows:
            plan = getattr(snapshot, "plan", None)
            plan = plan[:40] if isinstance(plan, str) and plan.strip() else None
            as_of = _iso(now)
            with _guard:
                _row_cache[(profile, key)] = {"windows": [dict(w) for w in windows], "plan": plan, "as_of": as_of, "at": now}
            return _account(aid, state="ok", windows=windows, as_of=as_of, src=src, **{**common, "plan": plan})
        detail = "no usage windows"
    renews = status == 401 and renewable  # D4: the token is old, not the login: Hermes renews it when it next uses the row
    src = dict(src, failed_status=None if renews else status, failed_detail="HTTP 401" if renews else detail)
    reason = WHY_RENEWS if renews else f"Claude usage not readable: {detail}"
    with _guard:
        cached = _row_cache.get((profile, key))
    if cached is not None and 0 <= now - cached["at"] < STALE_KEEP_SECONDS:
        # its numbers are old; its login verdict is that of the read that answered (a good read means a live login), unless this very read was refused
        return _account(aid, state="stale", windows=[dict(w) for w in cached["windows"]], as_of=cached["as_of"], reason=reason,
                        src=dict(src, login_ok=renews or status not in (401, 403)), **{**common, "plan": cached["plan"]})
    return _account(aid, state="unknown", reason=reason, src=src, **common)


def _from_accounts(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The provider result from the account entries: the numbers of the ``active`` account, else of the first readable one (0.8.2's rule); nothing readable
    is a failed read (so the provider-level stale rule keeps its last good numbers) or, with only dead logins, ``not_connected`` as in 0.8.2."""
    entries.sort(key=lambda a: not a["active"])  # stable: the source's own order after the active one
    live = [a for a in entries if not a["_src"].get("dead")]
    if not live or all(a["_src"].get("none_answer") for a in live):
        result = _not_connected("anthropic")
        if live:  # stock answered "no login" for every row: nothing to list (D1: not_connected has none)
            entries = []
    else:
        best = next((a for a in live if a["active"] and a["state"] == "ok"), None) or next((a for a in live if a["state"] == "ok"), None)
        if best is not None:
            result = _result("anthropic", "ok", connected=True, source="hermes", windows=best["windows"], plan=best["plan"])
        elif all(a["reason"] == "API key, no plan limits" for a in live):
            result = _result("anthropic", "unknown", connected=True, source="hermes", reason="API key, no plan limits")
        else:
            first = next((a for a in live if a["reason"] != "API key, no plan limits"), live[0])
            result = _result("anthropic", "unknown", connected=True, failed=True, status=first["_src"].get("failed_status"),  # source None, as a failed read was in 0.8.2
                             detail=first["_src"].get("failed_detail") or "usage not readable", reason=first["reason"])
    result["accounts"], result["route"] = entries, "hermes"
    return result


def _read_order(profile: str, pid: str, keys: List[str]) -> List[int]:
    """A5c: the order in which one poll reads a provider's logins, as indexes into ``keys``: the login whose last read STARTED longest ago first, a login never read
    before all of them; ties keep the source's order (Codex's singleton first, the pool's priority). Only the order of the reads changes: the answer lists the logins in
    the source's order as before. Forgets the logins that are no longer listed. Why: the one deadline is spent by the first slow logins, so with a fixed order the ones
    behind them were never asked on any poll and stayed ``stale`` or ``unknown`` for good; a login the deadline skipped, or cut before it had its full cap, is not stamped, so it is first next time."""
    with _guard:
        for gone in [k for k in _attempted if k[0] == profile and k[1] == pid and k[2] not in keys]:
            del _attempted[gone]
        stamps = [_attempted.get((profile, pid, key)) for key in keys]
    return sorted(range(len(keys)), key=lambda i: (stamps[i] is not None, stamps[i] or 0.0, i))


def _begin_attempt(deadline: Optional[float]) -> Optional[Tuple[float, bool]]:
    """``(start, full)`` for a login whose read starts now, or None when the one deadline has already passed (nothing is asked: that login is skipped, not attempted).
    ``full``: the login still has its whole per-request cap (``GET_TOTAL_SECONDS``) before the deadline."""
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left <= 0:
        return None
    return _clock(), left is None or left >= GET_TOTAL_SECONDS


def _end_attempt(profile: str, pid: str, key: str, begun: Optional[Tuple[float, bool]], too_slow: bool) -> None:
    """Stamp the login as attempted at its start. Not stamped (so it keeps its old stamp, and goes first next poll): a login that was skipped, and one that the DEADLINE cut
    before it had its full cap (``too_slow`` and not ``full``): it was starved, not slow. A login cut at its own full cap (a dripping upstream) is stamped and goes behind the others."""
    if begun is None or (too_slow and not begun[1]):
        return
    with _guard:
        _attempted[(profile, pid, key)] = begun[0]


def _is_too_slow(errors: List[BaseException]) -> bool:
    return any(isinstance(e, _Unreadable) and e.detail == TOO_SLOW for e in errors)


def _read_pool(profile: str, cfg: Any, deadline: Optional[float] = None) -> Dict[str, Any]:
    """The Hermes route (A1, D4/D12): one EXPLICIT-key ``fetch_account_usage`` per owned login that is not dead, one after another. Stock's explicit path
    resolves nothing, refreshes nothing and rotates nothing (v1.0.3 agent/account_usage.py :672-686: ``explicit`` skips ``resolve_anthropic_token`` and the
    401 refresh), so an inherited row (the default profile's, listed by the read-only ``read_credential_pool``) is read with its own token as it stands:
    never through the root's grant, never refreshed. NEVER ``load_pool`` / ``select()`` / a refresh / a write to ``auth.json``. A token lives in a local
    for the one call only. A 401 on one row is that account ``unknown`` (its sign-in renews when Hermes next uses it), not a dead login."""
    try:
        rows = [r for r in _claude_accounts() if isinstance(r, dict) and (r.get("token") or r.get("dead"))][:MAX_ACCOUNTS]
    except Exception:  # noqa: BLE001 - cannot tell: fail closed, no stock call
        rows = []
    if not rows:
        return _not_connected("anthropic")
    now = _clock()
    first_live = _active_key(rows, cfg, "anthropic", now)
    by_row: Dict[int, Dict[str, Any]] = {}
    for index in _read_order(profile, "anthropic", [str(r.get("key")) for r in rows]):  # A5c: the longest-unread login first; the answer keeps the source order
        item = rows[index]
        key = str(item.get("key"))
        label = item.get("label")
        label = label.strip() if isinstance(label, str) else None
        email = _account_email(label)
        common = {"email": email, "label": None if email else label, "active": key == first_live, "inherited": bool(item.get("inherited")), "plan": None}
        src = {"dead": bool(item.get("dead")), "status_at": item.get("status_at"), "status_reason": item.get("status_reason"), "rids": [item.get("rid")]}
        is_env = bool(item.get("env"))
        aid = _hash_id("env", "anthropic") if is_env else f"pool:{key}"  # an env key is not a pool row: its own id space, never a pool row id
        if item.get("dead"):
            by_row[index] = _account(aid, state="unknown", reason=WHY_DEAD, src=src, **common)
            continue
        token = str(item.get("token") or "")
        begun = _begin_attempt(deadline)
        try:
            snapshot, errors = _fetch_snapshot("anthropic", {"api_key": token}, deadline=deadline)
        except ImportError:
            return _result("anthropic", "unknown", connected=False, reason="this Hermes cannot read Claude usage")
        finally:
            token = ""
        _end_attempt(profile, "anthropic", key, begun, _is_too_slow(errors))
        by_row[index] = _pool_row_entry(aid, common, src, snapshot, errors, now, profile, key, renewable=not is_env)
    entries = [by_row[i] for i in range(len(rows))]
    return _from_accounts(entries)


def _read_process_single(slug: str, display: str, deadline: Optional[float] = None) -> Dict[str, Any]:
    """D11: a Claude subscription that Hermes reaches through an external-process route, when the profile has no login list for it.
    ``fetch_account_usage(<slug>)`` with NO key goes to the provider plugin's own usage hook (v1.0.3 agent/account_usage.py :742-745, :816-822); stock's resolver is not involved. This file starts no program, but the plugin's hook
    may: the Claude Code provider plugin starts ``claude`` for this read.
    No reader (None, or no windows) is ``unknown`` but connected: the route IS the main model, so never ``not_connected``."""
    aid = _hash_id("proc", slug)
    cant = f"Claude via {display}: Hermes can't read its limits."
    try:
        snapshot, errors = _fetch_snapshot(slug, {}, deadline=deadline)
    except ImportError:
        snapshot, errors = None, []
    windows = [] if errors or snapshot is None or getattr(snapshot, "unavailable_reason", None) else _snapshot_windows("anthropic", snapshot)
    if windows:
        plan = getattr(snapshot, "plan", None)
        plan = plan[:40] if isinstance(plan, str) and plan.strip() else None
        result = _result("anthropic", "ok", connected=True, source="process", windows=windows, plan=plan, process_route=slug)
        entry = _account(aid, label=display, active=True, plan=plan, state="ok", windows=windows)
    elif errors:
        result = _failed("anthropic", errors[0])
        result.update(source="process", process_route=slug)
        entry = _account(aid, label=display, active=True, state="unknown", reason=cant)
    else:
        result = _result("anthropic", "unknown", connected=True, source="process", reason=cant, process_route=slug)
        entry = _account(aid, label=display, active=True, state="unknown", reason=cant)
    result["accounts"], result["route"] = [entry], "process"
    return result


_PROCESS_FOLDER = "claude-config-dir:"  # how the provider plugin stores a login that is a Claude Code folder; the path follows
_PATH_IN_TEXT = re.compile(r"(?:^|[\s=:(\"'])~?/\S|^~")  # an absolute or a home path, alone or inside a label
WHY_TOKEN = "Not read: Claude Code can't report the limits of a token login"
WHY_BROKEN = "Not read: its entry in Hermes's list names no Claude Code folder"
WHY_FOLDER_GONE = "Not read: its Claude Code folder is missing"
WHY_NOT_YET = "Not read yet"
WHY_NOT_THIS_TIME = "Not read this time: only a few logins are read at once"
WHY_JUST_ASKED = "Not read: it was asked less than 5 minutes ago"
WHY_BEING_READ = "Being read right now"
WHY_USED_UP = "Used up: Hermes set it aside until its limit resets"
WHY_SET_ASIDE = "Set aside by Hermes for now, after a refused request"

_process_reads: Dict[str, Tuple[float, Optional[str]]] = {}  # ``_place`` of a login -> (when this process last STARTED a read of it, why that read gave no numbers; ``WHY_BEING_READ`` until it is back)
_logged: set = set()  # what ``_log_once`` has said


def _log_once(what: str, text: str, kind: str) -> None:
    """A warning once per process. ``kind`` is the name of an exception class, never its text: that can hold a path or a value from the config."""
    with _guard:
        if what in _logged:
            return
        _logged.add(what)
    logger.warning(text, kind)


def _process_login(value: Any, fallback: str) -> Tuple[str, str]:
    """``(kind, account id)`` of a row's stored reference: ``folder``, ``gone`` (a folder that does not exist), ``token`` or ``broken``. The id is a hash of the
    folder (symlinks resolved) or of the token, so one login has one id in every bot; ``fallback`` names a row that has neither. Only a ``folder`` may be handed
    to the provider: it answers for ANOTHER login when it does not know the reference."""
    text = value if isinstance(value, str) else ""
    path = text[len(_PROCESS_FOLDER):].strip() if text.startswith(_PROCESS_FOLDER) else ""
    try:
        path = os.path.expanduser(path)
        if os.path.isabs(path):
            return ("folder" if os.path.isdir(path) else "gone"), _hash_id("proc", "folder\n" + os.path.realpath(path))
        token = text.strip()
        if token.startswith("sk-ant-") and not token.startswith("sk-ant-api"):
            return "token", _hash_id("proc", "token\n" + token)
    except (OSError, ValueError):  # a path or a token no system takes (a NUL byte, half a character)
        pass
    return "broken", _hash_id("proc", "row\n" + fallback)


def _process_label(label: Any, value: Any) -> Tuple[Optional[str], Optional[str]]:
    """``(email, label)`` of a row by the rule of the other pools (``_row_label``); a label that is or holds a path, the reference or a token is left out, also when
    it reads as an email (``/x/me@host``)."""
    text = label.strip() if isinstance(label, str) else ""
    secret = value.strip() if isinstance(value, str) else ""
    secret = secret[len(_PROCESS_FOLDER):].strip() if secret.startswith(_PROCESS_FOLDER) else secret
    if _PATH_IN_TEXT.search(text) or "sk-ant-" in text or (secret and secret in text):
        return None, None
    email = _account_email(text)
    return email, _row_label(text, email)


def _limit_reached(row: Any) -> bool:
    """Was this set-aside row refused for a usage limit (and not for a sign-in, a short throttle or a server error)? Hermes's own ``cooldown_kind`` when it stored one
    (v1.0.8 agent/credential_pool_errors.py :84-103), else the status, the reason and whether the provider named a reset."""
    code = _number(_field(row, "last_error_code"))
    if code is not None and (code == 401 or code >= 500):
        return False
    kind = _field(row, "cooldown_kind")
    if isinstance(kind, str) and kind:
        return kind in ("window", "quota")
    return code in (402, 429) or _field(row, "failure_reason") in ("billing", "usage_window") or _pool_epoch(_field(row, "last_error_reset_at")) is not None


def _process_items(profile: str, slug: str, now: float, rows: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    """The login rows in Hermes's order (``priority``), one per login: two rows of one login are one account, the usable one if they differ. ``ref`` is the stored
    reference, for ONE read; it is never answered, logged or cached. ``row_ids``: Hermes's ids of every row of the login. ``rows``: the list, when the caller has read it."""
    rows = _process_rows(slug) if rows is None else rows
    found = []
    for index, row in enumerate(rows):
        priority = _number(_field(row, "priority"))
        found.append((priority if priority is not None else float(index), index, row))
    items: Dict[str, Dict[str, Any]] = {}
    for _priority, index, row in sorted(found, key=lambda item: item[:2]):
        ref = _field(row, "access_token")
        kind, aid = _process_login(ref, f"{profile}\n{_field(row, 'id') or index}")
        email, label = _process_label(_field(row, "label"), ref)
        status = str(_field(row, "last_status") or "").strip().lower()
        item = {"key": aid, "kind": kind, "ref": ref, "email": email, "label": label, "status": status, "dead": status == "dead",
                "status_at": _field(row, "last_status_at"), "status_reason": _field(row, "last_error_reason"), "reset_at": _pool_epoch(_field(row, "last_error_reset_at")),
                "row_ids": [_field(row, "id")], **_mark_fields(row, rows)}
        item["aside"] = not item["dead"] and _cooling(item, now)
        item["limit"] = item["aside"] and _limit_reached(row)
        known = items.get(aid)
        if known is not None:
            item["row_ids"] = known["row_ids"] = known["row_ids"] + item["row_ids"]
        if known is None or ((known["dead"] or known["aside"]) and not (item["dead"] or item["aside"])):
            items[aid] = item  # a dict keeps the place of the first row
    return list(items.values())[:MAX_ACCOUNTS]


# -- one read per login, whichever bot asks --------------------------------------------------------------------------------------------
# Hermes can run each bot's plugin in a process of its own, so the 300 s floor of a login is kept in our database, which all bots share. Two bots share a login only
# when both list it by the same path and nothing we can see could send their reads another way: behind another address or with other headers the numbers may be another
# account's. So everything that could matter is compared, known or not, and only what is named here as harmless is left out.
_ROUTE_NAME = re.compile(r"(?:CLAUDE|ANTHROPIC_|NODE_|SSL_|DISABLE_|AWS_|GOOGLE_|VERTEX_|CLOUD_ML_).*|.*_PROXY|.*(?:CA_BUNDLE|CA_CERT).*|USE_(?:.*_)?OAUTH|HOME|USER|USERNAME|PATH", re.IGNORECASE | re.DOTALL)
_HARMLESS_SETTINGS = frozenset({"max_concurrent", "claude_code_telemetry", "extra_usage", "extra_usage_allowed_until", "extra_usage_reserve_percent"})  # when and how often it runs
_MODEL_KEYS = frozenset({"provider", "default", "model", "default_model", "context_length", "max_tokens"})  # they name a model or its limits; a read uses no model
# The login a bot has beside its list. For a folder of the list, Hermes's Claude Code provider plugin (0.5.10, directsdk_setup.py) removes the token and both folder
# variables and sets the folder of the list (``apply_config_dir``, then ``apply_pool_login``, which also overrides the setting), and it removes the API keys
# (``drop_api_credentials``). Only for that plugin: what another one does with them we don't know.
_LIST_WINS_PLUGIN = "claude-subscription-directsdk-experimental"
_LIST_WINS_NAMES = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR",
                              "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY"})
_LIST_WINS_SETTING = "claude_config_dir"
_MEMORY_KEY = os.urandom(16)
_stretched: Dict[Tuple[bytes, str], bytes] = {}  # (salt, ``_route_tag``) -> the key of ``_SharedReads``: made once, because it is slow on purpose


def _route_variables(slug: str) -> Dict[str, List[Optional[str]]]:
    """Each variable that could change a read (``_ROUTE_NAME``) -> what the bot's own secrets say and, when that differs, what the process says: a provider plugin
    may use either. A name that is set but empty counts too. Raises when the bot's secrets can't be listed."""
    process: Dict[str, str] = dict(os.environ)
    own: Dict[str, Any] = {}
    get_secret: Callable[[str], Optional[str]] = process.get
    try:
        from agent import secret_scope
    except ImportError:  # a Hermes without it has one bot per process
        pass
    else:
        scope = secret_scope.current_secret_scope()
        if scope is None and secret_scope.serves_routed_profile():
            raise RuntimeError("another bot, and none of its secrets")
        own, get_secret = dict(scope or {}), secret_scope.get_secret
    skip = _LIST_WINS_NAMES if slug == _LIST_WINS_PLUGIN else frozenset()
    found = {}
    for name in {**process, **own}:
        if _ROUTE_NAME.fullmatch(name) and name not in skip:
            mine, theirs = own[name] if name in own else get_secret(name), process.get(name)
            found[name] = [mine] if mine == theirs else [mine, theirs]
    return found


def _route_settings(slug: str, cfg: Any) -> List[List[Any]]:
    """Every key the config holds about this provider, as ``[box, key, value]``, but for the harmless ones."""
    cfg = cfg if isinstance(cfg, dict) else {}

    def named(box: Any) -> List[Any]:
        return [value for key, value in box.items() if str(key).strip().lower() == slug] if isinstance(box, dict) else []

    plugins = cfg.get("plugins")
    boxes = [("model", cfg.get("model"))]
    for key in ("fallback_model", "fallback_providers"):
        chain = cfg.get(key)
        boxes += [("fallback", entry) for entry in (chain if isinstance(chain, list) else [chain])]
    boxes = [(what, box) for what, box in boxes if isinstance(box, dict) and str(box.get("provider") or "").strip().lower() == slug]
    boxes += [("provider", box) for box in named(cfg.get("providers"))]
    found = [[what, key, value] for what, box in boxes if isinstance(box, dict) for key, value in box.items()
             if key not in _MODEL_KEYS and not (key == "base_url" and value in (None, "", f"process://{slug}"))]  # how Hermes writes "no address"
    skip = _HARMLESS_SETTINGS | ({_LIST_WINS_SETTING} if slug == _LIST_WINS_PLUGIN else set())
    for entry in named(plugins.get("entries") if isinstance(plugins, dict) else None):
        settings = entry.get("settings") if isinstance(entry, dict) else None
        found += [["setting", key, value] for key, value in settings.items() if key not in skip] if isinstance(settings, dict) else []
    return found


def _route_material(slug: str, cfg: Any) -> Optional[str]:
    """Everything this bot sets that could decide where a read of its logins goes, with which headers and by which program, as one text. It holds secrets: never
    stored, logged or cached. None when it can't be told (Hermes refuses a secret outside the bot's context): then this bot shares nothing."""
    try:
        return json.dumps([slug, _route_variables(slug), sorted(json.dumps(item, sort_keys=True, default=repr) for item in _route_settings(slug, cfg))], sort_keys=True)
    except Exception:  # noqa: BLE001 - never logged: the text of the error can hold a value
        return None


def _route_tag(profile: str, material: Optional[str]) -> str:
    """One tag per way to reach a login, for this process's memory only (a keyed hash; the key is never stored)."""
    text = "bot\n" + profile if material is None else "way\n" + material
    return hmac.new(_MEMORY_KEY, text.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:16]


def _listed_login(aid: str, ref: str) -> bytes:
    """What names a ``folder`` of a bot's list for ``_place`` and for the shared table: its account id and its path as Claude Code gets it. On macOS Claude Code
    names its Keychain item after the text of that path, so a folder and a symlink to it can be two accounts, though they are one ``id``. The text is therefore changed
    only as Hermes's Claude Code provider plugin does it (0.5.10 directsdk_setup.py ``_expand_config_dir``): stripped, and a leading ``~`` expanded. It is private:
    never stored, logged or cached but through a keyed hash."""
    text = ref[len(_PROCESS_FOLDER):].strip()
    if os.name != "nt" and (text == "~" or text.startswith("~/")):
        text = str(Path(os.environ.get("HOME") or Path.home())) + text[1:]
    else:
        text = os.path.expanduser(text)
    return f"{aid}\n{text}".encode("utf-8", "surrogatepass")  # a path can hold half a character


def _place(tag: str, login: bytes) -> str:
    """The key of a login's memory in this process: one per ``_route_tag`` and ``_listed_login`` (a keyed hash; the key is never stored)."""
    return hmac.new(_MEMORY_KEY, tag.encode("ascii") + b"\n" + login, hashlib.sha256).hexdigest()[:32]


@contextmanager
def _claims_db(deadline: Optional[float] = None) -> Iterator[Any]:
    """One short write transaction on our database. Nothing slow may run inside. Waits for another writer at most ``CLAIM_WAIT_MS``, and hardly at all after ``deadline``."""
    left = CLAIM_WAIT_MS if deadline is None else (deadline - time.monotonic()) * 1000
    conn = ticket_meta.connect(wait_ms=int(max(50, min(CLAIM_WAIT_MS, left))))
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


class _SharedReads:
    """The reads all bots know of (table ``login_reads``), for one answer. After the first trouble with the database it is ``off``: the rest of the answer goes by this
    process's own memory (``_process_reads``), so a locked database costs one wait."""

    def __init__(self, material: Optional[str], tag: str, deadline: Optional[float] = None) -> None:
        self.material, self.tag, self.deadline, self.off, self.key = material, tag, deadline, material is None, b""

    def _try(self, work: Callable[[], Any]) -> Any:
        if self.off:
            return None
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - only the kind of error: its text can hold a path
            self.off = True
            _log_once("shared", "quota: reads can't be shared with the other bots (%s)", type(exc).__name__)
            return None

    def _name(self, login: bytes) -> str:
        """The name in the table of a ``_listed_login``. The way to reach it can hold a secret, so that goes through a slow salted hash first, as a password would."""
        if not self.key:
            rows = ticket_meta.read_rows("login_reads_salt")
            if not rows:
                with _claims_db(self.deadline) as conn:
                    conn.execute("INSERT OR IGNORE INTO login_reads_salt (id, salt) VALUES (1, ?)", (os.urandom(16),))
                    rows = conn.execute("SELECT salt FROM login_reads_salt").fetchall()
            salt = bytes(rows[0]["salt"])
            if (salt, self.tag) not in _stretched:
                _stretched[(salt, self.tag)] = hashlib.pbkdf2_hmac("sha256", str(self.material).encode("utf-8", "replace"), salt, 200_000)
            self.key = _stretched[(salt, self.tag)]
        return hmac.new(self.key, login, hashlib.sha256).hexdigest()[:32]

    def look(self, login: bytes) -> Optional[Dict[str, Any]]:
        """The login's row, without a claim. A start in the future (the clock moved back) becomes now, so the wait is never longer than the floor."""
        def work() -> Optional[Dict[str, Any]]:
            name = self._name(login)
            row = next(iter(ticket_meta.read_rows("login_reads", "login = ?", (name,))), None)
            now = int(_clock() * 1000)
            if row is not None and now < row["started_at"]:
                with _claims_db(self.deadline) as conn:
                    conn.execute("UPDATE login_reads SET started_at = ? WHERE login = ? AND started_at > ?", (now, name, now))
                row["started_at"] = now
            return row
        return self._try(work)

    def claim(self, login: bytes) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """``(claim, row)``: a claim when this bot may start the read now, else None; the row as it was before. Both None: ask the memory (``off``)."""
        def work() -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
            floor, row = int(MIN_INTERVAL_SECONDS * 1000), self.look(login)
            if self.off or (row is not None and int(_clock() * 1000) - row["started_at"] < floor):
                return None, row  # the usual case takes no lock
            name = self._name(login)
            with _claims_db(self.deadline) as conn:
                now = int(_clock() * 1000)  # read while we hold the database, so that a wait for it doesn't count
                found = conn.execute("SELECT * FROM login_reads WHERE login = ?", (name,)).fetchone()
                row = dict(found) if found is not None else None
                if row is not None and now - row["started_at"] < floor:  # another bot was faster
                    return None, row
                claim = secrets.token_hex(8)
                conn.execute("INSERT INTO login_reads (login, claim, started_at, running) VALUES (?, ?, ?, 1) ON CONFLICT(login) DO UPDATE SET "
                             "claim = excluded.claim, started_at = excluded.started_at, running = 1, why = NULL", (name, claim, now))
                conn.execute("DELETE FROM login_reads WHERE started_at < ?", (now - int(STALE_KEEP_SECONDS * 1000),))
            return claim, row
        return self._try(work) or (None, None)

    def save(self, login: bytes, claim: Optional[str], why: Optional[str], cached: Optional[Dict[str, Any]] = None) -> None:
        """The result of the read this bot claimed: new numbers, or ``why`` there are none (the older ones stay). Nothing when another read was claimed since."""
        def work() -> None:
            name = self._name(login)
            with _claims_db(self.deadline) as conn:
                if cached is None:
                    conn.execute("UPDATE login_reads SET running = 0, why = ? WHERE login = ? AND claim = ?", (why, name, claim))
                else:
                    conn.execute("UPDATE login_reads SET running = 0, why = NULL, windows = ?, plan = ?, as_of = ? WHERE login = ? AND claim = ?",
                                 (json.dumps(cached["windows"]), cached["plan"], int(cached["at"] * 1000), name, claim))
        if claim is not None:
            self._try(work)


def _take_over(place: str, row: Optional[Dict[str, Any]]) -> None:
    """Put the numbers another bot's read saved into this process's cache, with their own time, unless we have newer ones."""
    try:
        windows, at = json.loads(row["windows"]), row["as_of"] / 1000.0
        if not windows or not all({"id", "label", "used_percent", "resets_at", "scope"} <= set(w) for w in windows):
            return
        found = {"windows": windows, "plan": row["plan"], "as_of": _iso(at), "at": at}
    except Exception:  # noqa: BLE001 - no row or no numbers yet: there is nothing to take over
        return
    now = _clock()
    with _guard:
        known = _row_cache.get(("", place))
        if at <= now and (known is None or known["at"] < at or known["at"] > now):
            _row_cache[("", place)] = found


def _claim_in_memory(place: str, start: bool) -> bool:
    """The floor of one login in this process: True when it started no read of it in the last ``MIN_INTERVAL_SECONDS`` (good, failed or cut); ``start`` then stamps it
    now. A clock that moved back starts the wait again instead of allowing a read."""
    now = _clock()
    with _guard:
        for gone in [k for k, (at, _why) in _process_reads.items() if now - at >= STALE_KEEP_SECONDS]:
            del _process_reads[gone]
        last = _process_reads.get(place)
        if last is not None and now < last[0]:
            _process_reads[place] = (now, last[1])
            return False
        if last is not None and now - last[0] < MIN_INTERVAL_SECONDS:
            return False
        if start:
            _process_reads[place] = (now, WHY_BEING_READ)
        return True


def _claim_process_read(item: Dict[str, Any], shared: _SharedReads) -> Tuple[bool, Optional[str], Optional[str]]:
    """``(may start, claim, why there are no fresh numbers)``. Two floors hold: the one of all bots, and this process's own, which also knows a read that was started
    while the database could not be used."""
    login, place = item["login"], item["place"]
    free = _claim_in_memory(place, start=False)
    claim, row = shared.claim(login) if free else (None, shared.look(login))
    _take_over(place, row)
    if claim is not None or (free and shared.off):
        if _claim_in_memory(place, start=True):
            return True, claim, None
        free = False  # another thread of this process was faster
    with _guard:
        own = _process_reads.get(place)
    if row is not None and (own is None or row["started_at"] / 1000.0 > own[0]):  # the newest read is another bot's
        if row["running"]:
            return False, None, WHY_BEING_READ if _clock() - row["started_at"] / 1000.0 < READ_LASTS_SECONDS else WHY_JUST_ASKED
        return False, None, row["why"]
    return False, None, own[1] if own is not None else WHY_JUST_ASKED


def _read_process_login(profile: str, slug: str, item: Dict[str, Any], cant: str, deadline: float, shared: _SharedReads) -> Optional[Dict[str, Any]]:
    """One read of one login: its own stored reference goes to the provider's usage hook, which then reads exactly that login. The numbers go into the cache and to the
    other bots (only from here, so a read that comes back after the deadline changes nothing). ``{"status", "detail", "why"}`` of a failure, None when the numbers are
    fresh. Marks the item: ``started`` (a read was started) or ``waits`` (an earlier read stands in the way)."""
    aid, place = item["key"], item["place"]
    begun = _begin_attempt(deadline)
    if begun is None:
        return {"status": None, "detail": TOO_SLOW, "why": f"Claude usage not readable: {TOO_SLOW}"}
    may_start, claim, why = _claim_process_read(item, shared)
    if not may_start:
        item["waits"] = True
        now = _clock()
        with _guard:
            cached = _row_cache.get(("", place))
        if why is None and cached is not None and 0 <= now - cached["at"] < FRESH_SECONDS:
            return None
        return {"status": None, "detail": "asked a moment ago", "why": why or WHY_JUST_ASKED}
    item["started"] = True
    try:
        snapshot, errors = _fetch_snapshot(slug, {"api_key": item["ref"]}, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - an ImportError (this Hermes takes no key) included: never asked without the key, that would be another login
        snapshot, errors = None, [exc]
    _end_attempt(profile, slug, aid, begun, _is_too_slow(errors))
    windows = [] if errors or snapshot is None or getattr(snapshot, "unavailable_reason", None) else _snapshot_windows("anthropic", snapshot)
    if windows:
        plan = getattr(snapshot, "plan", None)
        now = _clock()
        numbers = {"windows": windows, "plan": plan[:40] if isinstance(plan, str) and plan.strip() else None, "as_of": _iso(now), "at": now}
        with _guard:
            _row_cache[("", place)] = numbers
            _process_reads[place] = (_process_reads.get(place, begun)[0], None)
        shared.save(item["login"], claim, None, numbers)
        return None
    status, detail = describe(errors[0]) if errors else (None, "usage not available")
    why = f"Claude usage not readable: {detail}" if errors and not isinstance(errors[0], ImportError) else cant
    with _guard:
        _process_reads[place] = (_process_reads.get(place, begun)[0], why)
    shared.save(item["login"], claim, why)
    return {"status": status, "detail": detail, "why": why}


def _process_entry(item: Dict[str, Any], active: bool, tried: bool, failure: Optional[Dict[str, Any]], now: float) -> Dict[str, Any]:
    """One account from its row and its newest numbers. A set-aside login carries ``set_aside`` and ``back_at``; one that is out for a usage limit is ``ok`` (Hermes's
    mark is current) with the "Usage limit" window first, so the time Hermes stored is the one shown whatever its other windows say."""
    src = {"listed": True, "dead": item["dead"], "status_at": item["status_at"], "status_reason": item["status_reason"]}
    common = {"email": item["email"], "label": item["label"], "active": active}
    if item["dead"]:
        return _account(item["key"], state="unknown", reason=WHY_DEAD, src=src, **common)
    with _guard:
        cached = _row_cache.get(("", item["place"])) if item["kind"] == "folder" else None
    age = now - cached["at"] if cached is not None else 0.0
    if not 0 <= age < STALE_KEEP_SECONDS:
        cached = None
    if failure is not None:
        src.update(failed_status=failure["status"], failed_detail=failure["detail"])
    if cached is not None:
        src["login_ok"] = failure is None or failure["status"] not in (401, 403)
        fresh = failure is None and (tried or age < FRESH_SECONDS)
        entry = _account(item["key"], state="ok" if fresh else "stale", windows=[dict(w) for w in cached["windows"]], plan=cached["plan"], as_of=cached["as_of"],
                         reason=None if fresh else failure["why"] if failure else WHY_NOT_THIS_TIME, src=src, **common)
    else:
        why = {"token": WHY_TOKEN, "broken": WHY_BROKEN, "gone": WHY_FOLDER_GONE}.get(item["kind"]) or (failure["why"] if failure else WHY_NOT_YET)
        entry = _account(item["key"], state="unknown", reason=why, src=src, **common)
    if item["aside"]:
        back = _any_time(item["reset_at"])
        entry.update(set_aside=True, back_at=back)
        if item["limit"]:
            if cached is None or age >= PROCESS_OUT_KEEP_SECONDS:
                entry.update(windows=[], as_of=_iso(now))
            entry.update(state="ok", reason=WHY_USED_UP, windows=[_window("limit", 100.0, back, "account")] + entry["windows"])
        else:
            entry["reason"] = WHY_SET_ASIDE
    return entry


def _process_row(items: List[Dict[str, Any]], entries: List[Dict[str, Any]], active: Optional[str], slug: str) -> Dict[str, Any]:
    """The provider row from its accounts: the active one's windows and state, good or not. With none active: when every login that is not dead is out for a usage limit,
    the one that is back first; else the first readable one of those Hermes can use now (another strategy), else of the rest."""
    pairs = list(zip(items, entries))
    live = [(item, entry) for item, entry in pairs if not item["dead"]]
    if active is not None:
        shown = next(entry for item, entry in pairs if item["key"] == active)
    elif live and all(item["limit"] for item, _entry in live):
        shown = min(live, key=lambda pair: (pair[0]["reset_at"] is None, pair[0]["reset_at"] or 0.0))[1]
    else:
        usable = [e for i, e in live if not i["aside"]] or [e for i, e in live if not i["limit"]] or entries
        shown = min(usable, key=lambda entry: ("ok", "stale", "unknown").index(entry["state"]))  # the first of the best
    src = shown["_src"]
    failed = shown["state"] != "ok" and "failed_detail" in src
    result = _result("anthropic", shown["state"], connected=True, source="process", windows=[dict(w) for w in shown["windows"]], plan=shown["plan"], reason=shown["reason"],
                     failed=failed, status=src.get("failed_status") if failed else None, detail=src.get("failed_detail") if failed else None, process_route=slug)
    result.update(accounts=entries, route="process", per_login=True, as_of=shown["as_of"])
    return result


def _read_process(profile: str, cfg: Any, slug: str, display: str, deadline: Optional[float] = None) -> Dict[str, Any]:
    """D11: a Claude subscription behind an external-process route. No login list: ``_read_process_single``. With one: an account per login, in Hermes's order; the
    active one by the rule of the other pools (``_active_key``). Each read starts a program on the server, so: the active login first, then the longest unread; at most
    ``PROCESS_READS_PER_ANSWER`` per answer and one per login in 300 s, whichever bot asks (``_SharedReads``); one after another inside the ONE deadline. While a login
    waits for an earlier read, the next poll looks again, which asks nobody. NEVER ``load_pool`` / ``select()`` / ``external_process_pool_key`` / a refresh / a write
    to Hermes's files."""
    now = _clock()
    items = _process_items(profile, slug, now)
    if not items:
        return _read_process_single(slug, display, deadline=deadline)
    if deadline is None:
        deadline = time.monotonic() + QUOTA_TOTAL_SECONDS
    active = _active_key(items, cfg, slug, now)
    readable = [item for item in items if item["kind"] == "folder" and not item["dead"]]
    order = [readable[i] for i in _read_order(profile, slug, [item["key"] for item in readable])]
    order.sort(key=lambda item: item["key"] != active)  # stable
    cant = f"Claude via {display}: Hermes can't read its limits."
    material = _route_material(slug, cfg)
    tag = _route_tag(profile, material)
    shared = _SharedReads(material, tag, deadline)
    for item in readable:
        item["login"] = _listed_login(item["key"], item["ref"])
        item["place"] = _place(tag, item["login"])
    tried: Dict[str, Optional[Dict[str, Any]]] = {}
    for item in order:
        if sum(1 for other in order if other.get("started")) < PROCESS_READS_PER_ANSWER:
            tried[item["key"]] = _read_process_login(profile, slug, item, cant, deadline, shared)
        else:
            _take_over(item["place"], shared.look(item["login"]))
    now = _clock()
    entries = [_process_entry(item, item["key"] == active, item["key"] in tried, tried.get(item["key"]), now) for item in items]
    result = _process_row(items, entries, active, slug)
    result["look_again"] = any(item.get("waits") for item in items)
    return result


def read_anthropic(profile: str = "default", deadline: Optional[float] = None) -> Dict[str, Any]:
    """Route first, then source (Q1b). On a TeamClaude loopback route (``model.provider: anthropic`` and the literal ``127.0.0.1``) the ONLY source is
    TeamClaude's ``/teamclaude/quota`` (and ``/teamclaude/status``): Hermes's fetcher is never called there, not even after a TeamClaude failure. Why: stock's
    resolver counts the proxy's ``cc-`` key as OAuth and would send it to api.anthropic.com every 5 minutes, and with no env key it reads (and can refresh)
    Claude Code's own login, which is not the account TeamClaude serves. A failed TeamClaude read is a failed read: the stale rule keeps the last good numbers.
    A config that cannot be read is a failed read too (we cannot prove the route is not TeamClaude), with no call to either source; the next poll tries again.
    On every other route (0.9.0, A1): a Claude route through an external process that is the MAIN model is read through its own hook (``_read_process``, D11);
    else each login Hermes itself holds is read with its own key, EXPLICITLY (``_read_pool``: an owned env or ``.env`` key and the ``anthropic`` pool rows,
    inherited ones listed and marked, D12); with none, a process route in the fallback chain; else ``not_connected``. Stock is never asked to resolve a
    credential, so Claude Code's own login (its file, the Keychain) is never read, refreshed or rewritten. One call here is one read for the cache's 300 s floor."""
    try:
        cfg = _read_config()
        found = _origin_of(cfg)
    except Exception as exc:  # noqa: BLE001 - the exception's text is never used
        _log_once("config", "quota: the config could not be read (%s)", type(exc.__cause__ or exc).__name__)
        result = _failed("anthropic", _Unreadable("config unreadable"), connected=False)
        result["route"], result["look_again"] = "unreadable", True
        return result
    if found is not None:
        return _read_teamclaude(*found, deadline=deadline)
    try:
        process = _process_route(cfg)
    except Exception:  # noqa: BLE001 - cannot tell: the pool route below, as in 0.8.2
        process = None
    if process is not None and process[2]:
        return _read_process(profile, cfg, process[0], process[1], deadline=deadline)
    result = _read_pool(profile, cfg, deadline=deadline)
    if result["state"] == "not_connected" and not result["accounts"] and process is not None:
        return _read_process(profile, cfg, process[0], process[1], deadline=deadline)
    result["route"] = "hermes"
    return result


WHY_NOT_READ = "Not read: Hermes reads the numbers of the account in use only"  # A2: a Codex row that is not the one in use has no numbers of its own


def _row_label(label: Any, email: Optional[str]) -> Optional[str]:
    """The source's own name for a login when it is not the email (D3: ``device_code``, ``xai-oauth-oauth-1``), else None."""
    text = label.strip() if isinstance(label, str) else None
    return None if not text or text == email else text


def _codex_entries(result: Dict[str, Any], now: float, head: Optional[Dict[str, Any]] = None, principal: Optional[str] = None) -> List[Dict[str, Any]]:
    """A2: the Codex ``accounts``. The account Hermes read (the one with numbers) is the one named by the snapshot's ``identity`` (``codex:<chatgpt account>:<user>``,
    stock agent/account_usage.py :494-503); its id is ``codex:`` + sha256 of that principal (D1), NEVER the principal and never ``account_key``. Its email is the
    ``profile.email`` claim of the pool row whose own token has that principal (D3, display only). Every other pool row is listed ``unknown`` "Not read" with its
    own label and its ``last_status``, and takes no request. No token is kept: ``_codex_accounts`` decoded them. A read that answered 401 has no snapshot: the
    caller names the login it read by ``principal`` and gives that account's own entry fields as ``head`` (``unknown`` or ``stale``, D4)."""
    identity = result.get("account_key")
    if principal is None:
        principal = identity[len("codex:"):] if isinstance(identity, str) and identity.startswith("codex:") and len(identity) > len("codex:") else None
    try:
        rows = [r for r in _codex_accounts() if isinstance(r, dict)][:MAX_ACCOUNTS]
    except Exception:  # noqa: BLE001 - the list is an addition: the read account stands alone
        rows = []
    match = next((r for r in rows if principal is not None and r.get("principal") == principal), None)
    if match is None and principal is None and len(rows) == 1:
        match = rows[0]  # the snapshot named no one and Hermes holds one login only: that one was read
    own = match or {}
    ident = principal if principal is not None else own.get("principal")
    first = _account(_hash_id("codex", ident if ident else "unread"), email=own.get("email"), label=_row_label(own.get("label"), own.get("email")), active=True,
                     plan=result.get("plan"), state="ok", windows=[dict(w) for w in result["windows"]], as_of=_iso(now), inherited=bool(own.get("inherited")),
                     src={"dead": False, "rids": [r.get("rid") for r in rows if r is match or (ident and r.get("principal") == ident)]})
    if head is not None:
        first.update(head)
    out = [first]
    for row in rows:
        if row is match:
            continue
        aid = _hash_id("codex", row["principal"]) if row.get("principal") else _hash_id("codex", "row\n" + str(row.get("key")))
        if any(a["id"] == aid for a in out):
            continue  # two rows of one principal are one account
        out.append(_account(aid, email=row.get("email"), label=_row_label(row.get("label"), row.get("email")), state="unknown",
                            reason=WHY_DEAD if row.get("dead") else WHY_NOT_READ, inherited=bool(row.get("inherited")),
                            src={"dead": bool(row.get("dead")), "status_at": row.get("status_at"), "status_reason": row.get("status_reason")}))
    return out[:MAX_ACCOUNTS]


def _codex_old_token(profile: str, result: Dict[str, Any], principal: Optional[str], now: float) -> Dict[str, Any]:
    """The read answered 401: the token is old, not the login (D4). That account is ``unknown`` "Not read: its sign-in renews when Hermes next uses it.", or
    ``stale`` with its own last good numbers when it had some under 6 h ago. NEVER ``relogin`` (a dead login is a pool row Hermes marked dead), no refresh, no write."""
    aid = _hash_id("codex", principal if principal else "unread")
    with _guard:
        cached = _row_cache.get((profile, "codex:" + aid))
    if cached is not None and 0 <= now - cached["at"] < STALE_KEEP_SECONDS:
        head = {"state": "stale", "windows": [dict(w) for w in cached["windows"]], "plan": cached["plan"], "as_of": cached["as_of"], "reason": WHY_RENEWS,
                "_src": {"dead": False, "login_ok": True}}
    else:
        head = {"state": "unknown", "windows": [], "plan": None, "as_of": None, "reason": WHY_RENEWS, "_src": {"dead": False}}
    out = dict(result, status=None, detail="HTTP 401", reason=WHY_RENEWS)  # status None: an old token is not a denied login (``_settle`` and ``_hermes_login`` read it)
    out["accounts"] = _codex_entries(dict(result, windows=[]), now, head, principal)
    return out


def read_codex(profile: str = "default", deadline: Optional[float] = None) -> Dict[str, Any]:
    """0.9.0 (D12): stock's ``fetch_account_usage("openai-codex", api_key=<the token of the login this home reads>, base_url=<its host>, read_only=True)``. The token
    comes from the files (``_codex_credential``); stock then resolves nothing, refreshes nothing and picks nothing from the pool, and a 401 is reported, not repaired
    by a forced refresh (v1.0.6 agent/account_usage.py :368-370, :519-521). A Hermes that cannot take all three is not asked at all."""
    pid = "openai-codex"
    try:
        credential = _codex_credential()
    except Exception:  # noqa: BLE001 - cannot tell which login to read: fail closed, no stock call
        return dict(_failed(pid, _Unreadable("sign-in not readable")), route="hermes")
    if credential is None:
        return dict(_not_connected(pid), route="hermes")
    token = credential.get("token")
    if not isinstance(token, str) or not token:
        return dict(_failed(pid, _Unreadable(str(credential.get("why") or "no sign-in can be read now"))), route="hermes")
    principal = credential.get("principal")
    try:
        result = _read_hermes(pid, api_key=token, base_url=credential.get("base_url"), read_only=True, deadline=deadline)
    finally:
        token = ""
    now = _clock()
    if result["state"] == "ok":
        try:
            result["accounts"] = _codex_entries(result, now)
            first = result["accounts"][0]
            with _guard:
                _row_cache[(profile, "codex:" + first["id"])] = {"windows": [dict(w) for w in first["windows"]], "plan": first["plan"], "as_of": first["as_of"], "at": now}
        except Exception:  # noqa: BLE001 - the per-account list is an addition: never a reason to lose the numbers
            result["accounts"] = []
    elif result["failed"] and result["status"] == 401:
        try:
            result = _codex_old_token(profile, result, principal, now)
        except Exception:  # noqa: BLE001 - the per-account list is an addition
            pass
    result["route"] = "hermes"
    return result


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


def _grok_account(profile: str, item: Dict[str, Any], first_live: Optional[str], now: float, deadline: Optional[float] = None) -> Dict[str, Any]:
    """One SuperGrok account (A2, D12): its OWN access token, one billing GET, nothing else. The token lives in a local for that call and is dropped. A 401 is an
    old token, not a dead login (D4): Hermes renews the row when it next uses it. No resolver, no ``load_pool`` / ``select()``, no refresh, no write."""
    key = str(item.get("key"))
    email = _account_email(item.get("email"))
    sub = item.get("sub")
    aid = _hash_id("xai", sub if isinstance(sub, str) and sub else "row\n" + key)  # D1: the sub, hashed; a row with no readable sub: its row id, hashed
    common = {"email": email, "label": _row_label(item.get("label"), email), "active": key == first_live, "inherited": bool(item.get("inherited")), "plan": None}
    src = {"dead": bool(item.get("dead")), "status_at": item.get("status_at"), "status_reason": item.get("status_reason"), "rids": [item.get("rid")]}
    if item.get("dead"):
        return _account(aid, state="unknown", reason=WHY_DEAD, src=src, **common)
    token = str(item.get("token") or "")
    try:
        headers = {**_xai_headers(), "Accept": "application/json", "Authorization": f"Bearer {token}"}
        window_ = _grok_window(_get_json(GROK_BILLING_URL, headers, GROK_TIMEOUT, GROK_MAX_BYTES, deadline=deadline))
    except Exception as exc:  # noqa: BLE001 - every failure is fixed text
        status, detail = describe(exc)
        renews = status == 401
        reason = WHY_RENEWS if renews else f"SuperGrok usage not readable: {detail}"
        src = dict(src, failed_status=None if renews else status, failed_detail="HTTP 401" if renews else detail)
        with _guard:
            cached = _row_cache.get((profile, "xai:" + str(aid)))
        if cached is not None and 0 <= now - cached["at"] < STALE_KEEP_SECONDS:
            return _account(aid, state="stale", windows=[dict(w) for w in cached["windows"]], as_of=cached["as_of"], reason=reason,
                            src=dict(src, login_ok=renews or status not in (401, 403)), **common)
        return _account(aid, state="unknown", reason=reason, src=src, **common)
    finally:
        token = ""
    as_of = _iso(now)
    with _guard:
        _row_cache[(profile, "xai:" + str(aid))] = {"windows": [dict(window_)], "plan": None, "as_of": as_of, "at": now}
    return _account(aid, state="ok", windows=[window_], as_of=as_of, src=src, **common)


def read_supergrok(profile: str = "default", deadline: Optional[float] = None) -> Dict[str, Any]:
    """The SuperGrok logins this profile would use (0.9.0, A2, D12): stock ``read_credential_pool("xai-oauth")`` lists them, the default profile's included
    (``inherited``), and each is read with ITS OWN token: one billing GET per row, one after another inside the provider lock, all of them within the answer's ONE deadline (a login reached after it is spent is not asked: stale, or unknown if never read). The old resolver
    (``resolve_xai_http_credentials``: ``load_pool().select()``, which refreshes and saves, the root's grant too for an inherited row) is never called."""
    pid = "xai-oauth"
    try:
        rows = [r for r in _xai_accounts() if isinstance(r, dict) and (r.get("token") or r.get("dead"))][:MAX_ACCOUNTS]
    except Exception:  # noqa: BLE001 - cannot tell: fail closed, no request
        rows = []
    if not rows:
        return _not_connected(pid)
    now = _clock()
    first_live = None
    try:
        fill_first = _strategy_is_fill_first(_read_config(), pid)
    except Exception:  # noqa: BLE001 - stock's default strategy
        fill_first = True
    if fill_first:
        first_live = next((str(r.get("key")) for r in rows if not r.get("dead") and not _cooling(r, now)), None)
    if deadline is None:
        deadline = time.monotonic() + QUOTA_TOTAL_SECONDS  # called alone: still ONE budget for all the logins
    by_row: Dict[int, Dict[str, Any]] = {}
    for index in _read_order(profile, pid, [str(r.get("key")) for r in rows]):  # A5c: the longest-unread login first; the answer keeps the source order
        item = rows[index]
        begun = None if item.get("dead") else _begin_attempt(deadline)
        by_row[index] = _grok_account(profile, item, first_live, now, deadline=deadline)
        _end_attempt(profile, pid, str(item.get("key")), begun, by_row[index]["_src"].get("failed_detail") == TOO_SLOW)
    entries = [by_row[i] for i in range(len(rows))]
    entries.sort(key=lambda a: not a["active"])
    live = [a for a in entries if not a["_src"].get("dead")]
    if not live:  # only dead logins: nothing connected, as in 0.8.2; the accounts stay listed (their state is the point)
        result = _not_connected(pid)
    else:
        best = next((a for a in live if a["active"] and a["state"] == "ok"), None) or next((a for a in live if a["state"] == "ok"), None)
        if best is not None:
            result = _result(pid, "ok", connected=True, source="grok-billing", windows=[dict(w) for w in best["windows"]])
        else:
            first = live[0]
            result = _result(pid, "unknown", connected=True, failed=True, status=first["_src"].get("failed_status"),
                             detail=first["_src"].get("failed_detail") or "usage not readable", reason=first["reason"] or "SuperGrok usage not readable")
    result["accounts"], result["route"] = entries, "hermes"
    return result


_READERS: Dict[str, Callable[..., Dict[str, Any]]] = {"anthropic": read_anthropic, "xai-oauth": read_supergrok, "openai-codex": read_codex}


def _safe_read(pid: str, profile: str = "default", deadline: Optional[float] = None) -> Dict[str, Any]:
    try:
        return _READERS[pid](profile, deadline=deadline)
    except Exception as exc:  # noqa: BLE001 - one provider's bug is one row of unknown, never a 500 for the other two
        return _failed(pid, exc, connected=False)


# -- login health (Q2) ----------------------------------------------------------------------------------------------------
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
    """Claude behind TeamClaude (D8, D2): ``relogin`` only when EVERY account is dead; ``expiring`` "1 of 2 Claude accounts needs a new login" when some are;
    else ``expiring`` for the soonest refresh-token expiry within 72 h; else ``ok``. Nothing readable: ``unknown``."""
    if not accounts:
        return _login()
    alive = [a for a in accounts if not a["dead"]]
    if not alive:
        first = accounts[0]
        remedy = next((a["remedy"] for a in accounts if a["remedy"]), None) or TEAMCLAUDE_DEFAULT_REMEDY
        return _login("relogin", since=_ms_to_iso(first["since_ms"]), code=first["code"], why=WHY_TEAMCLAUDE, command=remedy)
    if len(alive) < len(accounts):  # D2: some dead, some alive: still a login to renew (a dead account shrinks the week), never a false LOG IN
        dead = [a for a in accounts if a["dead"]]
        remedy = next((a["remedy"] for a in dead if a["remedy"]), None) or TEAMCLAUDE_DEFAULT_REMEDY
        return _login("expiring", why=f"{len(dead)} of {len(accounts)} Claude accounts {'needs' if len(dead) == 1 else 'need'} a new login", command=remedy)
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
    """The ``login`` object of one row. Route first: on a TeamClaude route Claude's login is TeamClaude's ``/status`` ONLY (read with the numbers);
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
_attempted: Dict[Tuple[str, str, str], float] = {}  # (profile, provider, login key) -> ``_clock()`` when a read of that login last STARTED (A5c); a login the deadline skipped has no new entry


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = os.path.splitext(os.path.basename(__file__))[0]
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + os.path.splitext(filename)[0]


def reset() -> None:
    """Forget everything (tests)."""
    with _guard:
        _entries.clear()
        _key_locks.clear()
        _tc_attempts.clear()
        _row_cache.clear()
        _process_reads.clear()
        _attempted.clear()
        _logged.clear()
        _saved.clear()
    try:
        if ticket_meta.read_rows("login_reads"):
            with _claims_db() as conn:
                conn.execute("DELETE FROM login_reads")
    except Exception:  # noqa: BLE001 - a database that can't be used holds nothing to forget
        pass
    litellm = sys.modules.get(_sibling_module_name("litellm.py"))
    if litellm is not None:
        litellm.reset()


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
    read (0.8.1, M1: SuperGrok is no exception any more).
    ``look_again``: the config could not be read, so nobody was asked, or a login waits for an earlier read and has a floor of its own (``_claim_process_read``)."""
    if entry.result is None or entry.result["look_again"]:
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
    if not result["per_login"]:
        result["as_of"] = _iso(now)
    entry.result = result
    entry.last_attempt = now
    if result["failed"] and result["status"] in (401, 403) and result["route"] != "teamclaude":
        entry.denied_since = entry.denied_since or _iso(now)
    else:
        entry.denied_since = None
    if result["per_login"]:  # nothing to fall back on: the last good row may be another login's
        entry.good, entry.failure = None, {"status": result["status"], "detail": result["detail"], "at": _iso(now)} if result["failed"] else None
    elif result["state"] == "ok":
        entry.good, entry.good_at, entry.failure = result, now, None
    elif result["failed"]:
        entry.failure = {"status": result["status"], "detail": result["detail"], "at": _iso(now)}
    else:  # a definite "not connected" / "API key": the old numbers belong to a login that is gone
        entry.good, entry.failure = None, None


def _stale_teamclaude_accounts(old: Any, status: List[Dict[str, Any]], reason: Any) -> List[Dict[str, Any]]:
    """The TeamClaude accounts of a failed ``/quota`` read, when this poll's ``/status`` DID answer (``status``, matched by ``name``): the fresh verdict wins.
    A dead one is ``unknown`` with no numbers (its login is ``relogin``), as in a fresh read; a live one keeps its own old numbers marked ``stale`` and takes
    the fresh login source; one that ``/status`` no longer lists is not Claude's any more and is dropped. An old account without a name keeps its old verdict."""
    by_name = {s["name"]: s for s in status if s.get("name")}
    out: List[Dict[str, Any]] = []
    for account in old:
        src = account.get("_src") or {}
        name = src.get("name")
        if name is None:
            out.append(dict(account, state="stale", reason=reason) if account["state"] == "ok" else account)
            continue
        fresh = by_name.get(name)
        if fresh is None:
            continue
        fresh_src = dict(fresh, known=True, name=name)
        if fresh.get("dead"):
            out.append(dict(account, state="unknown", reason=WHY_TEAMCLAUDE, windows=[], _src=fresh_src))
        elif account["state"] == "ok":
            out.append(dict(account, state="stale", reason=reason, _src=fresh_src))
        else:
            out.append(dict(account, _src=fresh_src))
    return out


def _row(entry: _Entry, now: float) -> Dict[str, Any]:
    """The D4 row for one provider from its cache entry; a failed read in front of a good one under 6 h old is ``stale`` with the old numbers."""
    result = entry.result
    assert result is not None
    shown, state = result, result["state"]
    if result["failed"] and not result["per_login"]:
        if entry.good is not None and now - entry.good_at < STALE_KEEP_SECONDS:
            shown, state = entry.good, "stale"
        else:
            entry.good = None
    accounts = shown.get("accounts") or ()
    if state == "stale" and not result["per_login"]:
        if result.get("route") == "hermes" and result.get("accounts"):
            accounts = result["accounts"]  # every pool row already carries its own state (ok, stale with its own numbers, dead, unknown): never the old row's
        elif result.get("route") == "teamclaude" and result.get("tc_accounts") is not None:
            accounts = _stale_teamclaude_accounts(accounts, result["tc_accounts"], result["reason"])
        else:  # process route, or a TeamClaude whose /status did not answer either: the old accounts, numbers marked stale; the login stays the old verdict
            accounts = [dict(a, state="stale", reason=result["reason"]) if a["state"] == "ok" else a for a in accounts]
    return {
        "id": result["id"], "label": _LABELS[result["id"]], "connected": shown["connected"], "source": shown["source"],
        "account_key": shown["account_key"], "plan": shown["plan"], "windows": [dict(w) for w in shown["windows"]],
        "as_of": shown["as_of"] if state in ("ok", "stale") else None, "state": state,
        "reason": result["reason"] if state in ("stale", "unknown") else None, "login": dict(LOGIN_UNKNOWN),
        "accounts": [dict(a, windows=[dict(w) for w in a["windows"]]) for a in accounts],
    }


def _account_login(profile: str, account: Dict[str, Any], now: float) -> Dict[str, Any]:
    src = account.get("_src") or {}
    aid = str(account.get("id") or "")
    if aid.startswith("tc:"):
        return _tc_account_login(src, now)
    if src.get("listed"):  # a login of an external-process list. No command: `hermes auth add` refuses a login that is already listed, and the right one names its folder
        if src.get("dead"):
            return _login("relogin", since=_any_time(src.get("status_at")), code=_vetted_code(src.get("status_reason")), why=WHY_DEAD)
        return _login("ok") if src.get("login_ok") else _login()
    if aid.startswith("pool:") and src.get("dead"):
        return _login("relogin", since=_any_time(src.get("status_at")), code=_vetted_code(src.get("status_reason")), why=WHY_DEAD,
                      command=_auth_add_command(profile, "anthropic"))
    if aid.startswith("env:") and src.get("failed_status") in (401, 403):  # an env key never renews: a refused read is a dead login (0.8.2)
        return _login("relogin", code=f"http_{src['failed_status']}", why=f"Usage check answered {src['failed_status']}", command=_auth_add_command(profile, "anthropic"))
    if aid.startswith(("xai:", "codex:")):  # A2: the same rules for SuperGrok and Codex rows; only a row that was READ or is dead has a verdict
        provider = "xai-oauth" if aid.startswith("xai:") else "openai-codex"
        if src.get("dead"):
            return _login("relogin", since=_any_time(src.get("status_at")), code=_vetted_code(src.get("status_reason")), why=WHY_DEAD, command=_auth_add_command(profile, provider))
        return _login("ok") if account.get("state") == "ok" or src.get("login_ok") else _login()
    hermes = aid.startswith(("pool:", "env:"))
    return _login("ok") if hermes and (account.get("state") == "ok" or src.get("login_ok")) else _login()


_NOUNS = {"anthropic": "Claude", "xai-oauth": "SuperGrok", "openai-codex": "Codex"}


def _sentence(text: Any) -> Any:
    """An account ``reason`` is one sentence that ends with a full stop (an app shows it before another sentence); None stays None."""
    if isinstance(text, str) and text.strip() and text.rstrip()[-1] not in ".!?":
        return text.rstrip() + "."
    return text


def _finish_accounts(profile: str, row: Dict[str, Any], now: float, failed: bool = False) -> None:
    """Give every account its ``login`` and drop the private ``_src``; then D2 on the Hermes and TeamClaude routes: the provider ``login`` is ``relogin`` only when EVERY
    account is dead, else ``expiring`` naming how many need a new login (an old app shows the dot and that line, never a false LOG IN). Only fresh
    verdicts count: an account that is ``stale`` or ``unknown`` is neither dead nor alive (its login is that of the newest read that answered, else
    ``unknown``). A failed read with no account that ever answered leaves the provider login ``unknown``, not ``ok``. Never raises."""
    accounts = row.get("accounts") or []
    try:
        for account in accounts:
            account["login"] = _account_login(profile, account, now)
        hermes = any(str(a["id"]).startswith(("pool:", "env:", "xai:", "codex:")) for a in accounts) and row["id"] in ("anthropic", "xai-oauth", "openai-codex")
        tc = row["id"] == "anthropic" and any(str(a["id"]).startswith("tc:") for a in accounts)
        listed = any((a.get("_src") or {}).get("listed") for a in accounts)
        if hermes or tc or listed:
            dead = [a for a in accounts if a["login"]["state"] == "relogin"]
            if dead and len(dead) == len(accounts):  # D2: relogin only when EVERY account is dead
                row["login"] = dict(dead[0]["login"])
            elif dead:  # one remedy per route: Hermes's `auth add`, or the dead account's own `teamclaude login`
                command = None if listed else _auth_add_command(profile, row["id"]) if hermes else (dead[0]["login"].get("command") or TEAMCLAUDE_DEFAULT_REMEDY)
                row["login"] = _login("expiring", why=f"{len(dead)} of {len(accounts)} {_NOUNS[row['id']]} accounts {'needs' if len(dead) == 1 else 'need'} a new login",
                                      command=command)
            elif hermes and row["login"]["state"] == "relogin" and any(a.get("state") == "ok" and a["login"]["state"] == "ok" for a in accounts):
                # A fresh read beats stock's quarantine marker (``last_auth_error.relogin_required`` next to empty ``tokens``): stock itself falls back to the live pool
                # rows, so a login that answered this poll is no LOG IN. The marker still counts when there is no account or none answered fresh.
                row["login"] = _login("ok")
            elif hermes and failed and row["login"]["state"] == "ok" and not any(a["login"]["state"] == "ok" for a in accounts):
                row["login"] = _login()
    except Exception:  # noqa: BLE001 - the per-account list is an addition
        pass
    for account in accounts:
        account.pop("_src", None)
        account["reason"] = _sentence(account.get("reason"))


def _warn_threshold(pid: str) -> Optional[float]:
    """``warn_used_percent`` of a row: a finite number clamped to 0..100, or None. Never raises: a Hermes without the policy, or a provider
    hook that blows up, is None (the threshold is a decoration, never a reason to lose the row)."""
    try:
        number = _number(_warn_percent(pid))
    except Exception:  # noqa: BLE001
        return None
    return _percent(number) if number is not None else None


def _load_ticket_meta() -> Any:
    """ticket_meta.py by path (the owner of our database), reusing sys.modules under this module's prefix."""
    import importlib.util

    name = _sibling_module_name("ticket_meta.py")
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ticket_meta.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


ticket_meta = _load_ticket_meta()  # bound once: a bot on another version of the plugin can put its own copy under this name later


_saved: Dict[Tuple[str, str], List[Any]] = {}  # (profile, provider) -> what ``_save_readings`` wrote last: an answer that only looked again has nothing new


def _save_readings(profile: str, pid: str, result: Dict[str, Any], now: float) -> None:
    """Keep the numbers of every account that was read well in ``quota_seen``, for ``account_state``. Runs after the read, so nothing slow happens while our database is
    locked. Old numbers (``stale``), a read cut at the deadline (it is a failure) and the "Usage limit" window (Hermes's mark, not a reading) are not saved. A database that
    cannot be written costs only the saving. An inherited account is filed under the default bot, whose it is."""
    try:
        found = []
        for account in result.get("accounts") or ():
            windows = [w for w in account["windows"] if w["id"] != "limit"] if account["state"] == "ok" else []
            if windows:
                as_of = int((_epoch(account["as_of"]) or now) * 1000)
                refs = [ticket_meta.account_ref(rid) for rid in (account.get("_src") or {}).get("rids") or () if rid] or [account["id"]]
                found += [("default" if account["inherited"] else profile, result.get("process_route") or pid, ref, json.dumps(windows), as_of) for ref in refs]
        if not found or _saved.get((profile, pid)) == found:
            return
        conn = ticket_meta.connect(wait_ms=SAVE_WAIT_MS)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(  # a slower process must not put older numbers over newer ones; a time from a clock that ran ahead does not count
                    "INSERT INTO quota_seen (profile, provider, account, windows, as_of) VALUES (?, ?, ?, ?, ?) ON CONFLICT(profile, provider, account) DO UPDATE "
                    "SET windows = excluded.windows, as_of = excluded.as_of WHERE as_of IS NULL OR as_of <= excluded.as_of OR as_of > " + str(int(now * 1000)), found)
        finally:
            conn.close()
        _saved[(profile, pid)] = found
    except Exception as exc:  # noqa: BLE001 - only the kind of error: its text can hold a path
        logger.warning("quota: the numbers were read but not saved (%s)", type(exc).__name__)


def _provider(profile: str, pid: str, refresh: bool, deadline: Optional[float] = None) -> Dict[str, Any]:
    key = (profile, pid)
    with _guard:
        entry = _entries.setdefault(key, _Entry())
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:  # one read of a provider at a time: a second caller waits and then finds it cached
        now = _clock()
        gone = entry.result is not None and entry.result["state"] == "not_connected"
        if not _reusable(entry, now, refresh, _safe_presence(pid) if gone else None):
            result = _safe_read(pid, profile, deadline=deadline)
            # Only a not_connected row needs the fingerprint, and only then is a local presence read made (never on a TeamClaude route: the Anthropic
            # pool is not touched there).
            seen = _safe_presence(pid) if result["state"] == "not_connected" else {}
            now = _clock()
            _save_readings(profile, pid, result, now)
            with _guard:
                _settle(entry, result, now)
                entry.presence = seen
        with _guard:
            row = _row(entry, now)
            result, failure, denied_since = entry.result, dict(entry.failure) if entry.failure else None, entry.denied_since
    row["warn_used_percent"] = _warn_threshold(pid)
    row["login"] = read_login(profile, pid, result, failure, denied_since, now)  # local reads only; outside the lock
    _finish_accounts(profile, row, now, bool(result and result["failed"]))
    return row


def _litellm_module() -> Any:
    """litellm.py by path (it reuses this module), reusing sys.modules; None when it cannot be loaded (then there is no LiteLLM row)."""
    import importlib.util

    name = _sibling_module_name("litellm.py")
    if name in sys.modules:
        return sys.modules[name]
    try:
        spec = importlib.util.spec_from_file_location(name, os.path.join(os.path.dirname(os.path.abspath(__file__)), "litellm.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001 - LiteLLM is an addition, never a reason to lose the subscription rows
        sys.modules.pop(name, None)
        return None


def _litellm_row(profile: str, refresh: bool, deadline: Optional[float] = None) -> Optional[Dict[str, Any]]:
    try:
        module = _litellm_module()
        return module.build_row(profile, refresh, deadline=deadline) if module is not None else None
    except Exception:  # noqa: BLE001
        return None


# What the readers import from Hermes. The first answer of a process would start these imports in several threads at the same moment, and Hermes then uses modules that
# another thread is still loading. Seen: a config with a ``${VAR}`` can't be read (an ``AttributeError``: it takes ``agent.secret_scope`` out of ``sys.modules``,
# hermes_cli/config_env_refs.py), and a list of logins looks empty (a ``KeyError``: ``hermes_cli.config`` drops a ``utils`` that lacks a name, stale_modules.py).
_HERMES_MODULES = ("hermes_constants", "hermes_cli.config", "hermes_cli.auth", "agent.secret_scope", "agent.account_usage", "agent.credential_pool", "providers",
                   "hermes_cli.auth_plugin_providers", "hermes_cli.auth_xai", "hermes_cli.auth_codex")
_import_lock = threading.Lock()
_imported: List[bool] = []


def _import_hermes() -> None:
    """Load ``_HERMES_MODULES`` once, one after another, before a reader thread starts. A module this Hermes doesn't have is its reader's business."""
    with _import_lock:
        if _imported:
            return
        for name in _HERMES_MODULES:
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001
                pass
        _imported.append(True)


def build_answer(profile: str, refresh: bool = False) -> Dict[str, Any]:
    """The D4 answer for ``profile`` (the one this process serves; the route checks that before it calls). The three providers, and the LiteLLM keys (0.9.0, A5),
    are read at the same time, so the slowest one bounds the call, not their sum. The ``litellm`` row comes AFTER the three subscription rows, and only when a key was detected.

    ONE deadline, ``QUOTA_TOTAL_SECONDS`` from now, is passed to every reader and into every request (each waits ``min(GET_TOTAL_SECONDS, deadline - now)``): a row whose
    turn comes after it is not asked (``stale`` with its old numbers and the fixed text ``TOO_SLOW``, or ``unknown`` if it was never read) and counts as attempted,
    so the 300 s floor stands and the next poll does not pile on."""
    deadline = time.monotonic() + QUOTA_TOTAL_SECONDS
    _import_hermes()
    with ThreadPoolExecutor(max_workers=len(PROVIDERS) + 1, thread_name_prefix="positronick-quota") as pool:
        # Each in its own copy of the caller's context, which holds the bot's home and secrets. Two threads can't run in one copy.
        futures = [pool.submit(contextvars.copy_context().run, _provider, profile, pid, refresh, deadline=deadline) for pid, _text in PROVIDERS]
        llm = pool.submit(contextvars.copy_context().run, _litellm_row, profile, refresh, deadline=deadline)
        rows = [future.result() for future in futures]
        extra = llm.result()
        if extra is not None:
            rows.append(extra)
    return {"profile": profile, "fetched_at": _iso(_clock()), "providers": rows}


# Lets dashboard/plugin_api.py tell this copy from a stale one held by a process that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
