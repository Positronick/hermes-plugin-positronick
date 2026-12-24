"""Plugin-owned proxy settings (v0.4): how a bot's Anthropic API calls are routed.

A "proxy" setting says whether Hermes should send its Anthropic API calls through a LOOPBACK proxy
(such as TeamClaude on ``127.0.0.1:3456``) instead of ``api.anthropic.com``. This module is storage,
validation and the read path only; ``proxy_runtime.py`` applies the behaviour inside Hermes processes
and calls :func:`effective`.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals. The database is the same file ticket meta and
pins use, ``<root home>/plugin-data/positronick/data.db``, and the schema/migration chain lives in
``ticket_meta.py`` (v3 adds ``proxy_settings`` and ``proxy_runtime``), so any module can open a
database another created. ``ticket_meta.py`` is loaded by file path because Hermes loads a plugin's
modules outside a package; the module name matches the one ``dashboard/plugin_api.py`` and
``proxy_runtime.py`` use, so all of them share one module object (and one ``ConflictError`` class).

Scopes and inheritance:
    ``global``        the default for every bot
    ``bot:<profile>`` one bot's override
A NULL column means "inherit": a bot inherits global, global inherits :data:`DEFAULTS`.

Security: :func:`validate_base_url` accepts only the literal ``127.0.0.1`` (Hermes itself trusts nothing
else: ``localhost`` can resolve to ``::1``, a different listener). The setting can never point Hermes's
Anthropic key at a non-loopback host.

Failing closed: :func:`effective` runs on every Anthropic request inside Hermes. When the settings cannot
be read (database locked, tables missing, bad path) it answers ``enabled: False`` with an ``error`` text,
so Hermes keeps its stock behaviour; it never silently answers "on". A global ``enabled: false`` is a kill
switch that no bot row can switch back on.

No stored setting, no wrappers: :func:`has_stored_settings` tells ``proxy_runtime.py`` whether the user
has ever stored a proxy setting (global or bot). With none, the runtime wrappers are not installed and the
four Hermes functions stay the stock originals; :data:`DEFAULTS` applies only once a row exists.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

PLUGIN_NAME = "positronick"

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "base_url": None,
    "backoff_seconds": 30,
    "prefer_over_remembered": True,
}

_PUBLIC_FIELDS = ("enabled", "base_url", "backoff_seconds", "prefer_over_remembered")
# Public name -> database column. ``prefer_over_remembered`` is stored as ``prefer_remembered``.
_COLUMNS = ("enabled", "base_url", "backoff_seconds", "prefer_remembered")

_SCOPE_RE = re.compile(r"^bot:[A-Za-z0-9_.-]{1,64}$")
_ALLOWED_HOSTS = frozenset({"127.0.0.1"})
_MAX_BASE_URL = 200
_MAX_BACKOFF = 300
_REQUIRED_SCHEMA = 3  # proxy_settings and proxy_runtime arrived in schema v3

CACHE_TTL_SECONDS = 2.0
_MAX_RUNTIME_ROWS = 20


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = Path(__file__).stem
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + Path(filename).stem


def _load_ticket_meta():
    """Load ticket_meta.py by path (same module name and path as the dashboard and the bot half)."""
    name = _sibling_module_name("ticket_meta.py")
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "ticket_meta.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_ticket_meta()
# The same class the dashboard catches: one module object, one exception type.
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
    """Create/upgrade the shared schema (ticket_meta v3). Idempotent."""
    ticket_meta.init_db(conn)


# -- validation -------------------------------------------------------------------------------------------------------
def validate_scope(value: Any) -> str:
    if value == "global":
        return "global"
    if isinstance(value, str) and _SCOPE_RE.fullmatch(value):
        return value
    raise ValueError("scope must be 'global' or 'bot:<profile>' with a profile name of 1-64 "
                     "letters, digits, '.', '_' or '-'.")


def validate_base_url(value: Any) -> Optional[str]:
    """None/"" -> None; otherwise an http(s) URL on 127.0.0.1, normalised without a trailing slash."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("base_url must be an http(s) URL on 127.0.0.1, or null.")
    if value == "":
        return None
    if len(value) > _MAX_BASE_URL:
        raise ValueError(f"base_url is limited to {_MAX_BASE_URL} characters.")
    if any(char.isspace() for char in value):
        raise ValueError("base_url must not contain whitespace.")
    if "?" in value or "#" in value:
        raise ValueError("base_url must not have a query or a fragment.")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise ValueError("base_url is not a valid URL.") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("base_url must use http or https.")
    if not parts.netloc:
        raise ValueError("base_url must name a host.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("base_url must not contain a username or password.")
    host = (parts.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        raise ValueError("base_url must point at 127.0.0.1 (the literal IPv4 loopback address); any "
                         "other host, including localhost, is refused.")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("base_url has an invalid port.") from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("base_url port must be between 1 and 65535.")
    path = parts.path.rstrip("/")
    port_part = f":{port}" if port is not None else ""
    return f"{parts.scheme}://{host}{port_part}{path}"


def validate_backoff_seconds(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_BACKOFF:
        raise ValueError(f"backoff_seconds must be an integer from 0 to {_MAX_BACKOFF}, or null.")
    return value


def _validate_bool(value: Any, name: str) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ValueError(f"{name} must be true, false or null.")


def normalize_updates(updates: Any) -> Dict[str, Any]:
    """Validate a partial update and return database values (bools as 0/1, None clears to inherit).

    Only the keys present are returned. Unknown fields are rejected; a key mapped to None clears
    the column back to "inherit".
    """
    if not isinstance(updates, dict):
        raise ValueError("the update must be a JSON object.")
    unknown = sorted(set(updates) - set(_PUBLIC_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}. Allowed: "
                         f"{', '.join(_PUBLIC_FIELDS)}.")
    clean: Dict[str, Any] = {}
    for key, raw in updates.items():
        if key == "enabled":
            value = _validate_bool(raw, "enabled")
            clean["enabled"] = None if value is None else int(value)
        elif key == "base_url":
            clean["base_url"] = validate_base_url(raw)
        elif key == "backoff_seconds":
            clean["backoff_seconds"] = validate_backoff_seconds(raw)
        elif key == "prefer_over_remembered":
            value = _validate_bool(raw, "prefer_over_remembered")
            clean["prefer_remembered"] = None if value is None else int(value)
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
    return {
        "scope": row["scope"],
        "enabled": None if row["enabled"] is None else bool(row["enabled"]),
        "base_url": row["base_url"],
        "backoff_seconds": None if row["backoff_seconds"] is None else int(row["backoff_seconds"]),
        "prefer_over_remembered": (None if row["prefer_remembered"] is None
                                   else bool(row["prefer_remembered"])),
        "updated_at": int(row["updated_at"]),
        "updated_by": row["updated_by"],
    }


# -- reads / writes ---------------------------------------------------------------------------------------------------
def get_settings(scope: Any) -> Optional[Dict[str, Any]]:
    """The raw row of *scope* (nulls kept), or None when it was never set."""
    scope = validate_scope(scope)
    with _connection() as conn:
        row = conn.execute("SELECT * FROM proxy_settings WHERE scope = ?", (scope,)).fetchone()
    return None if row is None else _settings(row)


def put_settings(scope: Any, updates: Any, *, if_updated_at: Any = None,
                 updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Apply a partial update. Raises ValueError on bad input, ConflictError on a stale precondition."""
    scope = validate_scope(scope)
    clean = normalize_updates(updates)
    expected = _validate_if_updated_at(if_updated_at)
    with _connection() as conn:
        # Take the write lock BEFORE reading the row: with the default deferred transaction two
        # writers can both read the same updated_at, both pass the precondition, and the second
        # silently overwrites the first.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM proxy_settings WHERE scope = ?", (scope,)).fetchone()
        if expected is not None:
            if row is None:
                raise ConflictError("There are no proxy settings for that scope yet.", None)
            if int(row["updated_at"]) != expected:
                raise ConflictError("The proxy settings changed since you read them.", _settings(row))
        now = _now_ms()
        if row is None:
            values = {column: clean.get(column) for column in _COLUMNS}
            conn.execute(
                "INSERT INTO proxy_settings (scope, enabled, base_url, backoff_seconds, "
                "prefer_remembered, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope, values["enabled"], values["base_url"], values["backoff_seconds"],
                 values["prefer_remembered"], now, updated_by),
            )
        else:
            merged = {column: (clean[column] if column in clean else row[column])
                      for column in _COLUMNS}
            now = max(now, int(row["updated_at"]) + 1)
            conn.execute(
                "UPDATE proxy_settings SET enabled = ?, base_url = ?, backoff_seconds = ?, "
                "prefer_remembered = ?, updated_at = ?, updated_by = ? WHERE scope = ?",
                (merged["enabled"], merged["base_url"], merged["backoff_seconds"],
                 merged["prefer_remembered"], now,
                 updated_by if updated_by is not None else row["updated_by"], scope),
            )
        stored = conn.execute("SELECT * FROM proxy_settings WHERE scope = ?", (scope,)).fetchone()
    return _settings(stored)


def delete_settings(scope: Any) -> bool:
    """Delete one scope's row. True when a row was removed."""
    scope = validate_scope(scope)
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute("DELETE FROM proxy_settings WHERE scope = ?", (scope,))
        return cursor.rowcount > 0


def list_settings() -> Dict[str, Any]:
    """``{"global": row|None, "bots": {name: row}}``."""
    with _connection() as conn:
        rows = conn.execute("SELECT * FROM proxy_settings ORDER BY scope").fetchall()
    result: Dict[str, Any] = {"global": None, "bots": {}}
    for row in rows:
        item = _settings(row)
        if row["scope"] == "global":
            result["global"] = item
        elif row["scope"].startswith("bot:"):
            result["bots"][row["scope"][4:]] = item
    return result


# -- effective settings (hot path) ------------------------------------------------------------------------------------
# effective() runs on every Anthropic client build and rate-limit decision inside Hermes, so: ONE read-only connection per refresh
# (global and bot row together), the answer (or the failure) cached per process for CACHE_TTL_SECONDS, and no schema work. Writes do not
# clear the cache; a change is visible within two seconds, which is the documented behaviour.
_clock = time.monotonic
_cache: Dict[Tuple[str, ...], Tuple[float, Optional[Dict[str, Optional[Dict[str, Any]]]], Optional[str]]] = {}
_READ_TIMEOUT_SECONDS = 0.25


def reset_cache() -> None:
    """Drop the per-process cache (tests, and after a write that must be seen immediately)."""
    _cache.clear()


def has_stored_settings() -> bool:
    """True when at least one proxy setting row (global or bot) is stored; read-only, never creates the database, never raises.

    ``proxy_runtime.py`` installs its wrappers only when this answers True. Any error answers False: with no readable
    stored setting the Hermes functions stay the stock originals (no wrapper installed on a guess).
    """
    try:
        path = db_path()
        if not path.exists():
            return False
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_READ_TIMEOUT_SECONDS)
        try:
            return conn.execute("SELECT 1 FROM proxy_settings LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an unreadable store means no stored setting: keep Hermes stock
        return False


def _read_rows(scopes: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    """The raw rows of *scopes* through a READ-ONLY connection (no schema script, no commit, a short busy timeout).

    No database file yet means nothing was ever stored (every row None). A database without the proxy table (a v0.3 database that no
    v0.4 process has migrated yet) raises: the caller treats that as "cannot read", i.e. OFF.
    """
    path = db_path()
    if not path.exists():
        return {scope: None for scope in scopes}
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_READ_TIMEOUT_SECONDS)
    try:
        conn.row_factory = sqlite3.Row
        marks = ", ".join("?" for _ in scopes)
        found = {row["scope"]: _settings(row)
                 for row in conn.execute(f"SELECT * FROM proxy_settings WHERE scope IN ({marks})", scopes)}
    finally:
        conn.close()
    return {scope: found.get(scope) for scope in scopes}


def _cached_rows(scopes: Tuple[str, ...], stamp: float) -> Dict[str, Optional[Dict[str, Any]]]:
    entry = _cache.get(scopes)
    if entry is None or stamp - entry[0] >= CACHE_TTL_SECONDS:
        try:
            entry = (stamp, _read_rows(list(scopes)), None)
        except Exception as exc:  # noqa: BLE001 - cached too: a locked database must not stall every request
            entry = (stamp, None, _short_error(exc))
        _cache[scopes] = entry
    if entry[1] is None:
        raise RuntimeError(entry[2])
    return entry[1]


def _short_error(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text[:200]


def _off(error: str) -> Dict[str, Any]:
    """What an unreadable settings store means: the proxy is OFF, Hermes keeps its stock behaviour."""
    result = dict(DEFAULTS)
    result["enabled"] = False
    result["source"] = {field: "default" for field in _PUBLIC_FIELDS}
    result["error"] = error
    return result


def effective(profile: Optional[str] = None, *, now: Optional[float] = None) -> Dict[str, Any]:
    """The settings a bot should use: default < global < bot:<profile>. Never raises, and never fails open.

    ``source`` says where each field came from. ``enabled`` is the one field where global wins when it says off: a bot row with
    ``enabled: true`` cannot switch back on what global switched off (it is a kill switch), while a bot can opt out when global is on.
    On any error the answer is ``enabled: False`` with a short ``error``. A profile name that is not a valid scope has no row of its own;
    it simply gets the global settings.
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
            if bot_row is not None and bot_row[field] is not None and not (field == "enabled" and value is False):
                value = bot_row[field]
                origin = "bot"
            result[field] = value
            source[field] = origin
        result["source"] = source
        return result
    except Exception as exc:  # noqa: BLE001 - a settings read must never break a request, and must never mean "on"
        return _off(_short_error(exc))


def ensure_ready() -> None:
    """Make the settings storage usable BEFORE anything depends on it; raises when it cannot be.

    Creates/migrates the tables (a v0.3 database gets the v3 proxy tables) and refuses to go on when the loaded schema module is older
    than this file expects: a gateway that re-discovers plugins after ``hermes plugins install`` can still hold v0.3's helper modules.
    """
    version = int(getattr(ticket_meta, "SCHEMA_VERSION", 0) or 0)
    if version < _REQUIRED_SCHEMA:
        raise RuntimeError(f"settings storage is not ready: the loaded schema module is v{version}, v{_REQUIRED_SCHEMA} is needed "
                           "(restart Hermes to load the new plugin version)")
    try:
        with _connection() as conn:
            conn.execute("SELECT 1 FROM proxy_settings LIMIT 1").fetchall()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"settings storage is not ready: {_short_error(exc)}") from exc
    reset_cache()


# -- runtime status ---------------------------------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    try:
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # the process exists, it is just not ours
    except Exception:  # noqa: BLE001 - an unreadable pid reads as dead
        return False


def _json_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), default=str)


def _json_value(text: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def record_runtime(pid: Any, role: Any, hermes: Any, applied: Any, skipped: Any) -> None:
    """Record what one Hermes process did with the runtime patches. Never raises.

    Replaces the row of *pid*, prunes rows whose pid is no longer alive, and keeps at most
    ``_MAX_RUNTIME_ROWS`` rows (newest first).
    """
    try:
        pid = int(pid)
        if pid <= 0:
            return None
        with _connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO proxy_runtime (pid, role, hermes, started_at, applied, skipped) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(pid) DO UPDATE SET role = excluded.role, hermes = excluded.hermes, "
                "started_at = excluded.started_at, applied = excluded.applied, "
                "skipped = excluded.skipped",
                (pid, str(role), None if hermes is None else str(hermes), _now_ms(),
                 _json_text(applied), _json_text(skipped)),
            )
            rows = conn.execute("SELECT pid FROM proxy_runtime").fetchall()
            dead = [int(row["pid"]) for row in rows if not _pid_alive(int(row["pid"]))]
            if dead:
                conn.executemany("DELETE FROM proxy_runtime WHERE pid = ?",
                                 [(dead_pid,) for dead_pid in dead])
            conn.execute(
                "DELETE FROM proxy_runtime WHERE pid NOT IN "
                "(SELECT pid FROM proxy_runtime ORDER BY started_at DESC, pid DESC LIMIT ?)",
                (_MAX_RUNTIME_ROWS,),
            )
    except Exception:  # noqa: BLE001 - status is a convenience; Hermes must keep working
        return None
    return None


def _store_note() -> Dict[str, Any]:
    """Where the stored settings stand, read-only and without creating the database. Never raises.

    No database (or no stored row) means the runtime wrappers are off (there is no setting to honour); if a stored row
    later says ``enabled`` it is on. The field default is ON once a row exists, so deleting ``data.db`` also deletes a
    stored "off"; that is kept on purpose and is said here so nobody is surprised. A folder or file that cannot be read
    is reported with its reason (``error``), not raised.
    """
    present = False
    try:
        path = db_path()
        if not path.exists():
            return {"database": False, "global_row": False, "bot_rows": 0,
                    "note": "No stored settings: defaults apply, and the runtime wrappers stay off until one is saved."}
        present = True
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_READ_TIMEOUT_SECONDS)
        try:
            scopes = [row[0] for row in conn.execute("SELECT scope FROM proxy_settings")]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - the status route must answer, with the reason
        reason = _short_error(exc)
        return {"database": present, "global_row": False, "bot_rows": 0, "error": reason,
                "note": f"Stored settings cannot be read: {reason}"}
    has_global = "global" in scopes
    bots = sum(1 for scope in scopes if scope.startswith("bot:"))
    note = None if scopes else "No stored settings: defaults apply, and the runtime wrappers stay off until one is saved."
    return {"database": True, "global_row": has_global, "bot_rows": bots, "note": note}


def runtime_status() -> Dict[str, Any]:
    """Every recorded process, newest first, with ``alive`` computed now, plus where the stored settings stand. Never raises."""
    store = _store_note()
    if not store["database"]:
        return {"processes": [], "settings_store": store}
    try:
        with _connection() as conn:
            rows = conn.execute(
                "SELECT * FROM proxy_runtime ORDER BY started_at DESC, pid DESC"
            ).fetchall()
        processes: List[Dict[str, Any]] = []
        for row in rows:
            pid = int(row["pid"])
            processes.append({
                "pid": pid,
                "role": row["role"],
                "hermes": row["hermes"],
                "started_at": int(row["started_at"]),
                "applied": _json_value(row["applied"]),
                "skipped": _json_value(row["skipped"]),
                "alive": _pid_alive(pid),
            })
        return {"processes": processes, "settings_store": store}
    except Exception:  # noqa: BLE001
        return {"processes": [], "settings_store": store}


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
