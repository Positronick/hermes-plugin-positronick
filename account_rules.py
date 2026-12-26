"""The person's rules for switching accounts: for all bots, with an override per bot.

* ``tickets`` (default true): a ticket's used-up account is set aside, so its next run takes the next one (``account_switch.py``).
* ``early_percent`` (default null, 50 to 95): from which percentage an account counts as used up. ``account_state.py`` uses it in place of 100; nothing
  switches early yet.
* ``notify`` (default false): tell the person when a bot changes account. Stored only; nothing sends a notice yet.

Built like ``proxy_settings.py``, in the same database (``ticket_meta.py`` owns the schema). Scopes are ``global`` and ``bot:<profile>``, and a NULL column means
"inherit": a bot inherits global, global inherits :data:`DEFAULTS`. A ``false`` that GLOBAL set on ``tickets`` is a kill switch no bot row can switch back on.

Failing safe: :func:`effective` never raises. When the rules cannot be read it answers ``tickets: false`` and an ``error``, so nothing is written to any
account. There is no cache: it is read when an account is refused or when somebody asks for the state, not on every tool call.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = Path(__file__).stem
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + Path(filename).stem


def _helper(filename: str):
    """A sibling module by path, reusing sys.modules under this module's prefix."""
    name = _sibling_module_name(filename)
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _helper("ticket_meta.py")
ConflictError = ticket_meta.ConflictError
validate_scope = ticket_meta.validate_scope

DEFAULTS: Dict[str, Any] = {"tickets": True, "early_percent": None, "notify": False}
_BOOL_FIELDS = ("tickets", "notify")
EARLY_MIN = 50
EARLY_MAX = 95


# -- validation -------------------------------------------------------------------------------------------------------
def normalize_updates(updates: Any) -> Dict[str, Any]:
    """Validate a partial update and return database values (bools as 0/1, None clears to inherit). Only the keys present are returned."""
    if not isinstance(updates, dict):
        raise ValueError("the update must be a JSON object.")
    unknown = sorted(set(updates) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}. Allowed: {', '.join(DEFAULTS)}.")
    clean: Dict[str, Any] = {}
    for key, raw in updates.items():
        if raw is None:
            clean[key] = None
        elif key in _BOOL_FIELDS:
            if not isinstance(raw, bool):
                raise ValueError(f"{key} must be true, false or null.")
            clean[key] = int(raw)
        else:
            if isinstance(raw, bool) or not isinstance(raw, int) or not EARLY_MIN <= raw <= EARLY_MAX:
                raise ValueError(f"early_percent must be an integer from {EARLY_MIN} to {EARLY_MAX}, or null.")
            clean[key] = raw
    return clean


def _rules(row: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {"scope": row["scope"]}
    for field in DEFAULTS:
        value = row[field]
        result[field] = bool(value) if field in _BOOL_FIELDS and value is not None else value
    return {**result, "updated_at": int(row["updated_at"]), "updated_by": row["updated_by"]}


def _check_unchanged(row: Any, expected: Optional[int]) -> None:
    if expected is None:
        return
    if row is None:
        raise ConflictError("There are no account rules for that scope any more.", None)
    if int(row["updated_at"]) != expected:
        raise ConflictError("The account rules changed since you read them.", _rules(row))


# -- reads / writes ---------------------------------------------------------------------------------------------------
def list_rules() -> Dict[str, Any]:
    """``{"global": row|None, "bots": {name: row}}``, the stored rows with their nulls."""
    result: Dict[str, Any] = {"global": None, "bots": {}}
    for row in ticket_meta.read_rows("account_rules", "1 ORDER BY scope"):
        if row["scope"] == "global":
            result["global"] = _rules(row)
        else:
            result["bots"][row["scope"].removeprefix("bot:")] = _rules(row)
    return result


def put_rules(scope: Any, updates: Any, *, if_updated_at: Any = None, updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Apply a partial update. Raises ValueError on bad input, ConflictError on a stale precondition."""
    scope = validate_scope(scope)
    clean = normalize_updates(updates)
    expected = ticket_meta._validate_if_updated_at(if_updated_at)
    with ticket_meta._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")  # before the read, so two writers cannot both pass the precondition
        row = conn.execute("SELECT * FROM account_rules WHERE scope = ?", (scope,)).fetchone()
        _check_unchanged(row, expected)
        merged = {field: clean[field] if field in clean else row[field] if row is not None else None for field in DEFAULTS}
        now = ticket_meta._now_ms() if row is None else max(ticket_meta._now_ms(), int(row["updated_at"]) + 1)
        conn.execute("INSERT OR REPLACE INTO account_rules (scope, tickets, early_percent, notify, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?)",
                     (scope, *(merged[field] for field in DEFAULTS), now, updated_by))
        return _rules(conn.execute("SELECT * FROM account_rules WHERE scope = ?", (scope,)).fetchone())


def delete_rules(scope: Any, *, if_updated_at: Any = None) -> bool:
    """Delete one scope's row, so that it inherits again. True when there was one. Raises ConflictError on a stale precondition."""
    scope = validate_scope(scope)
    expected = ticket_meta._validate_if_updated_at(if_updated_at)
    with ticket_meta._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_unchanged(conn.execute("SELECT * FROM account_rules WHERE scope = ?", (scope,)).fetchone(), expected)
        return conn.execute("DELETE FROM account_rules WHERE scope = ?", (scope,)).rowcount > 0


def effective(profile: Optional[str] = None) -> Dict[str, Any]:
    """The rules a bot goes by: default < global < bot, with ``source`` per field. Never raises: rules that can't be read are ``tickets: false`` and ``error``.

    A profile name that is not a valid scope has no row of its own and gets the global rules.
    """
    try:
        bot_scope = f"bot:{profile}"
        rows = {row["scope"]: _rules(row) for row in ticket_meta.read_rows("account_rules", "scope IN ('global', ?)", (bot_scope,))}
        result, source = dict(DEFAULTS), dict.fromkeys(DEFAULTS, "default")
        for scope, origin in (("global", "global"), (bot_scope, "bot")):
            for field in DEFAULTS:
                value = rows[scope][field] if scope in rows else None
                killed = field == "tickets" and source[field] == "global" and result[field] is False
                if value is not None and not killed:
                    result[field], source[field] = value, origin
        return {**result, "source": source}
    except Exception as exc:  # noqa: BLE001 - only the kind of error: its text can hold a path
        return {**DEFAULTS, "tickets": False, "source": dict.fromkeys(DEFAULTS, "default"), "error": type(exc).__name__}


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
