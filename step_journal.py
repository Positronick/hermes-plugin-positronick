"""Conduit CD2: the step journal, one row per tool call in the plugin's own ``steps.db``.

``pre_tool_call`` inserts a row when the call starts; ``post_tool_call`` closes it (``ended_at``, ``outcome``). A row that never closes,
for a tool that is not read-only, is how a later card (CD3) can tell that a run stopped halfway through a step. This card only writes.

Rules this module keeps (spec ``design/conduit/spec.md`` §3 and Daneel's rulings on card t_9f53ae43):
- **It never blocks or slows a tool.** On stock Hermes a ``pre_tool_call`` callback that raises or overruns blocks the tool on every
  profile (``plugins_dispatch.py`` fail-closed), so :func:`on_pre_tool_call` has one outer ``try`` and ALWAYS returns ``None``. Its only
  waits are the cached settings read and the 0.02 s sqlite busy wait on its own connection (measured
  worst case about 0.08 s per write, 77 ms in QA's run, against a file another process holds).
- **It does nothing when the ``journal`` setting is off** (the default): no connection, no file, no row. The setting is read through the
  live ``positronick_step_settings`` module (a module bound at import goes stale after a helper reload). An unreadable settings store is
  "off" (``step_settings.effective`` answers all three switches ``False``).
- **A step it cannot write is not lost at once.** A failed insert (busy past 0.02 s, table missing, disk full, anything) puts the step in the
  in-memory :data:`unjournaled` dict (at most :data:`UNJOURNALED_MAX`, oldest dropped first). :func:`on_post_tool_call` then tries to write
  the whole row with ``late=1``; if that fails too the step is logged at WARNING and dropped.
- **What lands in ``args``**: the arguments as JSON, redacted in two passes with stock ``agent.redact.redact_sensitive_text(..., force=True)`` (every string leaf and
  dict key alone, then the whole JSON text) and only then cut to :data:`ARGS_MAX` characters. If the redactor cannot be imported or raises, or the JSON is longer than :data:`REDACT_INPUT_MAX` (8,000: the whole
  text must be redacted before it is cut, and two passes over a large input would slow the tool), ``args`` is NULL. Tool output is never stored.
- One connection per call (not per thread: stock runs every ``pre_tool_call`` callback on a fresh daemon thread, so a thread-local
  connection would never be reused), always with ``timeout=0.02``, ``PRAGMA busy_timeout=20``, WAL and ``synchronous=NORMAL``. The hot path
  opens the file ``mode=rw``: a missing ``steps.db`` is never created from a hook, only by :func:`init_db` (called in ``register()``).

Pure stdlib at module load; ``agent.redact`` is imported inside the hook.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LOG = logging.getLogger("positronick.step_journal")

USER_VERSION = 1
ARGS_MAX = 200
REDACT_INPUT_MAX = 8_000  # QA: at 50,000 one pre_tool_call cost up to 472 ms; at 8,000 every shape costs under 15 ms CPU
UNJOURNALED_MAX = 1000
PRUNE_MAX_AGE_SECONDS = 7 * 24 * 3600
PRUNE_MAX_ROWS = 50_000
BUSY_SECONDS = 0.02  # QA measured 8 writers x 300 inserts: 0 s lost 1023/2400, 0.02 s lost 3/2400 (worst wait 77 ms), 0.2 s lost none but a held lock cost 0.4-0.55 s
OUTCOME_MAX = 32

_SCHEMA = """
CREATE TABLE IF NOT EXISTS steps (
    id           INTEGER PRIMARY KEY,
    session_id   TEXT,
    turn_id      TEXT,
    tool_call_id TEXT,
    tool         TEXT,
    args         TEXT,
    read_only    INTEGER,
    profile      TEXT,
    kanban_task  TEXT,
    kanban_run   TEXT,
    pid          INTEGER,
    started_at   REAL,
    ended_at     REAL NULL,
    outcome      TEXT NULL,
    late         INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS steps_session_ended ON steps (session_id, ended_at);
CREATE INDEX IF NOT EXISTS steps_task_ended ON steps (kanban_task, ended_at);
"""
_COLUMNS = ("session_id", "turn_id", "tool_call_id", "tool", "args", "read_only", "profile", "kanban_task", "kanban_run", "pid",
            "started_at", "ended_at", "outcome", "late")


def _load_by_path(name: str, filename: str):
    """The same module object the rest of the plugin uses (by name), loaded by path when nobody has yet."""
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_by_path("positronick_ticket_meta", "ticket_meta.py")
plan_mode = _load_by_path("positronick_plan_mode", "plan_mode.py")
step_settings = _load_by_path("positronick_step_settings", "step_settings.py")


def _steps():
    """The step-settings module as the plugin holds it NOW (``__init__._refresh_helpers`` replaces helpers after a hot update)."""
    return sys.modules.get("positronick_step_settings") or step_settings


def _plan():
    return sys.modules.get("positronick_plan_mode") or plan_mode


def _meta():
    return sys.modules.get("positronick_ticket_meta") or ticket_meta


# -- location, connection, schema --------------------------------------------------------------------------------------
def steps_db_path() -> Path:
    """``steps.db`` beside the plugin database: ``<root home>/plugin-data/positronick/steps.db`` (D2)."""
    return _meta().db_path().parent / "steps.db"


def _pragmas(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA busy_timeout={int(BUSY_SECONDS * 1000)}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")


def _connect(*, create: bool = False) -> sqlite3.Connection:
    """A fresh connection to ``steps.db``. The hot path (``create=False``) never creates the file or its folder."""
    path = steps_db_path()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=BUSY_SECONDS)
    else:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=BUSY_SECONDS)
    try:
        _pragmas(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def init_db() -> None:
    """Create ``steps.db``, its table and indexes, and stamp ``user_version`` 1. Idempotent. Called from ``register()``, never from a hook."""
    conn = _connect(create=True)
    try:
        with conn:
            conn.executescript(_SCHEMA)
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) < USER_VERSION:
                conn.execute(f"PRAGMA user_version={USER_VERSION}")
    finally:
        conn.close()


def prune(now: Optional[float] = None) -> int:
    """Delete rows started more than 7 days ago, then the oldest rows past 50,000. Returns how many were deleted. Raises on a database error."""
    stamp = time.time() if now is None else float(now)
    conn = _connect()
    try:
        with conn:
            deleted = conn.execute("DELETE FROM steps WHERE started_at < ?", (stamp - PRUNE_MAX_AGE_SECONDS,)).rowcount
            deleted += conn.execute("DELETE FROM steps WHERE id <= (SELECT id FROM steps ORDER BY id DESC LIMIT 1 OFFSET ?)",
                                    (PRUNE_MAX_ROWS,)).rowcount
        return max(0, deleted)
    finally:
        conn.close()


# -- what a step is ----------------------------------------------------------------------------------------------------
def is_read_only(tool: Any) -> bool:
    """D10: a tool on plan mode's own read-only list is safe to repeat even if its step never ended."""
    try:
        return isinstance(tool, str) and tool in _plan().ALLOWED_TOOLS
    except Exception:  # noqa: BLE001 - unknown is "not read-only": the conservative answer
        return False


def _redact_leaves(value: Any, redact: Any) -> Any:
    """``value`` (plain JSON types) with every string leaf and dict key redacted on its own, so a newline is still a newline."""
    if isinstance(value, str):
        return redact(value, force=True)
    if isinstance(value, list):
        return [_redact_leaves(item, redact) for item in value]
    if isinstance(value, dict):
        return {redact(str(key), force=True): _redact_leaves(item, redact) for key, item in value.items()}
    return value


def _redacted_args(args: Any) -> Optional[str]:
    """The arguments as redacted JSON cut to ARGS_MAX characters, or None when they cannot be made safe to keep.

    Two passes, both before the cut. First every string leaf alone: ``json.dumps`` turns a newline into the two characters ``\\n``,
    and stock's line-anchored passes (``password: x`` on line 2 of a YAML file, a partial PEM key) only fire on a real newline.
    Then the whole JSON text, which still sees ``"password": "x"`` pairs that a lone leaf cannot.
    """
    try:
        text = json.dumps(args if args is not None else {}, ensure_ascii=False, default=str, sort_keys=True)
        if len(text) > REDACT_INPUT_MAX:
            return None
        from agent.redact import redact_sensitive_text  # stock's redactor; no import, no args

        leaves = _redact_leaves(json.loads(text), redact_sensitive_text)
        cleaned = redact_sensitive_text(json.dumps(leaves, ensure_ascii=False, sort_keys=True), force=True)
        return cleaned[:ARGS_MAX] if isinstance(cleaned, str) else None
    except Exception:  # noqa: BLE001 - a redactor that cannot run stores nothing rather than the raw text
        return None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _env(name: str) -> Optional[str]:
    return os.environ.get(name, "").strip() or None


# -- the in-memory list of steps that could not be written -------------------------------------------------------------
unjournaled: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_lock = threading.Lock()
_counter = 0
_warned: set = set()


def reset() -> None:
    """Forget the unjournaled steps and the warnings already given (tests)."""
    global _counter
    with _lock:
        unjournaled.clear()
        _warned.clear()
        _counter = 0


def _remember(row: Dict[str, Any]) -> None:
    """Keep an unwritten step, oldest dropped first past UNJOURNALED_MAX. A step with no tool_call_id gets a key of its own."""
    global _counter
    with _lock:
        key = row["tool_call_id"]
        if not key or key in unjournaled:
            _counter += 1
            key = f"\x00nocall-{_counter}"
        unjournaled[key] = row
        while len(unjournaled) > UNJOURNALED_MAX:
            unjournaled.popitem(last=False)


def _take(session_id: str, tool_call_id: str, tool: str) -> Optional[Dict[str, Any]]:
    """Remove and return the unwritten step this post-call belongs to: by tool_call_id; only a post with NO id takes the oldest id-less step of the same session and tool."""
    with _lock:
        if tool_call_id:  # an id that matches nothing closes nothing: the fallback below is for calls that have no id
            return unjournaled.pop(tool_call_id, None)
        for key, row in unjournaled.items():
            if row["session_id"] == session_id and row["tool"] == tool and not row["tool_call_id"]:
                return unjournaled.pop(key)
    return None


def _warn_once(key: str, message: str, *args: Any) -> None:
    """One WARNING per kind of failure per process, then DEBUG: a locked file must not flood the log at one line per tool call."""
    with _lock:
        first = key not in _warned
        _warned.add(key)
    (LOG.warning if first else LOG.debug)(message, *args)


# -- the hooks -----------------------------------------------------------------------------------------------------------
def _journal_on() -> Tuple[bool, str]:
    """(is the journal on for this profile, the profile name). Any failure is (False, ''): off."""
    try:
        steps = _steps()
        profile = steps.profile_name()
        return steps.effective(profile).get("journal") is True, profile
    except Exception:  # noqa: BLE001
        return False, ""


def _insert(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    marks = ", ".join("?" for _ in _COLUMNS)
    with conn:
        conn.execute(f"INSERT INTO steps ({', '.join(_COLUMNS)}) VALUES ({marks})", tuple(row[c] for c in _COLUMNS))


def _write_row(row: Dict[str, Any]) -> None:
    conn = _connect()
    try:
        _insert(conn, row)
    finally:
        conn.close()


def on_pre_tool_call(tool_name: Any = "", args: Any = None, session_id: Any = "", turn_id: Any = "", tool_call_id: Any = "",
                     **_kwargs: Any) -> None:
    """Insert a row for this call when the journal is on. ALWAYS returns None, whatever happens (stock blocks the tool on a raise)."""
    try:
        on, profile = _journal_on()
        if not on:
            return None
        tool = _text(tool_name)
        row = {
            "session_id": _text(session_id), "turn_id": _text(turn_id), "tool_call_id": _text(tool_call_id), "tool": tool,
            "args": _redacted_args(args), "read_only": int(is_read_only(tool)), "profile": profile or None,
            "kanban_task": _env("HERMES_KANBAN_TASK"), "kanban_run": _env("HERMES_KANBAN_RUN_ID"), "pid": os.getpid(),
            "started_at": time.time(), "ended_at": None, "outcome": None, "late": 0,
        }
        try:
            _write_row(row)
        except Exception as exc:  # noqa: BLE001 - the tool still runs; the post hook tries once more
            _remember(row)
            _warn_once("insert", "step journal: could not write a step (%s: %s); keeping it in memory for the post hook",
                       type(exc).__name__, str(exc)[:120])
    except BaseException as exc:  # noqa: BLE001 - nothing may escape: a raise here blocks the tool
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        try:
            LOG.debug("step journal pre_tool_call failed", exc_info=True)
        except Exception:  # noqa: BLE001
            pass
    return None


def _outcome(status: Any) -> Optional[str]:
    return status.strip().lower()[:OUTCOME_MAX] if isinstance(status, str) and status.strip() else None


def _close_open_row(conn: sqlite3.Connection, session_id: str, tool_call_id: str, tool: str, ended: float, outcome: Optional[str]) -> int:
    """Close the open row with this tool_call_id; only when the post has no id, the oldest open row of the same session, tool and process."""
    with conn:
        if tool_call_id:
            cursor = conn.execute(
                "UPDATE steps SET ended_at = ?, outcome = ? WHERE id = (SELECT id FROM steps "
                "WHERE tool_call_id = ? AND ended_at IS NULL ORDER BY id LIMIT 1)",
                (ended, outcome, tool_call_id))
            return cursor.rowcount  # an id that matches no open row closes nothing: another call that is still running must stay open
        # No id at all: the oldest open row of the same session, tool and process. The same process only: an open row left by a process that died is the very signal CD3 reads, not ours to close.
        cursor = conn.execute(
            "UPDATE steps SET ended_at = ?, outcome = ? WHERE id = (SELECT id FROM steps "
            "WHERE session_id = ? AND tool = ? AND pid = ? AND ended_at IS NULL ORDER BY id LIMIT 1)",
            (ended, outcome, session_id, tool, os.getpid()))
        return cursor.rowcount


def on_post_tool_call(tool_name: Any = "", session_id: Any = "", tool_call_id: Any = "", status: Any = None, **_kwargs: Any) -> None:
    """Close this call's row, or write the step that could not be written at pre time (``late=1``). Never raises."""
    try:
        on, _profile = _journal_on()
        if not on:
            return None
        tool, session, call = _text(tool_name), _text(session_id), _text(tool_call_id)
        ended, outcome = time.time(), _outcome(status)
        pending = _take(session, call, tool)
        if pending is not None:
            pending.update(ended_at=ended, outcome=outcome, late=1)
            try:
                _write_row(pending)
            except Exception as exc:  # noqa: BLE001
                _warn_once("late", "step journal: dropped a step that could not be written (%s: %s)", type(exc).__name__, str(exc)[:120])
            return None
        conn = _connect()
        try:
            _close_open_row(conn, session, call, tool, ended, outcome)
        finally:
            conn.close()
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        try:
            _warn_once("post", "step journal: could not close a step (%s: %s)", type(exc).__name__, str(exc)[:120])
        except Exception:  # noqa: BLE001
            pass
    return None


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
