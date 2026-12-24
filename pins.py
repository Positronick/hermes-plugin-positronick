"""Plugin-owned chat pins (v0.3): a message pinned in a chat, or saved for later.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals. The database is the same file ticket meta
uses, ``<root home>/plugin-data/positronick/data.db``, and the schema/migration chain lives in
``ticket_meta.py`` (v2 adds ``pins`` and ``pin_keep``), so either module can open a database the
other created. ``ticket_meta.py`` is loaded by file path because Hermes loads a plugin's modules
outside a package; the module name matches the one ``dashboard/plugin_api.py`` and ``__init__.py``
use, so all three share one module object (and one ``ConflictError`` class).

Every write takes ``MAX(seq) + 1`` inside the same ``BEGIN IMMEDIATE`` transaction, so ``seq`` is a
monotonic change number across the whole table: a client can ask for "everything after seq N" and
receive updates and tombstones in order. ``updated_at`` is unix milliseconds and always moves
forward (previous + 1 when the clock gives the same millisecond), so it is a usable
compare-and-set token. Deletes are tombstones; a tombstoned id is never revived.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_NAME = "positronick"

_PIN_ID_RE = re.compile(r"^[0-9A-Za-z]{26}$")
_BOT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CHAT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

_SCOPES = frozenset({"chat", "saved"})
_ROLES = frozenset({"user", "assistant"})
_MAX_SNAPSHOT = 4000
_MAX_SNIPPET = 300
_MAX_NOTE = 1000

_FIELDS = ("scope", "bot", "chat", "message_uid", "row_id", "role", "snapshot", "snippet", "msg_at", "note")
_REQUIRED = ("scope", "bot", "chat", "message_uid", "role", "snapshot", "snippet")
_IMMUTABLE = ("scope", "bot", "chat", "message_uid", "role")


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
    """Create/upgrade the shared schema (ticket_meta v2). Idempotent."""
    ticket_meta.init_db(conn)


# -- validation -------------------------------------------------------------------------------------------------------
def validate_pin_id(value: Any) -> str:
    if not isinstance(value, str) or not _PIN_ID_RE.fullmatch(value):
        raise ValueError("id must be 26 characters of letters and digits (a ULID-like client id).")
    return value


def validate_scope(value: Any) -> str:
    if not isinstance(value, str) or value not in _SCOPES:
        raise ValueError("scope must be 'chat' or 'saved'.")
    return value


def validate_bot(value: Any) -> str:
    if not isinstance(value, str) or not _BOT_RE.fullmatch(value):
        raise ValueError("bot must be a profile name: 1-64 characters of letters, digits, '.', '_' or '-'.")
    return value


def validate_chat(value: Any) -> str:
    if not isinstance(value, str) or not _CHAT_RE.fullmatch(value):
        raise ValueError("chat must be a session id: 1-128 characters of letters, digits, '.', ':', '_' or '-'.")
    return value


def validate_message_uid(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise ValueError("message_uid must be 1-128 characters.")
    return value


def validate_row_id(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("row_id must be a non-negative integer, or null.")
    return value


def validate_role(value: Any) -> str:
    if not isinstance(value, str) or value not in _ROLES:
        raise ValueError("role must be 'user' or 'assistant'.")
    return value


def validate_snapshot(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("snapshot must be the message text.")
    if len(value) > _MAX_SNAPSHOT:
        raise ValueError(f"snapshot is limited to {_MAX_SNAPSHOT} characters; it is not truncated.")
    return value


def validate_snippet(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("snippet must be a short preview of the message.")
    if len(value) > _MAX_SNIPPET:
        raise ValueError(f"snippet is limited to {_MAX_SNIPPET} characters.")
    return value


def validate_msg_at(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("msg_at must be a unix-millisecond integer, or null.")
    return value


def validate_note(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("note must be text, or null.")
    if len(value) > _MAX_NOTE:
        raise ValueError(f"note is limited to {_MAX_NOTE} characters.")
    return value


_VALIDATORS = {
    "scope": validate_scope,
    "bot": validate_bot,
    "chat": validate_chat,
    "message_uid": validate_message_uid,
    "row_id": validate_row_id,
    "role": validate_role,
    "snapshot": validate_snapshot,
    "snippet": validate_snippet,
    "msg_at": validate_msg_at,
    "note": validate_note,
}


def _validate_if_updated_at(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("if_updated_at must be the integer updated_at of the pin you read, or null.")
    return value


# -- helpers ----------------------------------------------------------------------------------------------------------
def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _top_seq(conn: sqlite3.Connection) -> int:
    """The highest seq ever handed out: the newest row, or the floor a purge left behind."""
    row = conn.execute("SELECT MAX(seq) FROM pins").fetchone()
    floor = conn.execute("SELECT seq FROM pin_seq_floor WHERE id = 1").fetchone()
    return max(int(row[0]) if row and row[0] is not None else 0, int(floor[0]) if floor else 0)


def _next_seq(conn: sqlite3.Connection) -> int:
    return _top_seq(conn) + 1


def _pin(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "scope": row["scope"],
        "bot": row["bot"],
        "chat": row["chat"],
        "message_uid": row["message_uid"],
        "row_id": None if row["row_id"] is None else int(row["row_id"]),
        "role": row["role"],
        "snapshot": row["snapshot"],
        "snippet": row["snippet"],
        "msg_at": None if row["msg_at"] is None else int(row["msg_at"]),
        "note": row["note"],
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "deleted_at": None if row["deleted_at"] is None else int(row["deleted_at"]),
        "seq": int(row["seq"]),
        "updated_by": row["updated_by"],
    }


def _keep(row: sqlite3.Row) -> Dict[str, Any]:
    return {"chat": row["chat"], "set_by_us": bool(row["set_by_us"]), "updated_at": int(row["updated_at"])}


# -- writes -----------------------------------------------------------------------------------------------------------
def put_pin(pin_id: Any, fields: Any, *, if_updated_at: Any = None,
            updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Create or update one pin. ValueError on bad input, ConflictError on a stale precondition."""
    pin_id = validate_pin_id(pin_id)
    if not isinstance(fields, dict):
        raise ValueError("the pin must be a JSON object.")
    unknown = sorted(set(fields) - set(_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}. Allowed: {', '.join(_FIELDS)}.")
    clean = {key: _VALIDATORS[key](value) for key, value in fields.items()}
    expected = _validate_if_updated_at(if_updated_at)
    with _connection() as conn:
        # Take the write lock BEFORE reading: two writers must not both pass the same precondition.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM pins WHERE id = ?", (pin_id,)).fetchone()
        if row is None:
            missing = [key for key in _REQUIRED if key not in clean]
            if missing:
                raise ValueError(f"missing required field(s): {', '.join(missing)}.")
            if expected is not None:
                raise ConflictError("There is no pin with that id yet.", None)
            duplicate = conn.execute(
                "SELECT * FROM pins WHERE scope = ? AND chat = ? AND message_uid = ? AND deleted_at IS NULL",
                (clean["scope"], clean["chat"], clean["message_uid"]),
            ).fetchone()
            if duplicate is not None:
                raise ConflictError("That message is already pinned; use the existing pin.", _pin(duplicate))
            now = _now_ms()
            conn.execute(
                "INSERT INTO pins (id, scope, bot, chat, message_uid, row_id, role, snapshot, snippet, "
                "msg_at, note, created_at, updated_at, deleted_at, seq, updated_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (pin_id, clean["scope"], clean["bot"], clean["chat"], clean["message_uid"],
                 clean.get("row_id"), clean["role"], clean["snapshot"], clean["snippet"],
                 clean.get("msg_at"), clean.get("note"), now, now, _next_seq(conn), updated_by),
            )
        else:
            if row["deleted_at"] is not None:
                raise ConflictError("That pin was deleted; make a new id.", _pin(row))
            if expected is None:
                raise ConflictError("That pin already exists; pass if_updated_at.", _pin(row))
            if int(row["updated_at"]) != expected:
                raise ConflictError("The pin changed since you read it.", _pin(row))
            # Repeating a value unchanged is fine (a client may send the whole pin back); changing one is not.
            immutable = sorted(key for key in set(clean) & set(_IMMUTABLE) if clean[key] != row[key])
            if immutable:
                raise ValueError(f"immutable field(s): {', '.join(immutable)}. A pin's scope, bot, chat, "
                                 "message_uid and role cannot change.")
            merged = {key: (clean[key] if key in clean else row[key]) for key in _FIELDS}
            now = max(_now_ms(), int(row["updated_at"]) + 1)
            conn.execute(
                "UPDATE pins SET row_id = ?, snapshot = ?, snippet = ?, msg_at = ?, note = ?, "
                "updated_at = ?, updated_by = ?, seq = ? WHERE id = ?",
                (merged["row_id"], merged["snapshot"], merged["snippet"], merged["msg_at"], merged["note"],
                 now, updated_by if updated_by is not None else row["updated_by"], _next_seq(conn), pin_id),
            )
        stored = conn.execute("SELECT * FROM pins WHERE id = ?", (pin_id,)).fetchone()
    return _pin(stored)


def delete_pin(pin_id: Any, *, if_updated_at: Any = None,
               updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Tombstone a pin. Unknown id -> ValueError; an already-deleted pin is returned unchanged."""
    pin_id = validate_pin_id(pin_id)
    expected = _validate_if_updated_at(if_updated_at)
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM pins WHERE id = ?", (pin_id,)).fetchone()
        if row is None:
            raise ValueError(f"Pin {pin_id} was not found.")
        if row["deleted_at"] is not None:
            return _pin(row)  # idempotent: no seq bump, no updated_at change
        if expected is not None and int(row["updated_at"]) != expected:
            raise ConflictError("The pin changed since you read it.", _pin(row))
        now = max(_now_ms(), int(row["updated_at"]) + 1)
        conn.execute(
            "UPDATE pins SET deleted_at = ?, updated_at = ?, updated_by = ?, seq = ? WHERE id = ?",
            (now, now, updated_by if updated_by is not None else row["updated_by"], _next_seq(conn), pin_id),
        )
        stored = conn.execute("SELECT * FROM pins WHERE id = ?", (pin_id,)).fetchone()
    return _pin(stored)


# -- reads ------------------------------------------------------------------------------------------------------------
def list_pins(chat: Any = None, since: Any = None, include_deleted: bool = True) -> Dict[str, Any]:
    """Pins ordered by seq. With *since*, only changes after it (tombstones included).

    Without *since*, only live pins are returned unless *include_deleted* is true.
    """
    if chat is not None:
        chat = validate_chat(chat)
    if since is not None:
        if isinstance(since, bool) or not isinstance(since, int) or since < 0:
            raise ValueError("since must be a non-negative integer seq.")
    if not isinstance(include_deleted, bool):
        raise ValueError("include_deleted must be true or false.")
    clauses: List[str] = []
    params: List[Any] = []
    if chat is not None:
        clauses.append("chat = ?")
        params.append(chat)
    if since is not None:
        clauses.append("seq > ?")
        params.append(since)
    elif not include_deleted:
        clauses.append("deleted_at IS NULL")
    sql = "SELECT * FROM pins"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY seq ASC"
    with _connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        seq = _top_seq(conn)
    return {"pins": [_pin(row) for row in rows], "seq": seq}


def export_pins() -> Dict[str, Any]:
    """Every pin (tombstones included) plus the keep flags and the current seq."""
    with _connection() as conn:
        pins = conn.execute("SELECT * FROM pins ORDER BY seq ASC").fetchall()
        keep = conn.execute("SELECT * FROM pin_keep ORDER BY chat").fetchall()
        seq = _top_seq(conn)
    return {
        "pins": [_pin(row) for row in pins],
        "keep": [_keep(row) for row in keep],
        "seq": seq,
    }


# -- keep flag --------------------------------------------------------------------------------------------------------
def set_keep(chat: Any, set_by_us: Any) -> bool:
    """Record whether Hermes' session "pinned" flag was set by us (so we can clear it later)."""
    chat = validate_chat(chat)
    if not isinstance(set_by_us, bool):
        raise ValueError("set_by_us must be true or false.")
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO pin_keep (chat, set_by_us, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(chat) DO UPDATE SET set_by_us = excluded.set_by_us, updated_at = excluded.updated_at",
            (chat, int(set_by_us), _now_ms()),
        )
    return set_by_us


def get_keep(chat: Any) -> Optional[bool]:
    chat = validate_chat(chat)
    with _connection() as conn:
        row = conn.execute("SELECT set_by_us FROM pin_keep WHERE chat = ?", (chat,)).fetchone()
    return None if row is None else bool(row["set_by_us"])


# -- maintenance ------------------------------------------------------------------------------------------------------
def purge_tombstones(older_than_ms: Any) -> Dict[str, int]:
    """Delete tombstones deleted before *older_than_ms*. Never touches a live pin."""
    if isinstance(older_than_ms, bool) or not isinstance(older_than_ms, int) or older_than_ms < 0:
        raise ValueError("older_than_ms must be a non-negative unix-millisecond integer.")
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Remember the highest seq before the newest tombstone can go: seq must never be handed out twice.
        conn.execute("INSERT INTO pin_seq_floor (id, seq) VALUES (1, ?) "
                     "ON CONFLICT(id) DO UPDATE SET seq = MAX(seq, excluded.seq)", (_top_seq(conn),))
        cursor = conn.execute("DELETE FROM pins WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                              (older_than_ms,))
        deleted = cursor.rowcount
    return {"deleted": deleted}


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
