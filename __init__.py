"""Positronick Agent companion plugin (v0.12).

The agent half registers seven tools (``ticket_meta_get`` / ``ticket_meta_set`` / ``pins_list`` / ``propose_plan`` and the three of ``cards.py``,
toolset ``positronick``) plus one short system-prompt section. The values live in plugin-owned
sqlite storage (``ticket_meta.py`` and ``pins.py``, ``<root home>/plugin-data/positronick/data.db``),
so they survive Hermes updates and are visible to every profile with this plugin installed. The
dashboard half (``dashboard/plugin_api.py``) serves the same rows over REST.

v0.4 adds the proxy runtime (``proxy_runtime.py``): it lets a bot reach the Anthropic API through a
loopback proxy (``127.0.0.1``) by wrapping four small Hermes functions, probe-then-wrap and
fail-closed. ``register()`` applies it after the tools are registered, but only when a proxy setting is
stored; with no stored setting the four Hermes functions are left exactly as they are. When one is
stored later (the dashboard's PUT route, or the next ``pre_llm_call`` in any other process), the
wrappers are installed then. Their liveness is tied to the tool handle Hermes returns, so a
``plugins remove``/``disable`` makes the wrappers pass through.

v0.5 adds the memory review (``memory_review.py``, dashboard routes only): staged memory changes of a bot are applied or dropped by
rules and logged, with an undo, always through Hermes's own ``apply_memory_pending``. See the README.

v0.5 adds the delivery watcher (``delivery_watch.py``): a ``post_tool_call`` hook that follows a ``message_agent`` send and broadcasts
``plugin.positronick.bot_delivery`` when its status changes. Its one thread ends on unload, on a false liveness probe and when idle.

The render hint (``app_chats.py``, section ``positronick-render``) is text for chats the Positronick app marked over REST (or labelled
``client: positronick-app``) and nothing for any other chat; a ``post_compaction`` observer carries the mark to the compressed chat's new id.

Plan mode (``plan_mode.py``): the app switches it per chat over REST; ``pre_tool_call`` blocks every tool outside a read-only allowlist while it
is on (fail closed for chats that may be in plan mode: a database error blocks only a chat with a marker file), ``pre_llm_call`` says so (and vetoes the turn on the Codex runtime, where nothing
could block), ``propose_plan`` ends it.

Cards (``cards.py``, v0.12): ``positronick_card`` posts or changes a decision or a note in an app chat, ``positronick_card_close`` withdraws
one, ``positronick_cards`` reads the bot's own. The section ``positronick-cards`` explains them, only in chats where a card can be posted.
A ``pre_llm_call`` gives a bot the answers it missed, once, and the last noes on a first turn.

Account switch (``account_switch.py``): in a ticket's own process, three more hooks (``transform_api_error_classification``, ``api_request_error``,
``on_session_end``) tell Hermes that the run's account is used up, so the ticket's next run starts on the bot's next account.
``account_rules.py`` holds the person's switch for it.

Hooks everywhere else: ``post_tool_call``, ``post_compaction``, ``pre_llm_call``, ``pre_tool_call``. No core edits. The helper modules are loaded by file path
because Hermes loads a plugin's ``__init__.py`` outside a package; a hot update in a running gateway
leaves the previous version's copies in ``sys.modules``, so they are refreshed when their file
changed (see ``_refresh_helpers``).
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

TOOLSET = "positronick"
PLUGIN_DIR = Path(__file__).resolve().parent

# (sys.modules name, file name) in load order: each module reuses the ones before it.
HELPER_MODULES = (
    ("positronick_ticket_meta", "ticket_meta.py"),
    ("positronick_pins", "pins.py"),
    ("positronick_proxy_settings", "proxy_settings.py"),
    ("positronick_proxy_runtime", "proxy_runtime.py"),
    ("positronick_memory_review", "memory_review.py"),
    ("positronick_delivery_watch", "delivery_watch.py"),
    ("positronick_app_chats", "app_chats.py"),
    ("positronick_plan_mode", "plan_mode.py"),
    ("positronick_cards", "cards.py"),
    ("positronick_account_rules", "account_rules.py"),
    ("positronick_account_switch", "account_switch.py"),
)

SYSTEM_PROMPT_SECTION_ID = "positronick-ticket-meta"
SYSTEM_PROMPT_SECTION_MAX_CHARS = 1200
SYSTEM_PROMPT_CONTENT = (
    "Tickets carry plugin-owned size, due and milestone fields (not in the ticket body).\n"
    "S = under an hour, M = a few hours, L = about a day, XL = several days.\n"
    "Use ticket_meta_set to change them (size S/M/L/XL, due YYYY-MM-DD, milestone true/false) and "
    "ticket_meta_get to read them. Pass only the fields you are changing; clear one with \"\" (size, "
    "due) or false (milestone). Set a due date only when one is given. Use ticket_meta_set; do not "
    "write Size:/Due:/Milestone: lines into the ticket body."
)


def _fingerprint(path: Path):
    """(mtime_ns, size) of *path*, or None when it cannot be read."""
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def _is_current(module: Any, path: Path) -> bool:
    """A cached module is current only when it carries the fingerprint of the file on disk now (v0.3 modules carry none)."""
    return module is not None and getattr(module, "_positronick_fingerprint", None) == _fingerprint(path)


def _load_helper(name: str, filename: str):
    """Load one helper by path (same module name and path as dashboard/plugin_api.py), reusing a current sys.modules copy."""
    path = PLUGIN_DIR / filename
    module = sys.modules.get(name)
    if _is_current(module, path):
        return module
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # the module stamps its own _positronick_fingerprint at the end
    return module


def _refresh_helpers() -> None:
    """Replace helper modules left in sys.modules by an older version of this plugin (a hot update in a running gateway).

    The old runtime's wrappers are reverted first, then every helper is dropped and reloaded in dependency order. The shared names may hold
    the copy of another bot in this process (its own plugin folder), which goes on using its module objects.
    """
    # A helper that is not loaded at all (a plugin that never had it, e.g. v0.4 -> v0.5 adds delivery_watch) is not stale: the loaders
    # below load it, and the modules already in use stay as they are.
    stale = [name for name, filename in HELPER_MODULES
             if name in sys.modules and not _is_current(sys.modules[name], PLUGIN_DIR / filename)]
    if not stale:
        return
    # Any copy's wrappers: Hermes has these functions once, so ours replace them anyway. A copy from before 0.12.0 goes by what it did, not
    # by the functions, so only a revert tells it that it wraps nothing.
    revert = getattr(sys.modules.get("positronick_proxy_runtime"), "revert", None)
    if callable(revert):
        try:
            revert()
        except Exception:  # noqa: BLE001 - an old copy that cannot revert must not stop the new one
            pass
    # Only our own copy's thread, which must not outlive its module: another bot's copy is still waiting for that bot's deliveries.
    old_watch = sys.modules.get("positronick_delivery_watch")
    old_stop, old_file = getattr(old_watch, "stop", None), getattr(old_watch, "__file__", None)
    if callable(old_stop):
        try:
            if not old_file or Path(old_file).resolve().parent == PLUGIN_DIR:
                old_stop()
        except Exception:  # noqa: BLE001
            pass
    for name, _filename in HELPER_MODULES:
        sys.modules.pop(name, None)
    for name, filename in HELPER_MODULES:
        _load_helper(name, filename)


_refresh_helpers()


def _load_ticket_meta():
    """Load ticket_meta.py by path (same module name and path as dashboard/plugin_api.py)."""
    return _load_helper("positronick_ticket_meta", "ticket_meta.py")


ticket_meta = _load_ticket_meta()


def _load_pins():
    """Load pins.py by path (same module name and path as dashboard/plugin_api.py)."""
    return _load_helper("positronick_pins", "pins.py")


pins = _load_pins()


def _load_proxy_runtime():
    """Load proxy_runtime.py by path (same reason as the other modules)."""
    return _load_helper("positronick_proxy_runtime", "proxy_runtime.py")


proxy_runtime = _load_proxy_runtime()


def _load_delivery_watch():
    """Load delivery_watch.py by path (same reason as the other modules)."""
    return _load_helper("positronick_delivery_watch", "delivery_watch.py")


delivery_watch = _load_delivery_watch()


def _load_app_chats():
    """Load app_chats.py by path (same module name and path as dashboard/plugin_api.py)."""
    return _load_helper("positronick_app_chats", "app_chats.py")


app_chats = _load_app_chats()


def _load_plan_mode():
    """Load plan_mode.py by path (same module name and path as dashboard/plugin_api.py)."""
    return _load_helper("positronick_plan_mode", "plan_mode.py")


plan_mode = _load_plan_mode()


def _load_cards():
    """Load cards.py by path (after ticket_meta and plan_mode, which it reuses)."""
    return _load_helper("positronick_cards", "cards.py")


cards = _load_cards()


def _load_account_switch():
    """Load account_switch.py by path (after ticket_meta and account_rules, which it reuses)."""
    return _load_helper("positronick_account_switch", "account_switch.py")


try:
    account_switch = _load_account_switch()
except Exception:  # noqa: BLE001 - without it a ticket waits on its used-up account, as on stock; the rest of the plugin still loads
    account_switch = None

APP_CLIENT_NAME = "positronick-app"
RENDER_SECTION_ID = "positronick-render"
RENDER_SECTION_MAX_CHARS = 2000
RENDER_HINT = (
    "You are talking to a person in the Positronick app. It renders your replies, so this overrides any note above that "
    "Markdown does not render: use Markdown (headings, lists, tables, code fences) when it helps.\n"
    "- To give the person a file, put MEDIA:/absolute/path on its own line. The app shows it as a file card.\n"
    "- To show a self-contained HTML page inline (a chart, a form, a small tool), write it to a file and put "
    "::preview{file=\"path.html\"} alone on its own line, outside a code block. The page is shown in a sandbox up to 960 px "
    "wide with no network, so inline all CSS, JS and data.\n"
    "- A page shown that way can send a short message to you: window.hermes.send(text), or a data-hermes-send "
    "attribute on a button. It reaches you as a hidden turn: the person does not see it as a chat bubble. Use it only for "
    "small choices, never to ask for approval.\n"
    "- When plan mode is on you may only read; finish by calling the propose_plan tool and stop."
)


def render_hint(info: Any) -> str:
    """The prompt section for a chat made by the Positronick app, else "". Fails closed: any error means no hint.

    An app chat is one whose ``client`` label is ``positronick-app`` (the attached gateway passes it) or whose stored session id the
    app marked over REST (D-C8; the only signal the dashboard gateway gives us). Either is a label: it adds text, it grants nothing.
    """
    try:
        if info.get("client") == APP_CLIENT_NAME:
            return RENDER_HINT
        if app_chats.is_app_chat(info.get("conversation_id"), info.get("session_id")):
            return RENDER_HINT
    except Exception:  # noqa: BLE001 - a prompt section must never break a turn; unknown reads as "no hint"
        pass
    return ""


def on_post_compaction(session_id: Any = "", old_session_id: Any = "", **_kwargs: Any) -> None:
    """A compressed chat has a new session id: carry the app-chat mark to it. Never raises into compaction."""
    try:
        app_chats.copy_mark(old_session_id, session_id)
    except Exception:  # noqa: BLE001
        pass
    try:  # plan mode too: a compressed chat must not slip out of it. Its own try: one failure must not skip the other.
        plan_mode.copy_state(old_session_id, session_id)
    except Exception:  # noqa: BLE001
        pass


def on_pre_tool_call(tool_name: Any = "", session_id: Any = "", conversation_id: Any = "", **_kwargs: Any) -> Optional[Dict[str, str]]:
    """Plan mode (D-C5): block every tool that is not on the read-only allowlist while plan mode is on for this chat.

    Stock Hermes passes ``session_id`` and ``conversation_id`` (hermes_cli/plugins.py:1133-1136); a delegated child reports its parent's
    ``conversation_id``, so a subagent cannot step out of plan mode. A hook that raises is blocked by Hermes (fail closed,
    hermes_cli/plugins_dispatch.py:322-324); a database error is also a block, decided in ``plan_mode.block_message``
    and only for a chat that has a plan-mode marker (or when the marker cannot be read either).
    """
    message = plan_mode.block_message(tool_name, session_id, conversation_id)
    return {"action": "block", "message": message} if message else None


def on_pre_llm_call(session_id: Any = "", conversation_id: Any = "", parent_session_id: Any = "", **_kwargs: Any) -> Optional[Dict[str, str]]:
    """While plan mode is on for this session, tell the model it is planning. Adds nothing otherwise, and on any error.

    On the Codex runtime (any ``codex_app_server`` selector in the config: ``model.openai_runtime``, a provider or fallback entry; a stored route of ``codex_app_server`` on the chat's row, or a config or
    route that cannot be read) plan mode cannot be enforced, so the turn is vetoed with a message instead (stock: agent/turn_context.py:906-914 collects the veto, agent/conversation_loop.py:1621-1623 ends the turn).
    """
    # A setting saved after this process registered (a gateway, CLI or dashboard process that did not have one at start) is picked up
    # before the next model call. sync_with_store never raises and is a cheap read-only check when nothing is stored.
    try:
        proxy_runtime.sync_with_store()
    except Exception:  # noqa: BLE001
        pass
    # Stock's pre_llm_call kwargs carry no conversation_id (agent/turn_context.py:919-931) but do carry parent_session_id: the chat this one
    # was compacted from (or a delegating parent), so the lineage's marker and row are asked too. A conversation_id, if a Hermes sends one, counts.
    message = plan_mode.turn_block_message(session_id, conversation_id, parent_session_id)
    if message:
        return {"action": "block", "message": message}
    context = plan_mode.context_for(session_id)
    return {"context": context} if context else None


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message})


def _task_id(args: Dict[str, Any]) -> str:
    raw = args.get("task_id")
    task_id = raw.strip() if isinstance(raw, str) and raw.strip() else _env("HERMES_KANBAN_TASK")
    if not task_id:
        raise ValueError("No task_id was given and HERMES_KANBAN_TASK is not set, so there is no "
                         "ticket to act on.")
    return task_id


def _board(args: Dict[str, Any]) -> str:
    raw = args.get("board")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return _env("HERMES_KANBAN_BOARD") or "default"


def _updated_by() -> str:
    """The bot's profile name (``ticket_meta.profile_name``: the dispatcher's env, else the session's own home).

    An unreadable name is labelled ``"bot"`` here (a write's author label); ``ticket_meta.profile_name()`` itself answers ``""``.
    """
    return ticket_meta.profile_name() or "bot"


def _not_found_reason(task_id: str, raw: Any) -> Optional[str]:
    """A sentence when kanban_show's answer says the ticket is missing or the call failed."""
    try:
        answer = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return f"Could not verify ticket {task_id}: kanban_show answered something that is not JSON."
    if not isinstance(answer, dict):
        return f"Could not verify ticket {task_id}: kanban_show answered unexpectedly."
    if answer.get("error"):
        return f"Ticket {task_id} was not found: {answer['error']}"
    if not isinstance(answer.get("task"), dict):
        return f"Ticket {task_id} was not found on the board."
    return None


def make_handlers(ctx):
    """The two handlers, bound to the plugin context (used for the cross-ticket existence check)."""

    def handle_get(args: Dict[str, Any], **_kwargs: Any) -> str:
        try:
            task_id = _task_id(args)
            board = _board(args)
            items = ticket_meta.get_items(board, [task_id])
        except ValueError as exc:
            return _error(str(exc))
        item = items.get(task_id)
        return json.dumps({"ok": True, "board": board, "task_id": task_id, "item": item})

    def handle_set(args: Dict[str, Any], **_kwargs: Any) -> str:
        unknown = sorted(set(args) - {"task_id", "board", "size", "due", "milestone"})
        if unknown:
            return _error(f"Unknown parameter(s): {', '.join(unknown)}. "
                          "Allowed: task_id, board, size, due, milestone.")
        updates = {key: args[key] for key in ("size", "due", "milestone") if key in args}
        if not updates:
            return _error("Nothing to set: pass size, due and/or milestone.")
        try:
            task_id = _task_id(args)
            board = _board(args)
        except ValueError as exc:
            return _error(str(exc))

        # Setting a ticket other than the one this session was spawned for needs proof it exists.
        if task_id != _env("HERMES_KANBAN_TASK"):
            try:
                answer = ctx.dispatch_tool("kanban_show", {"task_id": task_id, "board": board})
            except Exception as exc:  # noqa: BLE001 - a failed check must refuse, never guess
                return _error(f"Could not verify ticket {task_id}: {exc}")
            reason = _not_found_reason(task_id, answer)
            if reason:
                return _error(reason)

        try:
            item = ticket_meta.put_item(board, task_id, updates, updated_by=_updated_by())
        except ValueError as exc:
            return _error(str(exc))
        return json.dumps({"ok": True, "board": board, "task_id": task_id, "item": item})

    def handle_pins_list(args: Dict[str, Any], **_kwargs: Any) -> str:
        unknown = sorted(set(args) - {"chat", "bot"})
        if unknown:
            return _error(f"Unknown parameter(s): {', '.join(unknown)}. Allowed: chat, bot.")
        try:
            result = pins.list_pins(chat=args.get("chat"), since=None, include_deleted=False)
        except ValueError as exc:
            return _error(str(exc))
        rows = result["pins"]
        if args.get("bot") is not None:
            rows = [row for row in rows if row["bot"] == args["bot"]]
        rows = sorted(rows, key=lambda row: row["seq"], reverse=True)[:50]
        return json.dumps({"ok": True, "pins": [
            {"id": row["id"], "scope": row["scope"], "bot": row["bot"], "chat": row["chat"],
             "role": row["role"], "snippet": row["snippet"], "note": row["note"], "msg_at": row["msg_at"]}
            for row in rows
        ]})

    return handle_get, handle_set, handle_pins_list


def _task_id_prop() -> Dict[str, Any]:
    return {
        "type": "string",
        "description": ("Ticket id. Defaults to HERMES_KANBAN_TASK from the environment (the task "
                        "the dispatcher spawned this session for)."),
    }


def _board_prop() -> Dict[str, Any]:
    return {
        "type": "string",
        "description": ("Kanban board slug. Defaults to HERMES_KANBAN_BOARD from the environment, "
                        "then 'default'."),
    }


TICKET_META_GET_SCHEMA = {
    "name": "ticket_meta_get",
    "description": ("Read the plugin-owned size (S/M/L/XL), due date (YYYY-MM-DD) and milestone flag "
                    "of one ticket. These fields are not in the ticket body. Returns item=null when "
                    "nothing has been set."),
    "parameters": {
        "type": "object",
        "properties": {"task_id": _task_id_prop(), "board": _board_prop()},
        "additionalProperties": False,
    },
}

TICKET_META_SET_SCHEMA = {
    "name": "ticket_meta_set",
    "description": ("Set the plugin-owned size (S/M/L/XL), due date (YYYY-MM-DD) and milestone flag of "
                    "one ticket. Only the fields you pass change; clear a field with \"\" (size, due) "
                    "or false (milestone). Do not write these values into the ticket body."),
    "parameters": {
        "type": "object",
        "properties": {
            "task_id": _task_id_prop(),
            "board": _board_prop(),
            "size": {"type": "string", "enum": ["S", "M", "L", "XL", ""],
                     "description": "S = under an hour, M = a few hours, L = about a day, XL = several days. \"\" clears."},
            "due": {"type": "string",
                    "description": "Date as YYYY-MM-DD, 2000..2100. \"\" clears."},
            "milestone": {"type": "boolean",
                          "description": "true marks this ticket as a milestone; false clears."},
        },
        "additionalProperties": False,
    },
}


PINS_LIST_SCHEMA = {
    "name": "pins_list",
    "description": ("List the live pinned chat messages, newest first (at most 50). Optionally filter "
                    "by chat session id and/or bot profile. Returns id, scope, bot, chat, role, "
                    "snippet, note and msg_at; the message body is not included."),
    "parameters": {
        "type": "object",
        "properties": {
            "chat": {"type": "string", "description": "Chat session id to filter by."},
            "bot": {"type": "string", "description": "Bot profile name to filter by."},
        },
        "additionalProperties": False,
    },
}


def make_propose_plan_handler():
    def handle_propose_plan(args: Dict[str, Any], **_kwargs: Any) -> str:
        """D-C3. The app draws the plan from this call's arguments (``tool.start.args``); the result only tells the model to stop."""
        try:
            plan_mode.validate_plan(args)
        except ValueError as exc:
            return _error(str(exc))
        return plan_mode.PROPOSE_PLAN_RESULT

    return handle_propose_plan


PROPOSE_PLAN_SCHEMA = {
    "name": "propose_plan",
    "description": ("End plan mode: show the person your plan as a card they can approve. Call it once, when you have read enough, then stop "
                    "and wait for their reply; do not start the work. It changes nothing."),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short title of the plan, at most 120 characters."},
            "summary": {"type": "string", "description": "One paragraph on what the plan does and why, at most 1,000 characters."},
            "steps": {
                "type": "array", "minItems": 1, "maxItems": 40,
                "description": "The steps in order, 1 to 40. A sub-step names its parent step's id in `parent`.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Short unique id of the step, e.g. \"1\" or \"1a\"."},
                        "content": {"type": "string", "description": "What the step does, at most 400 characters."},
                        "parent": {"type": "string", "description": "The id of the step this one belongs under (optional)."},
                    },
                    "required": ["id", "content"],
                    "additionalProperties": False,
                },
            },
            "plan_markdown": {"type": "string", "description": "The full plan in Markdown, at most 12,000 characters (optional)."},
            "questions": {"type": "array", "maxItems": 5, "items": {"type": "string"},
                          "description": "Open questions for the person, at most 5 (optional)."},
        },
        "required": ["title", "steps"],
        "additionalProperties": False,
    },
}


def register(ctx) -> None:
    handle_get, handle_set, handle_pins_list = make_handlers(ctx)
    handle = ctx.register_tool(name="ticket_meta_get", toolset=TOOLSET, schema=TICKET_META_GET_SCHEMA,
                               handler=handle_get, emoji="📐")
    ctx.register_tool(name="ticket_meta_set", toolset=TOOLSET, schema=TICKET_META_SET_SCHEMA,
                      handler=handle_set, emoji="📐")
    ctx.register_tool(name="pins_list", toolset=TOOLSET, schema=PINS_LIST_SCHEMA,
                      handler=handle_pins_list, emoji="📌")
    ctx.register_tool(name="propose_plan", toolset=TOOLSET, schema=PROPOSE_PLAN_SCHEMA,
                      handler=make_propose_plan_handler(), emoji="📋")
    for schema, handler in zip((cards.CARD_SCHEMA, cards.CLOSE_SCHEMA, cards.LIST_SCHEMA), cards.make_handlers(ctx)):
        ctx.register_tool(name=schema["name"], toolset=TOOLSET, schema=schema, handler=handler, emoji="🗳️")
    ctx.register_system_prompt_section(id=SYSTEM_PROMPT_SECTION_ID, content=SYSTEM_PROMPT_CONTENT,
                                       max_chars=SYSTEM_PROMPT_SECTION_MAX_CHARS)
    ctx.register_system_prompt_section(id=RENDER_SECTION_ID, content=render_hint, max_chars=RENDER_SECTION_MAX_CHARS)
    ctx.register_system_prompt_section(id=cards.PROMPT_SECTION_ID, content=cards.make_prompt_section(ctx),
                                       max_chars=cards.PROMPT_MAX_CHARS)

    # The proxy runtime (v0.4) wraps four small Hermes functions so a loopback Anthropic proxy is honoured, but only when a proxy
    # setting is stored: with none, the functions stay the stock originals. It probes each target first, declines and warns on any it
    # does not recognise, and never raises: a failure here must not stop the plugin's tools from loading.
    # Hermes sets the tool handle inactive when it disposes this plugin's registrations (`plugins remove`/`disable`); the wrappers then
    # pass through. An older Hermes returns no handle, which counts as alive.
    def probe() -> bool:
        if handle is None or not hasattr(handle, "active"):
            return True
        return bool(handle.active)

    try:
        proxy_runtime.apply_and_record(alive=probe)
    except Exception:  # noqa: BLE001
        pass
    on_unload = inspect.getattr_static(ctx, "on_unload", None)  # a real attribute: a catch-all __getattr__ must not count as a hook

    def unload() -> None:
        # One probe per registration: only the last registration to unload puts Hermes's functions back and stops the watcher.
        try:
            proxy_runtime.release(probe)
        finally:
            delivery_watch.release(probe)

    if callable(on_unload):
        try:
            ctx.on_unload(unload)
        except Exception:  # noqa: BLE001
            pass

    # The delivery watcher (v0.5): one observer hook. It follows `message_agent` queued acks and never raises into the tool call. Its
    # thread ends on unload (the last registration to unload, like the proxy), on a false probe and when idle.
    try:
        delivery_watch.set_sender(_updated_by)
        delivery_watch.set_alive(probe)
        ctx.register_hook("post_tool_call", delivery_watch.on_post_tool_call)
    except Exception:  # noqa: BLE001 - no hook on this Hermes: the tools still load, no receipts are sent
        pass

    # D-C8: a compressed chat gets a new session id; carry the app-chat mark over (an observer, never raises).
    try:
        ctx.register_hook("post_compaction", on_post_compaction)
    except Exception:  # noqa: BLE001 - no hook on this Hermes: a compressed chat just loses its hint
        pass

    # Plan mode (D-C2/D-C5). Each hook has its own try: a Hermes without one of them must not lose the other. A Hermes that
    # refuses pre_tool_call cannot enforce plan mode (requires_hermes >=0.23 has the hook).
    for hook_name, callback in (("pre_llm_call", on_pre_llm_call), ("pre_tool_call", on_pre_tool_call)):
        try:
            ctx.register_hook(hook_name, callback)
        except Exception:  # noqa: BLE001
            pass

    # Cards: missed answers and earlier noes, after plan mode's pre_llm_call (its veto and its context come first; stock joins the
    # contexts). Its own try: a Hermes without the hook must not cost the others. It never blocks.
    try:
        ctx.register_hook("pre_llm_call", cards.on_pre_llm_call)
    except Exception:  # noqa: BLE001
        pass

    # A ticket's used-up account: three hooks of its own, only in a ticket's own process (account_switch.register returns at once elsewhere).
    try:
        account_switch.register(ctx)
    except Exception:  # noqa: BLE001 - it must not cost the rest of the plugin
        pass
