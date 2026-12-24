"""Usage (v0.8, spec t_8e347a6f section U1): ``GET /usage``, the cost split and the top chats of the profile this route runs in.

Stock's analytics add up Hermes's price for every call, so a Claude Max or Codex subscription looks like API spend. This module reads the
profile's own ``state.db`` and says, per route, whether the traffic was **subscription**, **api** or **unknown** (spec D14), and ranks chats (D15).

Pure stdlib plus the sibling ``quota.py`` (loaded by path, like every helper here); no FastAPI and no Hermes import at module level.

READ ONLY, by construction:
* ``state.db`` is opened through a ``sqlite3`` URI with ``mode=ro`` plus ``PRAGMA query_only=1``, and the read is one deferred transaction that is
  rolled back and closed before the function returns: no ``VACUUM``, no WAL checkpoint, no lock held past the read.
* Never ``immutable=1``: it tells SQLite the file cannot change, and a Hermes writer that opens the store mid-read would then give a torn answer (old and
  new pages mixed) that is cached for 60 s. With ``mode=ro`` alone the read is a consistent snapshot. The db file and the ``-wal`` are never changed;
  SQLite may create or update the ``-shm`` read-lock index (any WAL reader, stock's too, does).

Billing of a row (D14, with the rules of Quota Q1b and Q2's reviews; nothing here calls a stock resolver, ``select()`` or a refresh):
1. ``subscription``: ``cost_status == "included"``, or ``billing_mode == "subscription_included"``, or provider ``openai-codex`` / ``xai-oauth``.
2. A loopback base URL with provider ``anthropic``: ``subscription`` when that origin is TeamClaude, else ``unknown``. Q1's cached answer for the
   origin is reused; else one ``GET <origin>/teamclaude/quota`` (only the literal ``127.0.0.1``, 2 s, no key, no redirect), at most once per 300 s per origin.
   Any other loopback route is ``unknown``.
3. ``anthropic`` with an empty or ``api.anthropic.com`` base URL: the profile's CURRENT credential decides, read locally by prefix only
   (``ANTHROPIC_TOKEN`` / ``ANTHROPIC_API_KEY`` from the environment or the profile's ``.env``: ``sk-ant-oat`` is ``subscription``, ``sk-ant-api`` is
   ``api``; else the persisted credential pool by its ``auth_type``; else ``unknown``). Claude Code's own credentials file is never read.
   Hermes does not record which credential a session used, so this applies today's credential to past rows.
4. ``api``: ``cost_status`` is ``estimated`` or ``actual``. 5. ``unknown`` otherwise.

Money: an ``api`` row is its ``actual_cost_usd`` when ``cost_status == "actual"``, else its ``estimated_cost_usd`` (``cost_kind`` ``estimated``);
``subscription`` and ``unknown`` rows are ``null``. No base URL, key, prefix, path or exception text ever reaches an answer: a route carries only
``host_kind`` (``default`` / ``loopback`` / ``other``).
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

CACHE_SECONDS = 60.0
TOP_CHATS = 20
MAX_ANCESTOR_ROUNDS = 64      # a parent chain this long is not a chat: stop walking
CHUNK = 500

SUBSCRIPTION_PROVIDERS = ("openai-codex", "xai-oauth")
ANTHROPIC_ENV = ("ANTHROPIC_TOKEN", "ANTHROPIC_API_KEY")  # the order of stock's resolver

# What the answer needs from the store (spec U1 "Schema check"); a missing one is named as ``table.column``.
REQUIRED: Dict[str, Tuple[str, ...]] = {
    "sessions": ("id", "source", "parent_session_id", "started_at", "ended_at", "end_reason", "title", "archived", "last_activity_at", "model", "api_call_count",
                 "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "billing_provider", "billing_base_url", "billing_mode",
                 "estimated_cost_usd", "actual_cost_usd", "cost_status"),
    "session_model_usage": ("session_id", "model", "billing_provider", "billing_base_url", "billing_mode", "task", "api_call_count",
                            "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
                            "estimated_cost_usd", "actual_cost_usd", "cost_status"),
}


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
    path = Path(__file__).resolve().parent / "quota.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


quota = _load_quota()


def _load_litellm():
    """litellm.py by path, reusing sys.modules under this module's prefix (plugin_api loads it first; this is for a caller that did not)."""
    name = _sibling_module_name("litellm.py")
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "litellm.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


litellm = _load_litellm()


class StateUnavailable(Exception):
    """The store cannot be read now (missing file, locked, malformed). Carries no path and no SQLite text."""


# -- test seams (module level; the defaults are the only code that touches Hermes or the disk outside the read) ---------------------
def _default_clock() -> float:
    return time.time()


def _default_state_db() -> str:
    """``<this process's Hermes home>/state.db``: the profile this route runs in (stock ``get_hermes_home``, else ``$HERMES_HOME``)."""
    try:
        from hermes_constants import get_hermes_home

        home = Path(get_hermes_home())
    except Exception:  # noqa: BLE001
        home = Path(os.environ.get("HERMES_HOME") or os.path.join(os.path.expanduser("~"), ".hermes"))
    return str(home / "state.db")


def _default_env_files() -> List[str]:
    return [str(Path(_default_state_db()).parent / ".env")]


def _default_pool_entries(pid: str) -> Any:
    """The persisted credential-pool rows of ``pid``, by stock ``hermes_cli.auth.read_credential_pool`` (a file read; NOT ``load_pool``, which can write)."""
    from hermes_cli.auth import read_credential_pool

    return read_credential_pool(pid)


_clock: Callable[[], float] = _default_clock
_state_db: Callable[[], str] = _default_state_db
_env_files: Callable[[], List[str]] = _default_env_files
_pool_entries: Callable[[str], Any] = _default_pool_entries


# -- helpers ------------------------------------------------------------------------------------------------------------------------
def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else 0.0


def _int(value: Any) -> int:
    return int(_num(value))


def _text(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def host_kind(base_url: Any) -> str:
    """``default`` (no base URL, or api.anthropic.com), ``loopback`` (127.x, localhost, ::1) or ``other``. Nothing of the URL is kept."""
    if not isinstance(base_url, str) or not base_url.strip():
        return "default"
    try:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
    except ValueError:
        return "other"
    if host == "api.anthropic.com":
        return "default"
    if host in ("localhost", "::1") or host == "127.0.0.1" or host.startswith("127."):
        return "loopback"
    return "other"


# -- the credential of the profile, by prefix only (rule 3) ------------------------------------------------------------------------
def _prefix_kind(value: Any) -> Optional[str]:
    """``subscription`` / ``api`` from the prefix of a key; the value itself is not kept and never leaves this function."""
    if not isinstance(value, str):
        return None
    text = value.strip().strip("\"'")
    if text.startswith("sk-ant-oat"):
        return "subscription"
    if text.startswith("sk-ant-api"):
        return "api"
    return None


def _env_value(name: str) -> str:
    """``name`` from the process environment, else from the profile's ``.env`` ('' when neither has it). Read only."""
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    for path in _env_files():
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    key, sep, rest = line.strip().partition("=")
                    if sep and key.removeprefix("export ").strip() == name and rest.strip().strip("\"'"):
                        return rest.strip().strip("\"'")
        except OSError:
            continue
    return ""


def credential_kind() -> Optional[str]:
    """What the profile's current Anthropic credential is: ``subscription``, ``api`` or None. Local, non-refreshing reads only."""
    for name in ANTHROPIC_ENV:
        value = _env_value(name)
        if value:
            # The first variable that is set decides. A key with no known prefix (TeamClaude's ``cc-`` proxy key, any other proxy key) is NOT classified
            # and does NOT fall through to the pool: stock seeds ``env:<NAME>`` pool rows for every env key with a default ``auth_type`` of ``api_key``.
            return _prefix_kind(value)
    try:
        rows = _pool_entries("anthropic")
    except Exception:  # noqa: BLE001 - an unreadable pool says nothing
        return None
    kinds = set()
    for row in rows if isinstance(rows, (list, tuple)) else ():
        source = _text(row.get("source") if isinstance(row, dict) else getattr(row, "source", None))
        if source.startswith("env:"):  # stock's default for an env key (credential_pool.py :2634-2637), not a type that was recorded
            continue
        auth = _text(row.get("auth_type") if isinstance(row, dict) else getattr(row, "auth_type", None))
        if auth == "oauth":
            kinds.add("subscription")
        elif auth == "api_key":
            kinds.add("api")
    return kinds.pop() if len(kinds) == 1 else None  # no entry, no recorded type, or two types: not known


# -- TeamClaude (rule 2) -----------------------------------------------------------------------------------------------------------
def _probe_teamclaude(origin: str) -> bool:
    """One ``GET <origin>/teamclaude/quota`` through Q1's reader (2 s, no key, no redirect). True only for a 200 with an ``aggregate`` object."""
    try:
        payload = quota._get_json(origin + "/teamclaude/quota", {"Accept": "application/json"}, quota.TEAMCLAUDE_TIMEOUT, quota.TEAMCLAUDE_MAX_BYTES)
    except Exception:  # noqa: BLE001 - a refusal, a timeout, a non-JSON answer: not TeamClaude
        return False
    return isinstance(payload, dict) and isinstance(payload.get("aggregate"), dict)


def teamclaude_confirmed(profile: str, base_url: Any) -> bool:
    """Is ``base_url`` a TeamClaude origin? Only the literal ``127.0.0.1`` is ever asked (Q1's ``_loopback_origin``: ``localhost``, ``::1``, any other
    host and userinfo give None, with no request). Q1's cached good read of that origin answers first. Else the ONE 300 s floor per origin that ``/quota``
    and ``/usage`` share (``quota.claim_teamclaude_attempt``, success or failure): inside it no request is made and the last attempt's answer stands
    (``unknown`` when it was not a good one); outside it one probe."""
    found = quota._loopback_origin(base_url)
    if found is None:
        return False
    origin, hostport = found
    if quota.teamclaude_confirmed(profile, hostport):
        return True
    claimed, last_answer = quota.claim_teamclaude_attempt(origin)
    if not claimed:
        return last_answer is True
    answer = _probe_teamclaude(origin)
    quota.note_teamclaude_result(origin, answer)
    return answer


class _Judge:
    """D14 for one build: the credential and every origin are decided at most once."""

    def __init__(self, profile: str) -> None:
        self.profile = profile
        self._credential: Tuple[bool, Optional[str]] = (False, None)
        self._origins: Dict[str, bool] = {}
        self._keys: Optional[Dict[str, str]] = None

    def credential(self) -> Optional[str]:
        if not self._credential[0]:
            self._credential = (True, credential_kind())
        return self._credential[1]

    def teamclaude(self, base_url: str) -> bool:
        if base_url not in self._origins:
            self._origins[base_url] = teamclaude_confirmed(self.profile, base_url)
        return self._origins[base_url]

    def load_litellm_keys(self) -> None:
        """D13: the detected LiteLLM keys, by normalised base URL, from ``litellm``'s cache ONLY: no request, no config read. ``/quota`` does the fetch (its 300 s floor
        per candidate), so a slow LiteLLM never slows ``/usage``; before the first ``/quota`` the rows carry no ``litellm_key`` and they get it on the next poll."""
        try:
            self._keys = litellm.keys_by_base_url(self.profile)
        except Exception:  # noqa: BLE001 - a field of the answer, never a reason to lose it
            self._keys = {}

    def litellm_key(self, base_url: Any) -> Optional[str]:
        """The account id of the detected key whose base URL equals this row's normalised ``billing_base_url``, else None. Provider names are never compared; an
        empty base URL is never merged. No request."""
        url = litellm.normalise_base_url(base_url)
        return (self._keys or {}).get(url) if url else None

    def billing(self, provider: Any, base_url: Any, mode: Any, status: Any) -> str:
        provider, mode, status = _text(provider), _text(mode), _text(status)
        if status == "included" or mode == "subscription_included" or provider in SUBSCRIPTION_PROVIDERS:
            return "subscription"
        kind = host_kind(base_url)
        if provider == "anthropic" and kind == "loopback":
            return "subscription" if self.teamclaude(str(base_url)) else "unknown"
        if provider == "anthropic" and kind == "default":
            return self.credential() or "unknown"
        if kind == "loopback":  # any other proxy on this machine: Hermes cannot say what it bills
            return "unknown"
        return "api" if status in ("estimated", "actual") else "unknown"


def _money(billing: str, status: Any, estimated: Any, actual: Any) -> Tuple[Optional[float], Optional[str]]:
    """``(cost_usd, cost_kind)`` of one row: only an ``api`` row has a price, and only when Hermes priced it."""
    if billing != "api":
        return None, None
    status = _text(status)
    if status == "actual":
        return _num(actual), "actual"
    if status == "estimated":
        return _num(estimated), "estimated"
    return None, None


# -- the read ---------------------------------------------------------------------------------------------------------------------
def _connect(path: str) -> sqlite3.Connection:
    """The one way ``state.db`` is opened: read only (see the module text). Raises StateUnavailable without a path or SQLite text."""
    if not os.path.isfile(path):
        raise StateUnavailable("no state.db")
    uri = Path(path).resolve().as_uri() + "?mode=ro"  # never ``immutable=1``: a writer that starts mid-read would give a torn answer (old and new pages mixed)
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0, isolation_level=None)
        conn.execute("PRAGMA query_only=1")
        return conn
    except sqlite3.Error:
        raise StateUnavailable("state.db cannot be opened") from None


def _missing(conn: sqlite3.Connection) -> List[str]:
    missing = []
    for table, columns in REQUIRED.items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing.extend(f"{table}.{name}" for name in columns if name not in have)
    return missing


_ROUTE_SQL = """
SELECT date(s.started_at, 'unixepoch', 'localtime'), u.model, u.billing_provider, u.billing_base_url, u.billing_mode, u.cost_status,
       SUM(u.input_tokens), SUM(u.output_tokens), SUM(u.cache_read_tokens), SUM(u.cache_write_tokens), SUM(u.reasoning_tokens),
       SUM(u.api_call_count), COUNT(DISTINCT u.session_id), SUM(u.estimated_cost_usd), SUM(u.actual_cost_usd)
FROM session_model_usage u JOIN sessions s ON s.id = u.session_id
WHERE s.started_at > ? AND u.task = ''
GROUP BY 1, u.model, u.billing_provider, u.billing_base_url, u.billing_mode, u.cost_status
"""

# A session with no usage row of its own (task '', written before the table existed, or by a store that never filled it) is counted from its own columns,
# so the totals equal stock's analytics (``FROM sessions WHERE started_at > ?``) for any ``days``. Same shape as ``_ROUTE_SQL``.
_LEGACY_SQL = """
SELECT date(s.started_at, 'unixepoch', 'localtime'), s.model, s.billing_provider, s.billing_base_url, s.billing_mode, s.cost_status,
       SUM(s.input_tokens), SUM(s.output_tokens), SUM(s.cache_read_tokens), SUM(s.cache_write_tokens), SUM(s.reasoning_tokens),
       SUM(s.api_call_count), COUNT(DISTINCT s.id), SUM(s.estimated_cost_usd), SUM(s.actual_cost_usd)
FROM sessions s
WHERE s.started_at > ? AND NOT EXISTS (SELECT 1 FROM session_model_usage u WHERE u.session_id = s.id AND u.task = '')
GROUP BY 1, s.model, s.billing_provider, s.billing_base_url, s.billing_mode, s.cost_status
"""


def _by_route_and_day(conn: sqlite3.Connection, cutoff: float, judge: _Judge) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    routes: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    days: Dict[str, Dict[str, Any]] = {}
    rows = list(conn.execute(_ROUTE_SQL, (cutoff,))) + list(conn.execute(_LEGACY_SQL, (cutoff,)))
    for (day, model, provider, base_url, mode, status, t_in, t_out, t_cache, t_cw, t_reason, calls, sessions, est, act) in rows:
        billing = judge.billing(provider, base_url, mode, status)
        cost, kind = _money(billing, status, est, act)
        tokens = _int(t_in) + _int(t_out)
        llm_key = judge.litellm_key(base_url)  # 0.9.0 (A5, D13): rows of one detected LiteLLM key by base URL stay apart from the rest and carry that key's account id
        route = routes.setdefault((str(model or ""), _text(provider), billing, llm_key or ""), {
            "model": str(model or ""), "provider": _text(provider), "billing": billing, "host_kind": "default", "_best": -1,
            "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "reasoning": 0}, "api_calls": 0, "sessions": 0,
            "cost_usd": None, "cost_kind": None, **({"litellm_key": llm_key} if llm_key else {})})
        for name, value in (("input", t_in), ("output", t_out), ("cache_read", t_cache), ("cache_write", t_cw), ("reasoning", t_reason)):
            route["tokens"][name] += _int(value)
        route["api_calls"] += _int(calls)
        route["sessions"] += _int(sessions)
        if tokens > route["_best"]:  # the host kind of the biggest group names the route
            route["_best"], route["host_kind"] = tokens, host_kind(base_url)
        if kind is not None:
            route["cost_usd"] = (route["cost_usd"] or 0.0) + (cost or 0.0)
            route["cost_kind"] = "estimated" if route["cost_kind"] == "estimated" or kind == "estimated" else "actual"
        entry = days.setdefault(str(day), {"day": str(day), "api_cost_usd": 0.0, "cost_kind": None, "subscription_tokens": 0, "api_tokens": 0, "unknown_tokens": 0})
        entry[f"{billing}_tokens"] += tokens
        entry["api_cost_usd"] += cost or 0.0
        if kind is not None:  # the route rule, per day: any estimated priced row makes the day estimated; no priced row leaves it null
            entry["cost_kind"] = "estimated" if entry["cost_kind"] == "estimated" or kind == "estimated" else "actual"
    by_route = []
    for route in sorted(routes.values(), key=lambda r: (-(r["tokens"]["input"] + r["tokens"]["output"]), r["model"], r["provider"], r["billing"], r.get("litellm_key", ""))):
        route.pop("_best")
        if route["cost_usd"] is not None:
            route["cost_usd"] = round(route["cost_usd"], 6)
        by_route.append(route)
    by_day = [{**entry, "api_cost_usd": round(entry["api_cost_usd"], 6)} for _day, entry in sorted(days.items())]
    return by_route, by_day


_SESSION_COLS = ("id, source, parent_session_id, started_at, ended_at, end_reason, title, archived, last_activity_at, input_tokens, output_tokens, "
                 "cache_read_tokens, billing_provider, billing_base_url, billing_mode, estimated_cost_usd, actual_cost_usd, cost_status")
_SESSION_KEYS = tuple(part.strip() for part in _SESSION_COLS.split(","))


def _session(row: Tuple[Any, ...]) -> Dict[str, Any]:
    return dict(zip(_SESSION_KEYS, row))


def _is_compression_edge(child: Dict[str, Any], parent: Dict[str, Any]) -> bool:
    """Stock's continuation rule (hermes_cli/web_routers/sessions.py :304-311, v0.23.6 and v1.0.3): the parent ended with ``compression`` and the child
    started at or after that moment."""
    return (parent["end_reason"] == "compression" and parent["ended_at"] is not None and child["started_at"] is not None
            and child["started_at"] >= parent["ended_at"])


def _fetch_ancestors(conn: sqlite3.Connection, known: Dict[str, Any]) -> None:
    """Add to ``known`` every ancestor (by ``parent_session_id``) of the sessions it holds: a chat whose root started before the window still has a root."""
    for _round in range(MAX_ANCESTOR_ROUNDS):
        wanted = sorted({s["parent_session_id"] for s in known.values() if s["parent_session_id"] and s["parent_session_id"] not in known})
        if not wanted:
            return
        for start in range(0, len(wanted), CHUNK):
            part = wanted[start:start + CHUNK]
            marks = ",".join("?" * len(part))
            for row in conn.execute(f"SELECT {_SESSION_COLS} FROM sessions WHERE id IN ({marks})", part):
                known[row[0]] = _session(row)
        known.update({pid: None for pid in wanted if pid not in known})  # a parent that is gone: stop there


def _root_of(sid: str, known: Dict[str, Any]) -> str:
    """D15: a subagent session belongs to the chat of its parent; a session whose parent ended with ``compression`` before it started is that
    parent's continuation; anything else (a cron run, a plain child) is a chat of its own. The walk is bounded: a cycle ends it."""
    seen = set()
    current = sid
    while current not in seen:
        seen.add(current)
        session = known.get(current)
        parent = known.get(session["parent_session_id"]) if session and session["parent_session_id"] else None
        if session is None or parent is None:
            return current
        if session["source"] == "subagent" or _is_compression_edge(session, parent):
            current = parent["id"]
            continue
        return current
    return sid


_USAGE_SQL = """
SELECT u.session_id, u.billing_provider, u.billing_base_url, u.billing_mode, u.cost_status,
       u.input_tokens, u.output_tokens, u.cache_read_tokens, u.estimated_cost_usd, u.actual_cost_usd
FROM session_model_usage u JOIN sessions s ON s.id = u.session_id
WHERE s.started_at > ? AND u.task = ''
"""


def _top_chats(conn: sqlite3.Connection, cutoff: float, judge: _Judge) -> List[Dict[str, Any]]:
    known: Dict[str, Any] = {}
    window: List[str] = []
    for row in conn.execute(f"SELECT {_SESSION_COLS} FROM sessions WHERE started_at > ?", (cutoff,)):
        known[row[0]] = _session(row)
        window.append(row[0])
    _fetch_ancestors(conn, known)
    rows_of: Dict[str, List[Tuple[Any, ...]]] = {}
    for row in conn.execute(_USAGE_SQL, (cutoff,)):
        rows_of.setdefault(row[0], []).append(row[1:])
    chats: Dict[str, Dict[str, Any]] = {}
    for sid in window:
        session = known[sid]
        root = _root_of(sid, known)
        chat = chats.setdefault(root, {"t_in": 0, "t_out": 0, "cache": 0, "helpers": 0, "by_billing": {}, "cost": None, "last": 0.0})
        if session["source"] == "subagent" and root != sid:
            chat["helpers"] += 1
        # The tokens of a session are its usage rows (task ''): the same source as by_route. A session without any (written before the table) is its own row.
        usage = rows_of.get(sid) or [(session["billing_provider"], session["billing_base_url"], session["billing_mode"], session["cost_status"],
                                      session["input_tokens"], session["output_tokens"], session["cache_read_tokens"],
                                      session["estimated_cost_usd"], session["actual_cost_usd"])]
        for provider, base_url, mode, status, t_in, t_out, t_cache, est, act in usage:
            billing = judge.billing(provider, base_url, mode, status)
            chat["t_in"] += _int(t_in)
            chat["t_out"] += _int(t_out)
            chat["cache"] += _int(t_cache)
            chat["by_billing"][billing] = chat["by_billing"].get(billing, 0) + _int(t_in) + _int(t_out)
            cost, _kind = _money(billing, status, est, act)
            if cost is not None:
                chat["cost"] = (chat["cost"] or 0.0) + cost
        chat["last"] = max(chat["last"], _num(session["last_activity_at"]), _num(session["ended_at"]), _num(session["started_at"]))
    top = sorted(chats.items(), key=lambda item: (-(item[1]["t_in"] + item[1]["t_out"]), -_num((known.get(item[0]) or {}).get("started_at")), item[0]))
    answer = []
    for root, chat in top[:TOP_CHATS]:
        head = known.get(root) or {}
        billing = max(chat["by_billing"].items(), key=lambda item: (item[1], item[0]))[0] if chat["by_billing"] else "unknown"
        answer.append({
            "id": root, "title": head.get("title") if isinstance(head.get("title"), str) and head.get("title").strip() else None,
            "source": head.get("source") or "", "tokens_in": chat["t_in"], "tokens_out": chat["t_out"], "cache_read": chat["cache"],
            "helpers": chat["helpers"], "billing": billing, "cost_usd": round(chat["cost"], 6) if chat["cost"] is not None else None,
            "started_at": _iso(head["started_at"]) if isinstance(head.get("started_at"), (int, float)) else None,
            "last_active_at": _iso(chat["last"]) if chat["last"] > 0 else None, "archived": bool(head.get("archived")),
        })
    return answer


def compute(profile: str, days: int) -> Dict[str, Any]:
    """The answer for ``profile`` and ``days`` straight from the store (no cache). Raises StateUnavailable when the store cannot be read."""
    now = _clock()
    judge = _Judge(profile)
    judge.load_litellm_keys()
    conn = _connect(_state_db())
    try:
        try:
            conn.execute("BEGIN")  # one deferred read transaction: the three lists describe the same moment
            missing = _missing(conn)
            if missing:
                return {"ok": False, "error": "unsupported_schema", "missing": missing}
            cutoff = now - days * 86400
            by_route, by_day = _by_route_and_day(conn, cutoff, judge)
            top_chats = _top_chats(conn, cutoff, judge)
        except sqlite3.Error:
            raise StateUnavailable("state.db cannot be read") from None
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
    finally:
        conn.close()
    return {"ok": True, "profile": profile, "days": days, "fetched_at": _iso(now), "by_route": by_route, "by_day": by_day, "top_chats": top_chats}


# -- the cache: 60 s per (profile, days) -------------------------------------------------------------------------------------------
_cache: Dict[Tuple[str, int], Tuple[float, Dict[str, Any]]] = {}
_build_lock = threading.Lock()


def reset() -> None:
    """Forget everything (tests)."""
    with _build_lock:
        _cache.clear()


def build_answer(profile: str, days: int) -> Dict[str, Any]:
    """Cached for 60 s per ``(profile, days)``. A store that cannot be read raises StateUnavailable and is never cached."""
    key = (profile, days)
    with _build_lock:  # one build at a time: a second caller waits and finds the answer cached
        now = _clock()
        hit = _cache.get(key)
        if hit is not None and 0 <= now - hit[0] < CACHE_SECONDS:
            return hit[1]
        answer = compute(profile, days)
        _cache[key] = (now, answer)
        return answer


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
