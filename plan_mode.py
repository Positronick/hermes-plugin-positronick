"""Plan mode (D-C2, D-C3, D-C5): a per-chat flag the Positronick app sets over REST; while it is on, the plugin's ``pre_tool_call`` hook
blocks every tool that is not on a short read-only allowlist, and the model ends with ``propose_plan``.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals. The table ``plan_mode`` lives in the same ``<root home>/plugin-data/positronick/data.db``
as every other plugin table (``ticket_meta.py`` owns the connection and creates the table on every open), so the dashboard route, a bot's
plugin host and the gateway all see one answer. There is NO in-memory cache: a route may run in another process than the hook that asks,
so every check is one indexed SELECT. No row means off.

Fail closed: the hook cannot tell "off" from "unknown" when the database is unreadable, so an unreadable database blocks every tool that
is not on the allowlist (the allowlisted tools never touch the database).
"""
from __future__ import annotations

import importlib.util
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_NAME = "positronick"

# D-C5: everything else is blocked, unknown and MCP tools included. The shell (`terminal`) is NOT here: Q1 was decided as "blocked entirely".
D_C5_TOOLS = frozenset({
    "read_file", "search_files", "web_search", "web_extract", "session_search", "skill_view", "skills_list",
    "vision_analyze", "todo_list", "clarify", "propose_plan", "ticket_meta_get", "pins_list",
})
# NOT in D-C5, added because stock Hermes defers every plugin tool (propose_plan, ticket_meta_get, pins_list) behind its Tool Search bridge: the
# model can only reach propose_plan by tool_search / tool_describe (agent loop, tools/tool_search.py ``is_deferrable_tool_name``: a plugin tool
# defers), and the dev proof showed D-C5 alone blocks them, so plan mode could never end. Both are catalog reads. The third bridge tool,
# ``tool_call``, is NOT here: stock unwraps it before the hook runs, so the hook sees (and blocks) the real tool it wraps, and a ``tool_call``
# that reaches the hook as itself (a connector batch) stays blocked.
BRIDGE_READ_TOOLS = frozenset({"tool_search", "tool_describe"})
ALLOWED_TOOLS = D_C5_TOOLS | BRIDGE_READ_TOOLS

BLOCKED_MESSAGE = "Plan mode is on: {tool} can change things, so it is not run. Read and plan only, then call propose_plan."
UNKNOWN_MESSAGE = ("Plan mode could not be checked ({reason}), so {tool} is not run. Read and plan only, then call propose_plan.")
PLAN_CONTEXT = "PLAN MODE is on. Read and investigate only; change nothing. Finish with propose_plan, then stop."
PROPOSE_PLAN_RESULT = "Plan shown to the person. Stop here and wait for their reply; do not start the work."

# D-C3 caps. The spec gives no cap for a step id or a question's length: 64 and 400 are this module's choice.
MAX_TITLE = 120
MAX_SUMMARY = 1000
MAX_STEPS = 40
MAX_STEP_ID = 64
MAX_STEP_CONTENT = 400
MAX_MARKDOWN = 12000
MAX_QUESTIONS = 5
MAX_QUESTION = 400


def _load_helper(name: str, filename: str):
    """Load a sibling module by path (Hermes loads a plugin's files outside a package), reusing sys.modules."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_helper("positronick_ticket_meta", "ticket_meta.py")
app_chats = _load_helper("positronick_app_chats", "app_chats.py")


@contextmanager
def _connection():
    conn = ticket_meta.connect()
    try:
        with conn:  # commit on success, roll back on error
            yield conn
    finally:
        conn.close()


def validate_session_id(value: Any) -> str:
    """The same id rule as the app-chat mark (D-C2 says so): one rule, one place."""
    return app_chats.validate_session_id(value)


def validate_on(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("on must be true or false.")
    return value


_LINEAGE_CTE = (
    "WITH RECURSIVE lineage(id) AS (SELECT ? UNION "
    "SELECT CASE WHEN l.old_id = lineage.id THEN l.new_id ELSE l.old_id END "
    "FROM plan_mode_links l JOIN lineage ON l.old_id = lineage.id OR l.new_id = lineage.id) "
)


# -- the flag ---------------------------------------------------------------------------------------------------------
def set_mode(session_id: Any, on: Any) -> Dict[str, Any]:
    """Switch plan mode on or off for one chat. Idempotent: a second ``on`` keeps the first ``since``; ``off`` removes the row of this id AND of
    every id in its compaction lineage (see ``copy_state``), whichever id the caller holds."""
    session_id = validate_session_id(session_id)
    on = validate_on(on)
    with _connection() as conn:
        if on:
            conn.execute(
                'INSERT INTO plan_mode (session_id, "on", since) VALUES (?, 1, ?) '
                'ON CONFLICT(session_id) DO UPDATE SET "on" = 1, '
                'since = CASE WHEN plan_mode."on" = 1 AND plan_mode.since IS NOT NULL THEN plan_mode.since ELSE excluded.since END',
                (session_id, time.time()),
            )
        else:
            # Off clears the whole lineage in ONE statement (atomic against a compaction writing a link at the same moment): the id given,
            # and every id connected to it through plan_mode_links in either direction, transitively (UNION, so a cycle ends).
            conn.execute(_LINEAGE_CTE + "DELETE FROM plan_mode WHERE session_id IN (SELECT id FROM lineage)", (session_id,))
    return get_mode(session_id)


def get_mode(session_id: Any) -> Dict[str, Any]:
    """``{on, since}``: ``{false, null}`` when there is no row. Raises on a database error."""
    session_id = validate_session_id(session_id)
    with _connection() as conn:
        row = conn.execute('SELECT "on", since FROM plan_mode WHERE session_id = ?', (session_id,)).fetchone()
    if row is None or not row["on"]:
        return {"on": False, "since": None}
    return {"on": True, "since": row["since"]}


def is_on(*ids: Any) -> bool:
    """True when any given non-empty id has an ``on`` row. Empty and non-string ids are ignored.
    Raises on a database error: the caller decides what unknown means (the tool hook blocks, the prompt hook adds nothing)."""
    wanted = [i for i in ids if isinstance(i, str) and i]
    if not wanted:
        return False
    marks = ",".join("?" for _ in wanted)
    with _connection() as conn:
        row = conn.execute(f'SELECT 1 FROM plan_mode WHERE "on" = 1 AND session_id IN ({marks}) LIMIT 1', wanted).fetchone()
    return row is not None


def copy_state(old: Any, new: Any) -> bool:
    """Carry an ``on`` row from ``old`` to ``new`` (a compressed chat gets a new session id). True when a row was written.
    Nothing happens for an empty or equal id, or when ``old`` is not on. An existing row of ``new`` is kept.
    When ``old`` is on, the link old -> new is recorded (even when ``new`` already has a row), so that ``set_mode(off)`` for either id clears both:
    the hook matches the session id OR the conversation id (the lineage root), so both ids can block."""
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new or old == new:
        return False
    validate_session_id(new)
    with _connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO plan_mode_links (old_id, new_id) SELECT ?, ? WHERE EXISTS "
            '(SELECT 1 FROM plan_mode WHERE session_id = ? AND "on" = 1)',
            (old, new, old),
        )
        cur = conn.execute(
            'INSERT OR IGNORE INTO plan_mode (session_id, "on", since) SELECT ?, "on", since FROM plan_mode WHERE session_id = ? AND "on" = 1',
            (new, old),
        )
        return cur.rowcount > 0


# -- the hooks' decisions (pure, so a test can drive them without Hermes) ----------------------------------------------
def block_message(tool_name: Any, session_id: Any = "", conversation_id: Any = "") -> Optional[str]:
    """The message that blocks this tool call, or None to let it run. Fails closed: a database error blocks."""
    if isinstance(tool_name, str) and tool_name in ALLOWED_TOOLS:
        return None  # read-only by D-C5: no lookup, so a broken database never stops reading
    shown = tool_name if isinstance(tool_name, str) and tool_name else "this tool"
    try:
        if not is_on(session_id, conversation_id):
            return None
    except Exception as exc:  # noqa: BLE001 - unknown is not off
        return UNKNOWN_MESSAGE.format(tool=shown, reason=type(exc).__name__)
    return BLOCKED_MESSAGE.format(tool=shown)


def context_for(session_id: Any) -> Optional[str]:
    """The line pre_llm_call adds while plan mode is on for this session. Any database error adds nothing: the tool block still holds."""
    try:
        return PLAN_CONTEXT if is_on(session_id) else None
    except Exception:  # noqa: BLE001
        return None


# -- propose_plan (D-C3) ----------------------------------------------------------------------------------------------
def _text(value: Any, name: str, cap: int, required: bool = True) -> Optional[str]:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"{name} must be {'a non-empty ' if required else 'a '}string.")
    if len(value) > cap:
        raise ValueError(f"{name} must be at most {cap} characters (got {len(value)}).")
    return value


def validate_plan(args: Any) -> Dict[str, Any]:
    """Check propose_plan's arguments against D-C3. Raises ValueError with a sentence the model can act on."""
    if not isinstance(args, dict):
        raise ValueError("propose_plan takes an object with title and steps.")
    unknown = sorted(set(args) - {"title", "summary", "steps", "plan_markdown", "questions"})
    if unknown:
        raise ValueError(f"Unknown parameter(s): {', '.join(unknown)}. Allowed: title, summary, steps, plan_markdown, questions.")
    plan: Dict[str, Any] = {"title": _text(args.get("title"), "title", MAX_TITLE)}
    summary = _text(args.get("summary"), "summary", MAX_SUMMARY, required=False)
    if summary is not None:
        plan["summary"] = summary
    steps = args.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError(f"steps must be a list of 1 to {MAX_STEPS} steps.")
    clean: List[Dict[str, Any]] = []
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise ValueError(f"step {index} must be an object with id and content.")
        extra = sorted(set(step) - {"id", "content", "parent"})
        if extra:
            raise ValueError(f"step {index} has unknown field(s): {', '.join(extra)}. Allowed: id, content, parent.")
        item = {"id": _text(step.get("id"), f"step {index} id", MAX_STEP_ID),
                "content": _text(step.get("content"), f"step {index} content", MAX_STEP_CONTENT)}
        parent = _text(step.get("parent"), f"step {index} parent", MAX_STEP_ID, required=False)
        if parent is not None:
            item["parent"] = parent
        clean.append(item)
    plan["steps"] = clean
    markdown = _text(args.get("plan_markdown"), "plan_markdown", MAX_MARKDOWN, required=False)
    if markdown is not None:
        plan["plan_markdown"] = markdown
    questions = args.get("questions")
    if questions is not None:
        if not isinstance(questions, list) or len(questions) > MAX_QUESTIONS:
            raise ValueError(f"questions must be a list of at most {MAX_QUESTIONS} strings.")
        plan["questions"] = [_text(q, f"question {i}", MAX_QUESTION) for i, q in enumerate(questions, start=1)]
    return plan


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
