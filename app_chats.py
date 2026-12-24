"""App-chat mark (D-C8): which chats the Positronick app created and told this plugin about.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals. The table ``app_chats`` lives in the same
``<root home>/plugin-data/positronick/data.db`` as every other plugin table (``ticket_meta.py`` owns the
connection and the schema; it creates ``app_chats`` on every open), so the dashboard route, a bot's plugin host
and the gateway all see one answer. There is NO in-memory cache: a route may run in another process than the hook
that asks, so every check is one indexed SELECT.

A mark is a label: it only adds prompt text, it never unlocks a tool. The app writes it right after
``session.create`` (never on resume) with the create answer's ``stored_session_id``.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional

PLUGIN_NAME = "positronick"

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_VERSION = 64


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


@contextmanager
def _connection():
    conn = ticket_meta.connect()
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()


# -- validation -------------------------------------------------------------------------------------------------------
def validate_session_id(value: Any) -> str:
    if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value):
        raise ValueError("session_id must be 1-128 characters of letters, digits, '.', '_', ':' or '-'.")
    return value


def validate_version(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_VERSION:
        raise ValueError(f"version must be a string of at most {MAX_VERSION} characters.")
    return value


# -- the mark ---------------------------------------------------------------------------------------------------------
def mark(session_id: Any, version: Any = None) -> Dict[str, Any]:
    """Mark one chat. Idempotent: a second call keeps the first ``marked_at`` and only replaces the version when one is given."""
    session_id = validate_session_id(session_id)
    version = validate_version(version)
    with _connection() as conn:
        conn.execute(
            "INSERT INTO app_chats (session_id, marked_at, app_version) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET app_version = COALESCE(excluded.app_version, app_chats.app_version)",
            (session_id, time.time(), version),
        )
        row = conn.execute("SELECT marked_at FROM app_chats WHERE session_id = ?", (session_id,)).fetchone()
    return {"ok": True, "session_id": session_id, "marked_at": row["marked_at"]}


def is_app_chat(*ids: Any) -> bool:
    """True when any given non-empty id has a row. Empty and non-string ids are ignored. Raises on a database error:
    the caller decides what unknown means (the prompt section reads it as "no hint")."""
    wanted = [i for i in ids if isinstance(i, str) and i]
    if not wanted:
        return False
    marks = ",".join("?" for _ in wanted)
    with _connection() as conn:
        row = conn.execute(f"SELECT 1 FROM app_chats WHERE session_id IN ({marks}) LIMIT 1", wanted).fetchone()
    return row is not None


def copy_mark(old: Any, new: Any) -> bool:
    """Carry a mark from ``old`` to ``new`` (a compressed chat gets a new session id). True when a row was written.
    Nothing happens for an empty or equal id, or when ``old`` is not marked. An existing mark of ``new`` is kept."""
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new or old == new:
        return False
    validate_session_id(new)
    with _connection() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO app_chats (session_id, marked_at, app_version) "
            "SELECT ?, marked_at, app_version FROM app_chats WHERE session_id = ?",
            (new, old),
        )
        return cur.rowcount > 0


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
