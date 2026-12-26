"""Plan mode (D-C2, D-C3, D-C5): a per-chat flag the Positronick app sets over REST; while it is on, the plugin's ``pre_tool_call`` hook
blocks every tool that is not on a short read-only allowlist, and the model ends with ``propose_plan``.

Pure stdlib: sqlite3, no FastAPI, no Hermes internals. The table ``plan_mode`` lives in the same ``<root home>/plugin-data/positronick/data.db``
as every other plugin table (``ticket_meta.py`` owns the connection and creates the table on every open), so the dashboard route, a bot's
plugin host and the gateway all see one answer. There is NO in-memory cache: a route may run in another process than the hook that asks,
so every check is one indexed SELECT. No row means off.

Fail closed, but only where plan mode may be on. Every ``on`` also writes a marker file (one per stored id, ``plan-on/<sha256 of the id>.on`` next
to ``data.db``) and every ``off`` removes the markers of the whole lineage. When the database cannot be read, the hook asks the marker: no marker
for the session or conversation id means "not in plan mode" (a broken database must not stop every bot on a Hermes), a marker means blocked,
and a marker that cannot be read either means blocked. The allowlisted tools never touch the database or the markers.

Codex runtime: Codex's own shell and apply_patch never reach ``pre_tool_call``, so plan mode cannot be enforced there. ``turn_block_message``
(used by ``pre_llm_call``) refuses the turn of a plan-mode chat when ANY selector in the config says ``codex_app_server`` (``model.openai_runtime`` /
``model.api_mode``, any ``providers.*`` or ``custom_providers[]`` entry, any fallback entry: ``_any_entry_says_codex``), when the route stored on the
chat's session row says so (a resumed chat keeps it after ``/codex-runtime auto``), or when either cannot be read.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_NAME = "positronick"
_log = logging.getLogger("positronick.plan_mode")

# D-C5: everything else is blocked, unknown and MCP tools included. The shell (`terminal`) is NOT here: it is blocked entirely.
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
# A bot may read its own cards while it plans, so it does not ask what was already answered. Posting and closing one stay blocked.
CARD_READ_TOOLS = frozenset({"positronick_cards"})
ALLOWED_TOOLS = D_C5_TOOLS | BRIDGE_READ_TOOLS | CARD_READ_TOOLS

BLOCKED_MESSAGE = "Plan mode is on: {tool} can change things, so it is not run. Read and plan only, then call propose_plan."
UNKNOWN_MESSAGE = ("Plan mode could not be checked ({reason}), so {tool} is not run. Read and plan only, then call propose_plan.")
PLAN_CONTEXT = "PLAN MODE is on. Read and investigate only; change nothing. Finish with propose_plan, then stop."
CODEX_MESSAGE = ("Plan mode is on, but this chat may run on the Codex runtime ({reason}), where Codex's own shell and file edits cannot be stopped, "
                 "so this turn is not run. Turn plan mode off, or switch with /codex-runtime auto.")
# The 409 of ``PUT on`` opens with this sentence: the README says the same.
CODEX_REFUSAL = ("Plan mode is off on this Hermes while any provider or fallback in its config uses the Codex runtime (`codex_app_server`): "
                 "Codex's own tools can't be blocked.")
PROPOSE_PLAN_RESULT = "Plan shown to the person. Stop here and wait for their reply; do not start the work."

# D-C3 caps. 64 for a step id and 400 for a question are this module's own choice.
MAX_TITLE = 120
MAX_SUMMARY = 1000
MAX_STEPS = 40
MAX_STEP_ID = 64
MAX_STEP_CONTENT = 400
MAX_MARKDOWN = 12000
MAX_QUESTIONS = 5
MAX_QUESTION = 400


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = Path(__file__).stem
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + Path(filename).stem


def _load_helper(filename: str):
    """Load a sibling module by path (Hermes loads a plugin's files outside a package), reusing sys.modules under this module's prefix."""
    name = _sibling_module_name(filename)
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ticket_meta = _load_helper("ticket_meta.py")
app_chats = _load_helper("app_chats.py")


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


# -- the marker ---------------------------------------------------------------------------------------------------------
# One small file per stored id that is (or may be) in plan mode. The marker and the row change are ONE serialised step: ``on`` writes the marker, then
# the row, and ``off`` deletes the rows, then removes the markers, each inside its own BEGIN IMMEDIATE transaction, before COMMIT. Two calls for the same
# chat therefore cannot interleave (the second waits for the write lock), and a file operation that fails rolls the whole transaction back: no row
# without its marker. A marker is read only when the database fails. A crash after the marker write and before the commit leaves a stray marker
# (harmless: it is read only when the database fails, and the next ``off`` clears it). The file name is the sha256
# of the id: any id the route accepts is a safe name (".." included), and two ids never share a file on a case-insensitive disk.
def marker_dir() -> Path:
    return ticket_meta.db_path().parent / "plan-on"


def _marker_path(session_id: str) -> Path:
    return marker_dir() / (hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".on")


def _write_marker(session_id: str) -> None:
    """Create the marker (atomic: temp file, then rename). Raises OSError."""
    directory = marker_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(session_id)
        os.replace(tmp, _marker_path(session_id))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _remove_marker(session_id: str) -> None:
    try:
        os.unlink(_marker_path(session_id))
    except FileNotFoundError:
        pass


def marker_exists(session_id: Any) -> bool:
    """True when the id has a marker. An empty or non-string id has none. Raises OSError when the marker cannot be told (not 'absent')."""
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        os.stat(_marker_path(session_id))
    except FileNotFoundError:
        return False
    return True


# -- the flag ---------------------------------------------------------------------------------------------------------
def set_mode(session_id: Any, on: Any) -> Dict[str, Any]:
    """Switch plan mode on or off for one chat. Idempotent: a second ``on`` keeps the first ``since``; ``off`` removes the row of this id AND of
    every id in its compaction lineage (see ``copy_state``), whichever id the caller holds. Raises sqlite3.Error or OSError (marker)."""
    session_id = validate_session_id(session_id)
    if validate_on(on):
        _switch_on(session_id)
    else:
        turn_off(session_id)
    return get_mode(session_id)


def _switch_on(session_id: str) -> None:
    """The marker and the row in ONE write transaction: the marker first, then the row, then COMMIT. An ``off`` for this chat waits for the write lock,
    so it runs wholly before or wholly after this call. A failure of either rolls the transaction back and puts the marker back to how it was."""
    existed = False
    wrote = False
    try:
        with _connection() as conn:
            conn.execute("BEGIN IMMEDIATE")  # first statement: the write lock is held before anything is read or written
            existed = marker_exists(session_id)
            _write_marker(session_id)  # a failure raises here: nothing was written to the database, and the rollback is the transaction's
            wrote = True
            conn.execute(
                'INSERT INTO plan_mode (session_id, "on", since) VALUES (?, 1, ?) '
                'ON CONFLICT(session_id) DO UPDATE SET "on" = 1, '
                'since = CASE WHEN plan_mode."on" = 1 AND plan_mode.since IS NOT NULL THEN plan_mode.since ELSE excluded.since END',
                (session_id, time.time()),
            )
    except BaseException:
        if wrote and not existed:  # the database said no (or the commit failed): this chat is not on, so it keeps no marker of ours
            try:
                _remove_marker(session_id)
            except OSError:
                _log.error("plan mode: the marker of %r could not be removed after its row was refused", session_id, exc_info=True)
        raise


def turn_off(session_id: Any) -> bool:
    """Switch plan mode off for this id and its whole lineage. True when something was on (a row or a marker of any lineage id), False when
    there was nothing to clear: the caller holds an id that is in no plan-mode lineage (the route answers 404 ``not_in_plan_mode``).
    Raises sqlite3.Error or OSError. The rows and the markers go in ONE write transaction (the markers are removed before COMMIT, never after it, so an
    ``on`` that is waiting for the lock cannot have its new marker removed by this call). When a marker cannot be removed, or the commit fails, the
    transaction rolls back, the markers already removed are written again, the chat stays on and the route answers 503; the retry clears it."""
    session_id = validate_session_id(session_id)
    removed: list = []
    try:
        with _connection() as conn:
            # Off clears the whole lineage in ONE statement (atomic against a compaction writing a link at the same moment): the id given,
            # and every id connected to it through plan_mode_links in either direction, transitively (UNION, so a cycle ends).
            conn.execute("BEGIN IMMEDIATE")
            ids = [row[0] for row in conn.execute(_LINEAGE_CTE + "SELECT id FROM lineage", (session_id,))]
            had_row = conn.execute(_LINEAGE_CTE + "SELECT 1 FROM plan_mode WHERE session_id IN (SELECT id FROM lineage) LIMIT 1", (session_id,)).fetchone()
            conn.execute(_LINEAGE_CTE + "DELETE FROM plan_mode WHERE session_id IN (SELECT id FROM lineage)", (session_id,))
            found = had_row is not None
            for lineage_id in ids:
                if marker_exists(lineage_id):
                    found = True
                    _remove_marker(lineage_id)
                    removed.append(lineage_id)
    except BaseException:
        for lineage_id in removed:  # the rows are back (rollback), so the markers they need are written again; fail-closed if even that fails
            try:
                _write_marker(lineage_id)
            except OSError:
                _log.error("plan mode: the marker of %r could not be restored after a failed off: the row is on and has no marker", lineage_id, exc_info=True)
        raise
    return found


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
    the hook matches the session id OR the conversation id (the lineage root), so both ids can block. The new id's marker is written first (best effort: a
    failure is swallowed, the row is still copied and enforced while the database reads)."""
    if not isinstance(old, str) or not isinstance(new, str) or not old or not new or old == new:
        return False
    validate_session_id(new)
    with _connection() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the check and the writes are one step: an off that lands between them cannot be undone by this copy
        if conn.execute('SELECT 1 FROM plan_mode WHERE session_id = ? AND "on" = 1', (old,)).fetchone() is None:
            return False
        try:  # before the row, like ``on``. Best effort here: a row without a marker is still enforced while the database reads; losing the row would not be
            _write_marker(new)
        except OSError:
            pass
        conn.execute("INSERT OR IGNORE INTO plan_mode_links (old_id, new_id) VALUES (?, ?)", (old, new))
        cur = conn.execute(
            'INSERT OR IGNORE INTO plan_mode (session_id, "on", since) SELECT ?, "on", since FROM plan_mode WHERE session_id = ? AND "on" = 1',
            (new, old),
        )
        return cur.rowcount > 0


# -- the hooks' decisions (pure, so a test can drive them without Hermes) ----------------------------------------------
def may_be_on(*ids: Any) -> bool:
    """True when plan mode is on for any id, or may be: the database cannot be read and an id has a marker, or the marker cannot be read
    either. Never raises. A database that fails for a chat with no marker answers False (it was never put in plan mode)."""
    try:
        return is_on(*ids)
    except Exception:  # noqa: BLE001 - unknown: ask the marker
        pass
    try:
        return any(marker_exists(i) for i in ids)
    except Exception:  # noqa: BLE001 - both reads failed: unknown is unknown
        return True


BOUNDED_READ_SECONDS = 0.25  # the step cap's own wait for this read (``may_be_on_bounded``)
_BOUNDED_RETRY_SECONDS = 0.01


def may_be_on_bounded(*ids: Any) -> bool:
    """For the step cap: True when plan mode is on for any given id, or when that cannot be told within :data:`BOUNDED_READ_SECONDS` (0.25 s).
    Never raises. Unlike :func:`may_be_on` it opens its OWN read-only connection (``mode=ro``, ``PRAGMA query_only=1``: no schema script, no WAL
    switch, no marker fallback), because ``may_be_on`` goes through ``ticket_meta._open`` (busy_timeout 5 s and up to 20 WAL tries) and a ``data.db``
    another process holds exclusively kept a tool call waiting 40 s. The wait is this function's own loop against a 0.25 s deadline, with sqlite's
    ``timeout=0``: sqlite's busy handler overshoots its timeout (measured 0.65-0.75 s for ``timeout=0.25``), so it cannot be the bound. A locked
    store is retried every 10 ms until the deadline. Busy past the deadline, a missing table, a file that is not a database, any other error: unknown,
    so True (the cap treats unknown as off). No ids, or no ``data.db`` yet (no chat was ever put in plan mode): False. ``may_be_on`` and the
    plan-mode hooks are unchanged."""
    wanted = [i for i in ids if isinstance(i, str) and i]
    if not wanted:
        return False
    deadline = time.monotonic() + BOUNDED_READ_SECONDS
    try:
        path = ticket_meta.db_path()
        if not path.exists():
            return False
        marks = ",".join("?" for _ in wanted)
        while True:
            conn = None
            try:
                conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.0)
                conn.execute("PRAGMA query_only = 1")
                row = conn.execute(f'SELECT 1 FROM plan_mode WHERE "on" = 1 AND session_id IN ({marks}) LIMIT 1', wanted).fetchone()
                return row is not None
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                if time.monotonic() + _BOUNDED_RETRY_SECONDS >= deadline:
                    return True  # still held at the deadline: unknown
            finally:
                if conn is not None:
                    conn.close()
            time.sleep(_BOUNDED_RETRY_SECONDS)
    except Exception:  # noqa: BLE001 - unknown is True: plan mode's veto may apply, and the cap stays out of its way
        return True


def block_message(tool_name: Any, session_id: Any = "", conversation_id: Any = "") -> Optional[str]:
    """The message that blocks this tool call, or None to let it run. Fails closed for chats that may be in plan mode: a database error
    blocks only when the marker of the session or conversation id says so (or cannot be read); a chat without a marker runs."""
    if isinstance(tool_name, str) and tool_name in ALLOWED_TOOLS:
        return None  # read-only by D-C5: no lookup, so a broken database never stops reading
    shown = tool_name if isinstance(tool_name, str) and tool_name else "this tool"
    try:
        if not is_on(session_id, conversation_id):
            return None
    except Exception as exc:  # noqa: BLE001 - unknown is not off, but only a marked chat (or an unreadable marker) is blocked
        try:
            marked = any(marker_exists(i) for i in (session_id, conversation_id))
        except Exception:  # noqa: BLE001
            marked = True
        return UNKNOWN_MESSAGE.format(tool=shown, reason=type(exc).__name__) if marked else None
    return BLOCKED_MESSAGE.format(tool=shown)


def context_for(session_id: Any) -> Optional[str]:
    """The line pre_llm_call adds while plan mode is on for this session. Any database error adds nothing: the tool block still holds."""
    try:
        return PLAN_CONTEXT if is_on(session_id) else None
    except Exception:  # noqa: BLE001
        return None


# -- the Codex runtime ---------------------------------------------------------------------------------------------------
CODEX = "codex_app_server"
# The keys of a provider's own entry that name its wire mode. Stock reads ``api_mode`` then ``transport`` of a ``providers.<p>`` entry
# (hermes_cli/runtime_provider_custom.py:177, "v12 migration writes ``transport``; hand-edited configs may still use ``api_mode``"), only
# ``api_mode`` of a raw legacy ``custom_providers`` entry (:197) after the list view has folded ``transport`` and camelCase ``apiMode`` into it
# (hermes_cli/config_providers.py:102-109,243,340). A camelCase ``apiMode`` under ``providers.<p>`` is NOT honoured by stock (:177 reads the raw
# entry): this reads all three keys in both sections, so that case is stricter than stock, never looser.
_ENTRY_MODE_KEYS = ("api_mode", "transport", "apiMode")


def _says_codex(value: Any) -> bool:
    """Stock accepts only a string (``_parse_api_mode``, hermes_cli/runtime_provider.py:181-190: strip, lower-case, then ``codex_app_server`` is in
    ``_VALID_API_MODES`` at :147)."""
    return isinstance(value, str) and value.strip().lower() == CODEX


def _entry_says_codex(entry: Dict[str, Any]) -> bool:
    return any(_says_codex(entry.get(key)) for key in _ENTRY_MODE_KEYS)


def _section(cfg: Dict[str, Any], key: str, kinds: tuple, shape: str) -> Any:
    """``cfg[key]`` when it can be scanned (empty or one of ``kinds``), else raise: an unscannable section is unknown, and unknown vetoes."""
    value = cfg.get(key)
    if value and not isinstance(value, kinds):
        raise RuntimeError(f"{key} is a {type(value).__name__}, not {shape}")
    return value or ()


def _any_entry_says_codex(cfg: Dict[str, Any]) -> bool:
    """True when ANY provider entry or fallback entry anywhere in the config selects the Codex runtime (on purpose:
    plan mode no longer works out which provider a chat will use, it refuses when any selector could be it). Stock picks the provider per chat,
    not only from ``model.provider``: a launch flag (``HERMES_TUI_PROVIDER``, hermes_cli/main_tui_launch.py:611 -> tui_gateway/agent_factory.py:57-59,
    579,584), a composer pick on ``session.create`` (tui_gateway/methods_session_model_guard.py:39 -> agent_factory.py:556-558) and the fallback
    chain (agent_factory.py:523-537; route_binding.py:32,69 via ``_fallback_api_mode_hint``, agent/chat_completion_helpers.py:1811-1819; the turn
    stays on the fallback while the primary cools down, agent/agent_runtime_helpers.py:1423-1424). So every one of these counts, active or not:
    every ``providers.<p>`` entry, every legacy ``custom_providers[]`` entry (keys ``api_mode``, ``transport``, ``apiMode``: ``_ENTRY_MODE_KEYS``),
    and every ``fallback_providers[]`` entry and the legacy ``fallback_model`` (a mapping, or a list like stock's ``_iter_fallback_entries``,
    hermes_cli/fallback_config.py:100-118,128-141) by its own keys. The provider entry a fallback names needs no lookup: all entries already count.
    A built-in provider named by ``HERMES_TUI_PROVIDER`` / ``HERMES_INFERENCE_PROVIDER`` adds nothing: no built-in's DEFAULT runtime is
    ``codex_app_server`` (stock's table, hermes_cli/providers.py:31-36,61: ``openai-codex``/``openai-api``/``xai`` are ``codex_responses``, a different
    runtime that runs through ``pre_tool_call``), and ``model.openai_runtime`` is read above whichever provider is requested. Raises when a section
    has a shape that cannot be scanned. Stricter than stock on purpose: ``enabled: false``, a missing endpoint and a built-in's name do not hide
    an entry."""
    providers = _section(cfg, "providers", (dict,), "a mapping")
    for entry in (providers.values() if providers else ()):
        if isinstance(entry, dict) and _entry_says_codex(entry):
            return True
    for entry in _section(cfg, "custom_providers", (list,), "a list"):
        if isinstance(entry, dict) and _entry_says_codex(entry):
            return True
    for key in ("fallback_providers", "fallback_model"):
        entries = _section(cfg, key, (list, dict), "a list or a mapping")
        for entry in ([entries] if isinstance(entries, dict) else entries):
            if isinstance(entry, dict) and _entry_says_codex(entry):
                return True
    return False


def configured_runtime() -> str:
    """``codex_app_server`` when this process's Hermes config selects the Codex runtime ANYWHERE, else ``auto``: ``model.openai_runtime``
    (hermes_cli/codex_runtime_switch.py:55-63, applied at hermes_cli/runtime_provider.py:357-361), an explicit ``model.api_mode``
    (agent/agent_init.py:271-282 accepts ``codex_app_server`` there), and the ``api_mode`` / ``transport`` of any provider or fallback entry
    (``_any_entry_says_codex``: hermes_cli/runtime_provider_custom.py:177,197,642; agent/chat_completion_helpers.py:1811-1819; run at
    agent/agent_init.py:271-284 and agent/conversation_loop.py:1625). Raises when the config cannot be read (Hermes not importable, or stock served
    its fail-open fallback ``FailedConfigRead``) or has a shape that cannot be scanned: the caller treats that as unknown. It never calls stock's
    ``resolve_runtime_provider()``, which has side effects (hermes_cli/runtime_provider.py:1131 may install a plugin and it resolves credentials)."""
    import hermes_cli.config as config_module

    read = getattr(config_module, "load_config_readonly", None) or config_module.load_config
    cfg = read()
    error = getattr(cfg, "read_error", None)
    if error is not None:
        raise RuntimeError(f"config unreadable: {error}")
    if not isinstance(cfg, dict):
        raise RuntimeError(f"config is a {type(cfg).__name__}, not a mapping")
    model = cfg.get("model")
    if isinstance(model, dict):
        for key in ("openai_runtime", "api_mode"):
            if str(model.get(key) or "").strip().lower() == CODEX:
                return CODEX
    return CODEX if _any_entry_says_codex(cfg) else "auto"


def _stored_route(record: Any) -> Dict[str, Any]:
    """The runtime route of a session record, read through Hermes's public ``persistence_assembly.open_persistence_reader``
    and projected with ``persistence.gateway.routing.gateway_runtime`` (not documented as a public API: ``hermes plugins
    validate`` lists it as a private core import; same precedence as a resumed chat: nested ``gateway_runtime`` first, then
    top-level fields, billing provider filling a gap)."""
    from persistence.gateway.routing import gateway_runtime

    route = gateway_runtime(record.model_config,
                            billing_provider=str(record.billing_provider or ""),
                            billing_base_url=str(record.billing_base_url or ""))
    return {"provider": route.provider, "base_url": route.base_url, "api_mode": route.api_mode}


def session_records(*ids: Any, patience_s: Optional[float] = None) -> List[Any]:
    """The stored session record of each of these chats; an id that is no non-empty string, or has no record, gives none. The one place where the
    plugin reads session records through Hermes's public persistence API (``persistence_assembly.open_persistence_reader``: read-only, never
    creates, migrates or repairs, closed again; the same reader ``lineage_ids`` uses); ``usage.py`` reads the ``sessions`` table with its own SQL.
    *patience_s* is how long it waits for a store another process holds; None is stock's own wait. Raises when the store can't be read, also on a
    Hermes without that reader (0.23.2 and older): the caller decides what unknown means."""
    wanted = [i for i in ids if isinstance(i, str) and i]
    if not wanted:
        return []
    from persistence_assembly import open_persistence_reader, profile_scope

    with open_persistence_reader(profile_scope().profile_dir, patience_s=patience_s) as store:
        return [record for record in map(store.sessions.get, wanted) if record is not None]


def stored_runtime(*ids: Any) -> str:
    """``codex_app_server`` when the stored route of any given chat says so, else ``auto``. Raises when a route cannot be read.

    Stock keeps a chat's runtime on its session row, and a resumed chat applies the stored route over the live config: ``/codex-runtime`` only
    sets ``requires_new_session`` (hermes_cli/codex_runtime_switch.py:203), the TUI row stores ``api_mode`` (tui_gateway/agent_factory.py:212),
    resume reads it back (agent_factory.py:146,181) and applies it over the live resolution (agent_factory.py:603), and a gateway ``/model``
    override is written to the same row (gateway/slash_commands_model.py:229-233 ``update_session_model(..., api_mode=)``).
    The records come from ``session_records`` and the route is projected with ``gateway_runtime`` (``_stored_route``). Only non-empty string
    ids are read; a chat with no record has no stored route (``auto``)."""
    for record in session_records(*ids):
        if str(_stored_route(record).get("api_mode") or "").strip().lower() == "codex_app_server":
            return "codex_app_server"
    return "auto"


def codex_reason(*ids: Any) -> Optional[str]:
    """Why these chats run (or may run) on the Codex runtime, or None when neither the live config nor a stored route says so. Raises when the
    config or a stored route cannot be read: the caller decides what unknown means. The stored routes are read only for a chat the caller
    already knows may be in plan mode (or is about to put there)."""
    if configured_runtime() == "codex_app_server":
        return "a provider or fallback in the config selects codex_app_server"
    if stored_runtime(*ids) == "codex_app_server":
        return "the chat's stored route is codex_app_server"
    return None


def _some_chat_may_be_on() -> bool:
    """True when any chat is in plan mode, or may be: one ``on`` row; with the database unreadable, one marker file, or ANY error listing the marker
    directory (permission, I/O: unknown is on). A marker directory that does not exist has no marker. Cheap (one indexed SELECT), so a Hermes with no
    plan-mode chat reads no lineage and no config for any turn. ``os.scandir`` raises where ``Path.glob`` would swallow a ``PermissionError`` and list
    nothing. Never raises."""
    try:
        with _connection() as conn:
            return conn.execute('SELECT 1 FROM plan_mode WHERE "on" = 1 LIMIT 1').fetchone() is not None
    except Exception:  # noqa: BLE001 - unknown: ask the markers
        pass
    try:
        with os.scandir(marker_dir()) as entries:
            return any(entry.name.endswith(".on") for entry in entries)
    except FileNotFoundError:
        return False  # no directory, no marker
    except Exception:  # noqa: BLE001 - cannot list it: a chat may be on
        return True


def lineage_ids(session_id: Any) -> tuple:
    """Every id of the chat's compression lineage (root to tip) that stock's own walk finds for ``session_id``, plus the ``--source tool`` rotation root:
    the ids the tool hook gets for free, because stock sets its ``conversation_id`` to that walk's root (agent/prompt_cache_scope.py:43-75), while
    stock's ``pre_llm_call`` kwargs carry only the session id and its direct parent (agent/turn_context.py:919-931). Read with stock's reader
    (``persistence_assembly.open_persistence_reader``: read-only, never creates, migrates or repairs, closed again). ``()`` for an empty id or a
    session with no row. Raises when the store cannot be read (no Hermes, no state.db, a failed read): the caller decides what that means."""
    if not isinstance(session_id, str) or not session_id:
        return ()
    from persistence_assembly import open_persistence_reader, profile_scope

    with open_persistence_reader(profile_scope().profile_dir) as store:
        ids = [str(i) for i in store.lineage.lineage(session_id)]
        if ids and ids[0] == session_id:  # stock's second walk, taken only when the first found no parent (prompt_cache_scope.py:62-70)
            ids.append(str(store.lineage.tool_rotation_root(session_id)))
    return tuple(dict.fromkeys(i for i in ids if i))


def turn_block_message(session_id: Any, conversation_id: Any = "", parent_session_id: Any = "") -> Optional[str]:
    """A message that ends this turn before any model call (pre_llm_call's veto), or None. Plan mode cannot be enforced on the Codex runtime
    (Codex's own shell and apply_patch skip pre_tool_call: stock agent/transports/codex_app_server_session.py:724-770; its MCP-bridged
    Hermes tools arrive with no ids: hermes_tools_mcp_server.py:105), so a chat in plan mode on that runtime (the live config, or the route stored on
    the chat's row), or one whose runtime cannot be read, gets this message instead of a turn. Which chat is in plan mode is decided like in the tool
    hook: the session id, the conversation id, ``parent_session_id`` AND every id of the session's compression lineage (``lineage_ids``), because stock's
    pre_llm_call carries no conversation id, and a chat compacted two or more times has a lineage root that is neither its id nor its parent. When the
    lineage cannot be read, any chat is treated as possibly in plan mode (fail closed): it is vetoed when the runtime is Codex, and runs as before
    when it is not, except that an unreadable state.db also fails the stored-route read, which vetoes the turn even with no Codex selector in config. A chat that is not in plan mode, with a readable lineage, reads no config and no stored route. Never raises."""
    ids = (session_id, conversation_id, parent_session_id)
    try:
        if not _some_chat_may_be_on():
            return None  # nothing is in plan mode on this Hermes (or nothing can be told to be): no lineage read, no config read, for any chat
        try:
            ids += lineage_ids(session_id)
        except Exception as exc:  # noqa: BLE001 - no lineage: the chat's root is unknown, so it cannot be proven outside plan mode
            # Fail closed (M1): a chat on only through its lineage root (R -> S -> T, on via R) is not found by the given ids, and
            # judging by them let its turn run on Codex. Skip ``may_be_on`` and let ``codex_reason`` below decide: a Codex selector (config or a
            # stored route) vetoes the turn; without one it is None and the turn runs, as before (the tool hook covers every other runtime) -
            # unless the state.db that failed the lineage read also fails ``stored_runtime``, which raises and vetoes below even with no Codex selector.
            _log.debug("plan mode: the lineage of %r could not be read (%s: %s)", session_id, type(exc).__name__, exc)
        else:
            if not may_be_on(*ids):
                return None
    except Exception:  # noqa: BLE001
        return None
    try:
        reason = codex_reason(*ids)
    except Exception as exc:  # noqa: BLE001 - cannot tell the runtime: not provably enforced, so not run
        return CODEX_MESSAGE.format(reason=f"the runtime could not be read: {type(exc).__name__}")
    return CODEX_MESSAGE.format(reason=reason) if reason else None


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
