"""Plugin-owned ticket metadata (v0.2): size / due / milestone per kanban ticket.

This module also owns the plugin database's schema and migration chain (v2 adds the ``pins`` and
``pin_keep`` tables used by ``pins.py``; v3 adds ``proxy_settings`` and ``proxy_runtime`` used by
``proxy_settings.py``; v4 adds ``memory_review_log`` and ``memory_review_claim`` used by ``memory_review.py``; v5 adds ``memory_review_log.hold_hash``; v6 recorded the step-settings schema step, whose table is no longer created (an existing table is left untouched); v7 adds ``cards``, ``card_messages`` and ``card_events`` used by ``cards.py``; ``app_chats``, ``plan_mode``, ``plan_mode_links``, ``account_moves``, ``quota_seen``, ``login_reads``, ``login_reads_salt`` and ``account_rules`` are created on every open (additive, no version step) and used by ``app_chats.py``, ``plan_mode.py``, ``account_switch.py``, ``quota.py``, ``account_state.py`` and ``account_rules.py``), so either module can open a database the other created.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals (``hermes_constants`` is imported lazily, and
only for the one documented helper; ``run_kind`` reads Hermes's session and delegation context the same lazy way). One database per Hermes ROOT home, not per profile:

    <root home>/plugin-data/positronick/data.db

So a bot tool running in profile ``scout`` writes the same file the dashboard (which has no profile)
reads. Delete that one folder by hand to drop every value.

Tri-state per field:
    column NULL   -> no plugin value (the ticket itself says nothing, as far as this plugin knows)
    "" / 0        -> explicitly none (size "", due "", milestone false)
    a value       -> set

``updated_at`` is unix milliseconds. Rows whose fields are all NULL are kept (with their last
``updated_at``/``updated_by``); they are indistinguishable from "never set" on read.
"""
from __future__ import annotations

import datetime as _datetime
import hashlib
import importlib
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

PLUGIN_NAME = "positronick"
# One schema chain for the whole plugin database: v1 ticket_meta, v2 pins + pin_keep, v3 proxy
# settings + runtime status, v4 memory-review log + claim, v5 a column on that log, v6 the step-settings step (no table is
# created for it any more; existing data is left alone), v7 cards. Every module opens through this one, so any of them can upgrade a
# database another created. Additive only: CREATE ... IF NOT EXISTS keeps existing rows.
SCHEMA_VERSION = 7

_BOARD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCOPE_RE = re.compile(r"^bot:[A-Za-z0-9_.-]{1,64}$")

_SIZES = frozenset({"S", "M", "L", "XL"})
_FIELDS = ("size", "due", "milestone")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ticket_meta (
    board      TEXT    NOT NULL,
    task_id    TEXT    NOT NULL,
    size       TEXT,
    due        TEXT,
    milestone  INTEGER,
    updated_at INTEGER NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (board, task_id)
);
CREATE TABLE IF NOT EXISTS pins (
    id          TEXT PRIMARY KEY,
    scope       TEXT    NOT NULL,
    bot         TEXT    NOT NULL,
    chat        TEXT    NOT NULL,
    message_uid TEXT    NOT NULL,
    row_id      INTEGER,
    role        TEXT    NOT NULL,
    snapshot    TEXT    NOT NULL,
    snippet     TEXT    NOT NULL,
    msg_at      INTEGER,
    note        TEXT,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    deleted_at  INTEGER,
    seq         INTEGER NOT NULL,
    updated_by  TEXT
);
CREATE INDEX IF NOT EXISTS pins_chat_seq ON pins (chat, seq);
CREATE INDEX IF NOT EXISTS pins_seq ON pins (seq);
-- At most one LIVE pin per message: two devices pinning the same message converge on one pin.
CREATE UNIQUE INDEX IF NOT EXISTS pins_live_unique
    ON pins (scope, chat, message_uid) WHERE deleted_at IS NULL;
CREATE TABLE IF NOT EXISTS pin_keep (
    chat        TEXT PRIMARY KEY,
    set_by_us   INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
-- Highest seq ever handed out, kept when a purge removes the newest tombstone, so a number is never reused.
CREATE TABLE IF NOT EXISTS pin_seq_floor (
    id  INTEGER PRIMARY KEY CHECK (id = 1),
    seq INTEGER NOT NULL
);
-- v3: how a bot's Anthropic API calls are routed. scope is 'global' or 'bot:<profile>'; a NULL
-- column means "inherit" (a bot inherits global, global inherits the built-in default).
CREATE TABLE IF NOT EXISTS proxy_settings (
    scope             TEXT PRIMARY KEY,
    enabled           INTEGER,
    base_url          TEXT,
    backoff_seconds   INTEGER,
    prefer_remembered INTEGER,
    updated_at        INTEGER NOT NULL,
    updated_by        TEXT
);
-- v3: one row per Hermes process that applied (or declined) the runtime patches. applied/skipped
-- are JSON text. Rows of dead pids are pruned on the next write; at most 20 are kept.
CREATE TABLE IF NOT EXISTS proxy_runtime (
    pid        INTEGER PRIMARY KEY,
    role       TEXT    NOT NULL,
    hermes     TEXT,
    started_at INTEGER NOT NULL,
    applied    TEXT    NOT NULL,
    skipped    TEXT    NOT NULL
);
-- v4: one row per decision of the memory-review sweep (applied / rejected / failed). before_json and after_json are JSON
-- arrays with one entry text (or null) per operation of the staged record; payload_json is the whole staged payload, so
-- nothing a reject drops is lost. undone_at is set once, by an undo. hold_hash (v5) is set only on a 'failed' row whose
-- apply Hermes refused for the memory budget: a fingerprint of the target's memory then, so the next sweep holds the
-- record without a judge call until the memory changes.
CREATE TABLE IF NOT EXISTS memory_review_log (
    decision_id  TEXT PRIMARY KEY,
    profile      TEXT    NOT NULL,
    pending_id   TEXT    NOT NULL,
    target       TEXT    NOT NULL,
    created_at   REAL,
    decided_at   REAL    NOT NULL,
    verdict      TEXT    NOT NULL CHECK (verdict IN ('applied', 'rejected', 'failed')),
    rule         TEXT,
    reason       TEXT,
    payload_json TEXT    NOT NULL,
    before_json  TEXT,
    after_json   TEXT,
    undone_at    REAL,
    hold_hash    TEXT
);
CREATE INDEX IF NOT EXISTS memory_review_log_profile ON memory_review_log (profile, decided_at);
-- v4: single-flight per profile: a sweep holds its row while it runs (a stale one stops blocking after 15 minutes).
CREATE TABLE IF NOT EXISTS memory_review_claim (
    profile    TEXT PRIMARY KEY,
    claimed_at REAL NOT NULL
);
-- app chats (D-C8): chats the Positronick app marked as its own right after it created them. Created here on every open
-- (CREATE ... IF NOT EXISTS, additive, no SCHEMA_VERSION step), so a database of any version gains it.
CREATE TABLE IF NOT EXISTS app_chats (
    session_id  TEXT PRIMARY KEY,
    marked_at   REAL NOT NULL,
    app_version TEXT
);
-- plan mode (D-C2): one row per chat the app switched plan mode on or off for. No row = off. "on" is quoted: ON is an SQL keyword.
CREATE TABLE IF NOT EXISTS plan_mode (
    session_id TEXT PRIMARY KEY,
    "on"       INTEGER NOT NULL,
    since      REAL
);
-- plan mode lineage: one row per compaction that carried an "on" row from old_id to new_id (a compressed chat gets a new session id). An off for
-- ANY id of a lineage clears every id connected through these links; the links are kept, so a later on/off works the same way.
CREATE TABLE IF NOT EXISTS plan_mode_links (
    old_id TEXT NOT NULL,
    new_id TEXT NOT NULL,
    PRIMARY KEY (old_id, new_id)
);
CREATE INDEX IF NOT EXISTS plan_mode_links_new ON plan_mode_links (new_id);
-- v7: cards a bot posts in an app chat (cards.py). One row per card holds its newest version; every version is an 'offer' row in card_events.
-- Times are unix milliseconds. project_cwd is the chat's folder, filled by the plugin.
CREATE TABLE IF NOT EXISTS cards (
    bot          TEXT    NOT NULL,
    id           TEXT    NOT NULL,
    revision     INTEGER NOT NULL,
    title        TEXT    NOT NULL,
    body         TEXT    NOT NULL,
    actions_json TEXT    NOT NULL,
    origin_json  TEXT    NOT NULL,
    task_json    TEXT,
    expires_at   INTEGER,
    state        TEXT    NOT NULL CHECK (state IN ('open', 'answered', 'withdrawn', 'expired', 'read')),
    project_cwd  TEXT,
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    PRIMARY KEY (bot, id)
);
CREATE TABLE IF NOT EXISTS card_messages (
    seq  INTEGER PRIMARY KEY AUTOINCREMENT,
    bot  TEXT    NOT NULL,
    card TEXT    NOT NULL,
    who  TEXT    NOT NULL CHECK (who IN ('person', 'bot', 'app')),
    text TEXT    NOT NULL,
    at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS card_messages_card ON card_messages (bot, card, seq);
-- The record: rows are only added. Two times are set later, both only on a 'choice'. delivered_at: the answer is on its way or has arrived (the app
-- said it sends it into the chat, or the next-turn hook gave it to the bot); empty means the hook still has to deliver it. heard_at: the hook gave
-- it to the bot. Only the hook (cards.on_pre_llm_call) sets heard_at, together with delivered_at, and nothing clears it.
CREATE TABLE IF NOT EXISTS card_events (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    bot          TEXT    NOT NULL,
    card         TEXT    NOT NULL,
    kind         TEXT    NOT NULL,
    revision     INTEGER NOT NULL,
    at           INTEGER NOT NULL,
    data_json    TEXT    NOT NULL,
    delivered_at INTEGER,
    heard_at     INTEGER
);
CREATE INDEX IF NOT EXISTS card_events_card ON card_events (bot, card, seq);
CREATE INDEX IF NOT EXISTS card_events_rate ON card_events (bot, kind, at);
-- account switch (account_switch.py), created on every open, no version step. Times are unix milliseconds; an account is a hash of its id in Hermes's
-- list, never a name, an email or a key. One row per account set aside (why 'used_up') and per undo (why 'undo', from_id = to_id = the account that is
-- tried again; the row it takes back gets undone_at). 'early' and 'back' are kept free.
CREATE TABLE IF NOT EXISTS account_moves (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    profile   TEXT    NOT NULL,
    provider  TEXT    NOT NULL,
    from_id   TEXT    NOT NULL,
    to_id     TEXT,
    why       TEXT    NOT NULL,
    back_at   INTEGER,
    at        INTEGER NOT NULL,
    undone_at INTEGER
);
CREATE INDEX IF NOT EXISTS account_moves_profile ON account_moves (profile, id);
-- What we know of an account's limits. blocked_until: a bot's last ready account was refused and is back then (it is not marked in Hermes).
-- windows (JSON) and as_of are the last reading of its usage (quota.py); a note of a refusal leaves both alone. account is the hash of the id in
-- Hermes's list, or the id /quota gives a login that has none there (proc:, codex:, env:, tc:). profile is the bot whose list the account is in:
-- 'default' for an account a bot takes over from the default bot.
CREATE TABLE IF NOT EXISTS quota_seen (
    profile       TEXT NOT NULL,
    provider      TEXT NOT NULL,
    account       TEXT NOT NULL,
    windows       TEXT,
    as_of         INTEGER,
    blocked_until INTEGER,
    PRIMARY KEY (profile, provider, account)
);
-- The reads of Claude Code logins, shared by every bot of this Hermes (quota.py), created on every open, no version step. One row per login and way to
-- reach it: login is a salted, slow, keyed hash of both, so no path, address, header or key can be read from it. claim names the one read that may write
-- its result here; running is 1 until that read is back. started_at and as_of are unix milliseconds. windows (JSON), plan and as_of are the last numbers
-- that were read; why is the fixed text of the last read when it gave none.
CREATE TABLE IF NOT EXISTS login_reads (
    login      TEXT PRIMARY KEY,
    claim      TEXT    NOT NULL,
    started_at INTEGER NOT NULL,
    running    INTEGER NOT NULL,
    why        TEXT,
    windows    TEXT,
    plan       TEXT,
    as_of      INTEGER
);
CREATE TABLE IF NOT EXISTS login_reads_salt (
    id   INTEGER PRIMARY KEY CHECK (id = 1),
    salt BLOB NOT NULL
);
-- account rules (account_rules.py), created on every open, no version step. scope is 'global' or 'bot:<profile>'; a NULL column means "inherit".
CREATE TABLE IF NOT EXISTS account_rules (
    scope         TEXT PRIMARY KEY,
    tickets       INTEGER,
    early_percent INTEGER,
    notify        INTEGER,
    updated_at    INTEGER NOT NULL,
    updated_by    TEXT
);
CREATE TABLE IF NOT EXISTS schema_version (v INTEGER NOT NULL);
"""


class ConflictError(Exception):
    """``if_updated_at`` did not match. ``current`` is the row as it is now (None when absent)."""

    def __init__(self, message: str, current: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.current = current


# -- location ---------------------------------------------------------------------------------------------------------
def db_path() -> Path:
    """``<root home>/plugin-data/positronick/data.db``; the ROOT home, never the active profile's."""
    from hermes_constants import get_default_hermes_root  # lazy: no Hermes import at module load

    return Path(get_default_hermes_root()) / "plugin-data" / PLUGIN_NAME / "data.db"


def _open(path: Path, wait_ms: int = 5000) -> sqlite3.Connection:
    """Open with WAL + busy_timeout. The first WAL switch can lose a race with another opener."""
    conn = sqlite3.connect(path, timeout=wait_ms / 1000.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(wait_ms)}")
    began = time.monotonic()
    for attempt in range(20):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError:
            if attempt == 19 or (wait_ms < 5000 and time.monotonic() - began >= wait_ms / 1000.0):
                conn.close()
                raise
            time.sleep(0.05)
    return conn


def connect(wait_ms: int = 5000) -> sqlite3.Connection:
    """``wait_ms``: how long one step may wait for another writer, for a caller that has to answer in time."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _open(path, wait_ms)
    try:
        init_db(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def _connection():
    conn = connect()
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()


def read_rows(table: str, where: str = "1", values: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    """Rows of one table through a READ-ONLY connection: no schema work, no write, and in WAL mode no wait for a writer. A database or a table that
    does not exist yet holds nothing: ``[]``. Anything else that keeps it from being read raises. *table* and *where* are our own text, never a caller's."""
    path = db_path()
    try:
        path.stat()
    except FileNotFoundError:
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.25)) as conn:
        conn.row_factory = sqlite3.Row
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
            return []
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE {where}", tuple(values))]


def account_ref(account_id: Any) -> str:
    """How an account is named in our tables: a hash of its id in Hermes's list."""
    return hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:16]


# -- schema -----------------------------------------------------------------------------------------------------------
def init_db(conn: Optional[sqlite3.Connection] = None) -> None:
    """Create the schema, then apply additive migrations up to SCHEMA_VERSION. Idempotent."""
    own = conn is None
    if own:
        path = db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = _open(path)
    try:
        with conn:
            conn.executescript(_SCHEMA)
            row = conn.execute("SELECT MAX(v) FROM schema_version").fetchone()
            current = int(row[0]) if row and row[0] is not None else 0
            while current < SCHEMA_VERSION:
                current += 1
                # Future versions append their ALTER/CREATE statements here, one step at a time.
                if current == 5:  # a fresh database already has the column from _SCHEMA
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_review_log)")}
                    if "hold_hash" not in columns:
                        try:
                            conn.execute("ALTER TABLE memory_review_log ADD COLUMN hold_hash TEXT")
                        except sqlite3.OperationalError as exc:  # another process added it between our check and our ALTER
                            if "duplicate column" not in str(exc).lower():
                                raise
                # current == 6: the step settings' table used to be created here. The feature is gone, its table is no longer created and an
                # existing one (with its rows) is left untouched; the step only records the version. So does 7: _SCHEMA above made the card tables.
                conn.execute("INSERT INTO schema_version (v) VALUES (?)", (current,))
    finally:
        if own:
            conn.close()


def profile_name() -> str:
    """The bot's profile: the dispatcher's env when it says, else the session's own home (``<root>/profiles/<name>``).

    A chat session on the attached gateway has no ``HERMES_PROFILE*`` env (found in the dev rehearsal), but its Hermes home is the
    profile's directory. The plain root home is the default profile. Never raises: a name that cannot be read is ``""``.
    """
    named = (os.environ.get("HERMES_PROFILE_NAME") or "").strip() or (os.environ.get("HERMES_PROFILE") or "").strip()
    if named:
        return named
    try:
        from hermes_constants import get_hermes_home  # lazy: the one documented helper, no Hermes import at module load

        home = Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - a name is nice to have, never a reason to refuse a write
        return ""
    return home.name if home.parent.name == "profiles" else "default"


_TRUTHY = frozenset({"1", "true", "yes", "on"})


def run_kind() -> str:
    """``"chat"`` only when nothing says this run is a kanban worker, a cron job or a delegated child; otherwise ``"worker"``.

    Four signals, all must be clear: ``HERMES_KANBAN_TASK`` is empty (the dispatcher sets it for every worker, and the in-process
    adopted worker too); the session source is not ``kanban``; ``HERMES_CRON_SESSION`` is not truthy; and the run is not a
    ``delegate_task`` child. If any read raises, an ImportError included, the answer is ``"worker"``: a worker run can post no card and
    gets none of the person's missed answers, so an unreadable signal can never give them to one.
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


# -- validation -------------------------------------------------------------------------------------------------------
def validate_board(value: Any) -> str:
    if not isinstance(value, str) or not _BOARD_RE.fullmatch(value):
        raise ValueError("board must be a lowercase slug: letters, digits, '-' or '_', 1-64 characters, "
                         "starting with a letter or digit.")
    return value


def validate_task_id(value: Any) -> str:
    if not isinstance(value, str) or not _TASK_ID_RE.fullmatch(value):
        raise ValueError("task_id must be 1-64 characters of letters, digits, '.', '_' or '-'.")
    return value


def validate_scope(value: Any) -> str:
    """Whose setting a row holds: ``global`` (the default for every bot) or ``bot:<profile>`` (one bot's override)."""
    if value == "global":
        return "global"
    if isinstance(value, str) and _SCOPE_RE.fullmatch(value):
        return value
    raise ValueError("scope must be 'global' or 'bot:<profile>' with a profile name of 1-64 "
                     "letters, digits, '.', '_' or '-'.")


def validate_size(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("size must be one of S, M, L, XL, or an empty string for none.")
    normalized = value.upper()
    if normalized == "":
        return ""
    if normalized not in _SIZES:
        raise ValueError("size must be one of S, M, L, XL, or an empty string for none.")
    return normalized


def validate_due(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("due must be a date as YYYY-MM-DD, or an empty string for none.")
    if value == "":
        return ""
    if not _DUE_RE.fullmatch(value):
        raise ValueError("due must be a date as YYYY-MM-DD, or an empty string for none.")
    try:
        parsed = _datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"due is not a real calendar date: {value}.") from None
    if not 2000 <= parsed.year <= 2100:
        raise ValueError("due must be between 2000-01-01 and 2100-12-31.")
    return value


def validate_milestone(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError("milestone must be true, false, 0 or 1.")


def normalize_updates(updates: Any) -> Dict[str, Any]:
    """Validate a partial update and return database values (size/due str, milestone 0/1/None).

    Only the keys present are returned. Unknown fields are rejected; a key mapped to None clears
    the column back to "no plugin value".
    """
    if not isinstance(updates, dict):
        raise ValueError("the update must be a JSON object.")
    unknown = sorted(set(updates) - set(_FIELDS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}. Allowed: size, due, milestone.")
    clean: Dict[str, Any] = {}
    for key, raw in updates.items():
        if key == "size":
            clean["size"] = validate_size(raw)
        elif key == "due":
            clean["due"] = validate_due(raw)
        elif key == "milestone":
            milestone = validate_milestone(raw)
            clean["milestone"] = None if milestone is None else int(milestone)
    return clean


def _validate_if_updated_at(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("if_updated_at must be the integer updated_at of the row you read, or null.")
    return value


# -- reads / writes ---------------------------------------------------------------------------------------------------
def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _item(row: sqlite3.Row) -> Dict[str, Any]:
    milestone = row["milestone"]
    return {
        "size": row["size"],
        "due": row["due"],
        "milestone": None if milestone is None else bool(milestone),
        "updated_at": int(row["updated_at"]),
        "updated_by": row["updated_by"],
    }


def _row_items(rows: Iterable[sqlite3.Row]) -> Dict[str, Dict[str, Any]]:
    return {row["task_id"]: _item(row) for row in rows}


def get_items(board: Any, ids: Optional[Iterable[str]] = None) -> Dict[str, Dict[str, Any]]:
    """Every row of *board* (optionally limited to *ids*) keyed by task_id."""
    board = validate_board(board)
    task_ids = None
    if ids is not None:
        task_ids = [validate_task_id(task_id) for task_id in ids]
        if not task_ids:
            return {}
    sql = "SELECT * FROM ticket_meta WHERE board = ?"
    params: List[Any] = [board]
    if task_ids is not None:
        sql += f" AND task_id IN ({', '.join('?' for _ in task_ids)})"
        params.extend(task_ids)
    sql += " ORDER BY task_id"
    with _connection() as conn:
        return _row_items(conn.execute(sql, params).fetchall())


def put_item(board: Any, task_id: Any, updates: Any, *, if_updated_at: Any = None,
             updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Apply a partial update. Raises ValueError on bad input, ConflictError on a stale precondition."""
    board = validate_board(board)
    task_id = validate_task_id(task_id)
    clean = normalize_updates(updates)
    expected = _validate_if_updated_at(if_updated_at)
    with _connection() as conn:
        # Take the write lock BEFORE reading the row: with the default deferred transaction two writers can both read the same
        # updated_at, both pass the precondition below, and the second silently overwrites the first.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM ticket_meta WHERE board = ? AND task_id = ?",
                           (board, task_id)).fetchone()
        if expected is not None:
            if row is None:
                raise ConflictError("There is no ticket metadata for this ticket yet.", None)
            if int(row["updated_at"]) != expected:
                raise ConflictError("The ticket metadata changed since you read it.", _item(row))
        now = _now_ms()
        if row is None:
            values = {key: clean.get(key) for key in _FIELDS}
            conn.execute(
                "INSERT INTO ticket_meta (board, task_id, size, due, milestone, updated_at, updated_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (board, task_id, values["size"], values["due"], values["milestone"], now, updated_by),
            )
        else:
            merged = {key: (clean[key] if key in clean else row[key]) for key in _FIELDS}
            conn.execute(
                "UPDATE ticket_meta SET size = ?, due = ?, milestone = ?, updated_at = ?, updated_by = ? "
                "WHERE board = ? AND task_id = ?",
                (merged["size"], merged["due"], merged["milestone"], now,
                 updated_by if updated_by is not None else row["updated_by"], board, task_id),
            )
        stored = conn.execute("SELECT * FROM ticket_meta WHERE board = ? AND task_id = ?",
                              (board, task_id)).fetchone()
    return _item(stored)


def export_items(board: Any = None) -> List[Dict[str, Any]]:
    """Every row as a flat object. *board* limits it to one board."""
    sql = "SELECT * FROM ticket_meta"
    params: List[Any] = []
    if board is not None:
        sql += " WHERE board = ?"
        params.append(validate_board(board))
    sql += " ORDER BY board, task_id"
    with _connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [{"board": row["board"], "task_id": row["task_id"], **_item(row)} for row in rows]


def prune(board: Any, live_ids: Any, dry_run: bool = True, allow_empty: bool = False) -> Dict[str, Any]:
    """Delete (or just report) rows of *board* whose task_id is not in *live_ids*."""
    board = validate_board(board)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be true or false.")
    if not isinstance(allow_empty, bool):
        raise ValueError("allow_empty must be true or false.")
    if not isinstance(live_ids, (list, tuple)):
        raise ValueError("live_ids must be a list of task ids.")
    live = {validate_task_id(task_id) for task_id in live_ids}
    if not live and not allow_empty:
        raise ValueError("Refusing to prune with an empty live_ids list; pass allow_empty: true to "
                         "delete every row of this board.")
    with _connection() as conn:
        rows = conn.execute("SELECT task_id FROM ticket_meta WHERE board = ? ORDER BY task_id",
                            (board,)).fetchall()
        dead = [row["task_id"] for row in rows if row["task_id"] not in live]
        if not dry_run and dead:
            conn.executemany("DELETE FROM ticket_meta WHERE board = ? AND task_id = ?",
                             [(board, task_id) for task_id in dead])
    if dry_run:
        return {"dry_run": True, "would_delete": dead}
    return {"dry_run": False, "deleted": dead}


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
