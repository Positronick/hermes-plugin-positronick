"""Positronick Agent companion plugin (v0.5).

The agent half registers three tools (``ticket_meta_get`` / ``ticket_meta_set`` / ``pins_list``,
toolset ``positronick``) plus one short system-prompt section. The values live in plugin-owned
sqlite storage (``ticket_meta.py`` and ``pins.py``, ``<root home>/plugin-data/positronick/data.db``),
so they survive Hermes updates and are visible to every profile with this plugin installed. The
dashboard half (``dashboard/plugin_api.py``) serves the same rows over REST.

v0.4 adds the proxy runtime (``proxy_runtime.py``): it lets a bot reach the Anthropic API through a
loopback proxy (``127.0.0.1``) by wrapping four small Hermes functions, probe-then-wrap and
fail-closed. ``register()`` applies it after the tools are registered and ties its liveness to the
tool handle Hermes returns, so a ``plugins remove``/``disable`` makes the wrappers pass through.

v0.5 adds the memory review (``memory_review.py``, dashboard routes only): staged memory changes of a bot are applied or dropped by
rules and logged, with an undo, always through Hermes's own ``apply_memory_pending``. See the README.

v0.5 adds the delivery watcher (``delivery_watch.py``): a ``post_tool_call`` hook that follows a ``message_agent`` send and broadcasts
``plugin.positronick.bot_delivery`` when its status changes. Its one thread ends on unload, on a false liveness probe and when idle.

Documented surfaces only: one observer hook, no core edits. The helper modules are loaded by file path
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

    The old runtime's wrappers are reverted first, then every helper is dropped and reloaded in dependency order.
    """
    # A helper that is not loaded at all (a plugin that never had it, e.g. v0.4 -> v0.5 adds delivery_watch) is not stale: the loaders
    # below load it, and the modules already in use stay as they are.
    stale = [name for name, filename in HELPER_MODULES
             if name in sys.modules and not _is_current(sys.modules[name], PLUGIN_DIR / filename)]
    if not stale:
        return
    revert = getattr(sys.modules.get("positronick_proxy_runtime"), "revert", None)
    if callable(revert):
        try:
            revert()
        except Exception:  # noqa: BLE001 - an old copy that cannot revert must not stop the new one
            pass
    old_stop = getattr(sys.modules.get("positronick_delivery_watch"), "stop", None)  # its thread must not outlive its module
    if callable(old_stop):
        try:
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
    """The bot's profile: the dispatcher's env when it says, else the session's own home (<root>/profiles/<name>).

    A chat session on the attached gateway has no HERMES_PROFILE* env (found in the dev rehearsal), but its Hermes home is the
    profile's directory. The plain root home is the default profile.
    """
    named = _env("HERMES_PROFILE_NAME") or _env("HERMES_PROFILE")
    if named:
        return named
    try:
        from hermes_constants import get_hermes_home  # lazy: the one documented helper, no Hermes import at module load

        home = Path(get_hermes_home())
    except Exception:  # noqa: BLE001 - a name is nice to have, never a reason to refuse a write
        return "bot"
    return home.name if home.parent.name == "profiles" else "default"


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


def register(ctx) -> None:
    handle_get, handle_set, handle_pins_list = make_handlers(ctx)
    handle = ctx.register_tool(name="ticket_meta_get", toolset=TOOLSET, schema=TICKET_META_GET_SCHEMA,
                               handler=handle_get, emoji="📐")
    ctx.register_tool(name="ticket_meta_set", toolset=TOOLSET, schema=TICKET_META_SET_SCHEMA,
                      handler=handle_set, emoji="📐")
    ctx.register_tool(name="pins_list", toolset=TOOLSET, schema=PINS_LIST_SCHEMA,
                      handler=handle_pins_list, emoji="📌")
    ctx.register_system_prompt_section(id=SYSTEM_PROMPT_SECTION_ID, content=SYSTEM_PROMPT_CONTENT,
                                       max_chars=SYSTEM_PROMPT_SECTION_MAX_CHARS)

    # The proxy runtime (v0.4) wraps four small Hermes functions so a loopback Anthropic proxy is honoured. It probes each target first,
    # declines and warns on any it does not recognise, and never raises: a failure here must not stop the plugin's tools from loading.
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

