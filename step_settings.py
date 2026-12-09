"""Plugin-owned step settings (Conduit CD0): switches for the board digest, the step journal and the step cap, plus the run-kind helper.

This card is storage, validation, the read path and two helpers. No hook uses it yet: the digest, the journal and the cap (later cards)
call :func:`effective` and :func:`run_kind`.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals at module load. The database is the same file ticket meta, pins and the proxy
settings use, ``<root home>/plugin-data/positronick/data.db``; the schema and its migration chain live in ``ticket_meta.py`` (v6 adds
``step_settings``), so any module can open a database another created. ``ticket_meta.py`` is loaded by file path (Hermes loads a plugin's
modules outside a package) under the name the other modules use, so all of them share one module object and one ``ConflictError``.

Scopes and inheritance, like ``proxy_settings``:
    ``global``        the default for every bot
    ``bot:<profile>`` one bot's override
A NULL column means "inherit": a bot inherits global, global inherits :data:`DEFAULTS`. A ``false`` that GLOBAL set on ``digest``,
``journal`` or ``cap`` is a kill switch no bot row can switch back on (a ``false`` that is only the built-in default can be).

Failing safe: :func:`effective` runs inside Hermes hooks. When the settings cannot be read (database locked, table missing, bad path) it
answers with all three features OFF and an ``error`` text, which is stock Hermes behaviour. It never raises and never answers "on" by
accident. :func:`run_kind` answers ``"worker"`` whenever it cannot tell, and a worker run is never digested and never capped.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_NAME = "positronick"

DEFAULTS: Dict[str, Any] = {
    "digest": True,
    "journal": False,
    "cap": False,
    "cap_steps": 12,
    "board": None,
    "handoff_mode": "park",
    "handoff_assignee": None,
}
_PUBLIC_FIELDS = tuple(DEFAULTS)
_BOOL_FIELDS = ("digest", "journal", "cap")  # a global false on one of these is a kill switch
HANDOFF_MODES = ("park", "triage", "start")
CAP_STEPS_MIN = 3
CAP_STEPS_MAX = 50

_SCOPE_RE = re.compile(r"^bot:[A-Za-z0-9_.-]{1,64}$")
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

CACHE_TTL_SECONDS = 2.0
_READ_TIMEOUT_SECONDS = 0.0  # no busy wait: a store another process holds exclusively must not stall a tool call (CD0b)
_READ_RETRY_SECONDS = 0.005  # one short retry: a burst of parallel cold readers can trip a transient lock (CD0c)


def _load_ticket_meta():
    """Load ticket_meta.py by path (same module name and path as the dashboard and the other helpers)."""
    name = "positronick_ticket_meta"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "ticket_meta.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_ticket_meta()
ConflictError = ticket_meta.ConflictError


# -- location / schema ------------------------------------------------------------------------------------------------
def db_path() -> Path:
    """``<root home>/plugin-data/positronick/data.db``; the ROOT home, never the active profile's."""
    return ticket_meta.db_path()


def connect() -> sqlite3.Connection:
    """The shared connection: ticket_meta owns the WAL setup and the schema migration chain."""
    return ticket_meta.connect()


@contextmanager
def _connection():
    conn = connect()
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()


def init_db(conn: Optional[sqlite3.Connection] = None) -> None:
    """Create/upgrade the shared schema (ticket_meta v6). Idempotent."""
    ticket_meta.init_db(conn)


# -- validation -------------------------------------------------------------------------------------------------------
def validate_scope(value: Any) -> str:
    if value == "global":
        return "global"
    if isinstance(value, str) and _SCOPE_RE.fullmatch(value):
        return value
    raise ValueError("scope must be 'global' or 'bot:<profile>' with a profile name of 1-64 "
                     "letters, digits, '.', '_' or '-'.")


def _validate_bool(value: Any, name: str) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(f"{name} must be true, false or null.")


def validate_cap_steps(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not CAP_STEPS_MIN <= value <= CAP_STEPS_MAX:
        raise ValueError(f"cap_steps must be an integer from {CAP_STEPS_MIN} to {CAP_STEPS_MAX}, or null.")
    return value


def validate_board(value: Any) -> Optional[str]:
    """None/"" -> None (stock resolution); otherwise a board slug, as ticket_meta spells it."""
    if value is None or value == "":
        return None
    return ticket_meta.validate_board(value)


def validate_handoff_mode(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or value not in HANDOFF_MODES:
        raise ValueError(f"handoff_mode must be one of {', '.join(HANDOFF_MODES)}, or null.")
    return value


def validate_handoff_assignee(value: Any) -> Optional[str]:
    """None/"" -> None (this bot's own profile); otherwise a profile name."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _PROFILE_RE.fullmatch(value):
        raise ValueError("handoff_assignee must be a profile name of 1-64 letters, digits, '.', '_' or '-', or null.")
    return value


def normalize_updates(updates: Any) -> Dict[str, Any]:
    """Validate a partial update and return database values (bools as 0/1, None clears to inherit).

    Only the keys present are returned. Unknown fields are rejected; a key mapped to None clears the column back to "inherit".
    """
    if not isinstance(updates, dict):
        raise ValueError("the update must be a JSON object.")
    unknown = sorted(set(updates) - set(_PUBLIC_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}. Allowed: {', '.join(_PUBLIC_FIELDS)}.")
    clean: Dict[str, Any] = {}
    for key, raw in updates.items():
        if key in _BOOL_FIELDS:
            value = _validate_bool(raw, key)
            clean[key] = None if value is None else int(value)
        elif key == "cap_steps":
            clean[key] = validate_cap_steps(raw)
        elif key == "board":
            clean[key] = validate_board(raw)
        elif key == "handoff_mode":
            clean[key] = validate_handoff_mode(raw)
        elif key == "handoff_assignee":
            clean[key] = validate_handoff_assignee(raw)
    return clean


def _validate_if_updated_at(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("if_updated_at must be the integer updated_at of the row you read, or null.")
    return value


# -- helpers ----------------------------------------------------------------------------------------------------------
def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _settings(row: sqlite3.Row) -> Dict[str, Any]:
    result: Dict[str, Any] = {"scope": row["scope"]}
    for field in _PUBLIC_FIELDS:
        value = row[field]
        result[field] = (None if value is None else bool(value)) if field in _BOOL_FIELDS else value
    result["updated_at"] = int(row["updated_at"])
    result["updated_by"] = row["updated_by"]
    return result


# -- reads / writes ---------------------------------------------------------------------------------------------------
def get_settings(scope: Any) -> Optional[Dict[str, Any]]:
    """The raw row of *scope* (nulls kept), or None when it was never set."""
    scope = validate_scope(scope)
    with _connection() as conn:
        row = conn.execute("SELECT * FROM step_settings WHERE scope = ?", (scope,)).fetchone()
    return None if row is None else _settings(row)


def put_settings(scope: Any, updates: Any, *, if_updated_at: Any = None,
                 updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Apply a partial update. Raises ValueError on bad input, ConflictError on a stale precondition."""
    scope = validate_scope(scope)
    clean = normalize_updates(updates)
    expected = _validate_if_updated_at(if_updated_at)
    with _connection() as conn:
        # Take the write lock BEFORE reading the row, so two writers cannot both pass the precondition.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM step_settings WHERE scope = ?", (scope,)).fetchone()
        if expected is not None:
            if row is None:
                raise ConflictError("There are no step settings for that scope yet.", None)
            if int(row["updated_at"]) != expected:
                raise ConflictError("The step settings changed since you read them.", _settings(row))
        now = _now_ms()
        if row is None:
            values = {field: clean.get(field) for field in _PUBLIC_FIELDS}
            conn.execute(
                "INSERT INTO step_settings (scope, digest, journal, cap, cap_steps, board, handoff_mode, "
                "handoff_assignee, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (scope, *(values[field] for field in _PUBLIC_FIELDS), now, updated_by),
            )
        else:
            merged = {field: (clean[field] if field in clean else row[field]) for field in _PUBLIC_FIELDS}
            now = max(now, int(row["updated_at"]) + 1)
            conn.execute(
                "UPDATE step_settings SET digest = ?, journal = ?, cap = ?, cap_steps = ?, board = ?, handoff_mode = ?, "
                "handoff_assignee = ?, updated_at = ?, updated_by = ? WHERE scope = ?",
                (*(merged[field] for field in _PUBLIC_FIELDS), now,
                 updated_by if updated_by is not None else row["updated_by"], scope),
            )
        stored = conn.execute("SELECT * FROM step_settings WHERE scope = ?", (scope,)).fetchone()
    return _settings(stored)


def delete_settings(scope: Any) -> bool:
    """Delete one scope's row. True when a row was removed."""
    scope = validate_scope(scope)
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute("DELETE FROM step_settings WHERE scope = ?", (scope,))
        return cursor.rowcount > 0


def list_settings() -> Dict[str, Any]:
    """``{"global": row|None, "bots": {name: row}}``."""
    with _connection() as conn:
        rows = conn.execute("SELECT * FROM step_settings ORDER BY scope").fetchall()
    result: Dict[str, Any] = {"global": None, "bots": {}}
    for row in rows:
        item = _settings(row)
        if row["scope"] == "global":
            result["global"] = item
        elif row["scope"].startswith("bot:"):
            result["bots"][row["scope"][4:]] = item
    return result


# -- effective settings (hot path) ------------------------------------------------------------------------------------
# effective() will run inside Hermes hooks, so: ONE read-only connection per refresh (global and bot row together), the answer (or the
# failure) cached per process for CACHE_TTL_SECONDS, and no schema work. Writes do not clear the cache; a change is visible within two
# seconds, which is the documented behaviour.
_clock = time.monotonic
_cache: Dict[Tuple[str, ...], Tuple[float, Optional[Dict[str, Optional[Dict[str, Any]]]], Optional[str]]] = {}
_refill_lock = threading.Lock()  # single flight: one thread refills a cold/expired cache, the rest wait for its result (CD0c)


def reset_cache() -> None:
    """Drop the per-process cache (tests, and after a write that must be seen immediately)."""
    _cache.clear()


def _read_rows(scopes: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    """The raw rows of *scopes* through a READ-ONLY connection (no schema script, no commit, no busy wait).

    No database file yet means nothing was ever stored (every row None). A database without the table (a v5 database that no v6
    process has migrated yet) raises: the caller treats that as "cannot read", i.e. all three features OFF. A store another process
    holds locked raises at once: this read runs inside every tool call of every bot, so it must not wait (CD0b). A burst of parallel
    cold readers can still trip a TRANSIENT "database is locked"/"busy"; that one case sleeps :data:`_READ_RETRY_SECONDS` and reads
    once more, with the timeout still 0 (CD0c). A second failure raises as before, so it reads as OFF.
    """
    try:
        return _read_rows_once(scopes)
    except sqlite3.OperationalError as exc:
        text = str(exc).lower()
        if "locked" not in text and "busy" not in text:
            raise
        time.sleep(_READ_RETRY_SECONDS)
        return _read_rows_once(scopes)


def _read_rows_once(scopes: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    path = db_path()
    if not path.exists():
        return {scope: None for scope in scopes}
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_READ_TIMEOUT_SECONDS)
    try:
        conn.row_factory = sqlite3.Row
        marks = ", ".join("?" for _ in scopes)
        found = {row["scope"]: _settings(row)
                 for row in conn.execute(f"SELECT * FROM step_settings WHERE scope IN ({marks})", scopes)}
    finally:
        conn.close()
    return {scope: found.get(scope) for scope in scopes}


def _cached_rows(scopes: Tuple[str, ...], stamp: float) -> Dict[str, Optional[Dict[str, Any]]]:
    """The cached rows of *scopes*, read once when the cache is cold or expired instead of once per caller (single flight, CD0c).

    Twelve tool calls arriving at once used to read the same cold key twelve times and collide ("database is locked"), and every
    loser answered all three switches OFF. Now the first caller reads under :data:`_refill_lock` and the others wait for that one
    read and use its result; the lock covers one read plus its one short retry, never a retry loop.
    """
    entry = _cache.get(scopes)
    if entry is None or stamp - entry[0] >= CACHE_TTL_SECONDS:
        with _refill_lock:
            entry = _cache.get(scopes)  # another thread may have refilled while this one waited
            if entry is None or stamp - entry[0] >= CACHE_TTL_SECONDS:
                try:
                    entry = (stamp, _read_rows(list(scopes)), None)
                except Exception as exc:  # noqa: BLE001 - cached too: a locked database must not stall every hook call
                    entry = (stamp, None, _short_error(exc))
                _cache[scopes] = entry
    if entry[1] is None:
        raise RuntimeError(entry[2])
    return entry[1]


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text[:200]


def _off(error: str) -> Dict[str, Any]:
    """What an unreadable settings store means: digest, journal and cap are all OFF (stock behaviour)."""
    result = dict(DEFAULTS)
    for field in _BOOL_FIELDS:
        result[field] = False
    result["source"] = {field: "default" for field in _PUBLIC_FIELDS}
    result["error"] = error
    result["digest_active"] = False
    return result


def _digest_active(settings: Dict[str, Any]) -> bool:
    """CD7: the board digest runs for a bot only with its switch on AND a board chosen. Derived, never stored."""
    return settings.get("digest") is True and bool(settings.get("board"))


def effective(profile: Optional[str] = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The settings a bot should use: default < global < bot:<profile>. Never raises.

    ``source`` says where each field came from. A ``false`` that global set on ``digest``, ``journal`` or ``cap`` is a kill switch: a
    bot row with ``true`` cannot switch it back on. A bot can still opt out when global is on, and can opt in over a built-in ``false``.
    On any error the three switches are ``False`` and a short ``error`` is added. A profile name that is not a valid scope has no row of
    its own; it simply gets the global settings. ``digest_active`` (CD7, derived, never stored) is ``digest`` and a chosen ``board``: with
    no board the digest is idle even when ``digest`` is true.
    """
    try:
        stamp = _clock() if now is None else float(now)
        bot_scope = None
        if profile is not None:
            try:
                bot_scope = validate_scope(f"bot:{profile}")
            except ValueError:
                bot_scope = None
        rows = _cached_rows(("global", bot_scope) if bot_scope else ("global",), stamp)
        global_row = rows.get("global")
        bot_row = rows.get(bot_scope) if bot_scope else None
        result: Dict[str, Any] = {}
        source: Dict[str, str] = {}
        for field in _PUBLIC_FIELDS:
            value = DEFAULTS[field]
            origin = "default"
            if global_row is not None and global_row[field] is not None:
                value = global_row[field]
                origin = "global"
            killed = field in _BOOL_FIELDS and origin == "global" and value is False
            if bot_row is not None and bot_row[field] is not None and not killed:
                value = bot_row[field]
                origin = "bot"
            result[field] = value
            source[field] = origin
        result["source"] = source
        result["digest_active"] = _digest_active(result)
        return result
    except Exception as exc:  # noqa: BLE001 - a settings read must never break a hook, and must never mean "on"
        return _off(_short_error(exc))


# -- run kind (D4) ----------------------------------------------------------------------------------------------------
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def run_kind() -> str:
    """``"chat"`` only when nothing says this run is a kanban worker, a cron job or a delegated child; otherwise ``"worker"``.

    Four signals, all must be clear: ``HERMES_KANBAN_TASK`` is empty (the dispatcher sets it for every worker, and the in-process
    adopted worker too); the session source is not ``kanban``; ``HERMES_CRON_SESSION`` is not truthy; and the run is not a
    ``delegate_task`` child. If any read raises, an ImportError included, the answer is ``"worker"``: a worker run is never capped and
    never digested, so an unreadable signal can never hit a worker.
    """
    try:
        if os.environ.get("HERMES_KANBAN_TASK", "").strip():
            return "worker"
        session_env = importlib.import_module("gateway.session_context").get_session_env
        if str(session_env("HERMES_SESSION_SOURCE", "") or "").strip().lower() == "kanban":
            return "worker"
        if str(session_env("HERMES_CRON_SESSION", "") or "").strip().lower() in _TRUTHY:
            return "worker"
        if importlib.import_module("agent.delegation_context").is_delegated_child_context():
            return "worker"
        return "chat"
    except BaseException as exc:  # noqa: BLE001 - cannot tell means worker; only a real interrupt passes
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        return "worker"


# -- profile name (D5) ------------------------------------------------------------------------------------------------
def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def profile_name() -> str:
    """The bot's profile: the dispatcher's env when it says, else the session's own home (<root>/profiles/<name>).

    A chat session on the attached gateway has no HERMES_PROFILE* env (found in the dev rehearsal), but its Hermes home is the
    profile's directory. The plain root home is the default profile. Never raises: a name that cannot be read is ``""``,
    which ``effective("")`` reads as "no bot row" (the global settings apply), so it can never match another bot's row.
    """
    named = _env("HERMES_PROFILE_NAME") or _env("HERMES_PROFILE")
    if named:
        return named
    try:
        from hermes_constants import get_hermes_home  # lazy: the one documented helper, no Hermes import at module load

        home = Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - a name is nice to have, never a reason to refuse a write
        return ""
    return home.name if home.parent.name == "profiles" else "default"


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
