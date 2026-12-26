"""What each of a bot's accounts can do now. This is the ONE meaning of "used up" for every feature of the plugin and for the app.

``states(bot, provider, model)`` lists the bot's accounts in Hermes's order, each as

* ``out``: used up until ``back_at``. Hermes set the account aside (or this model on it), or our own note of a refused last account says so until its return
  time, or a saved reading of at most 6 hours says 100 % in a window that has not reset. The person's ``early_percent`` takes the place of 100.
* ``signed_out``: it needs a new sign-in.
* ``ready``: a saved reading of at most 6 hours says there is room.
* ``unknown``: nothing holds it back and there is no recent reading. Hermes would use it.

It only reads the bot's ``auth.json`` (and the default bot's when the bot has no list of its own) and our own database: no network, no lock, no ``load_pool``, no
write. An account file that cannot be read raises ``Unreadable``: an empty list would look like "no account left". When our database cannot be read, only
Hermes's marks count.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("positronick.account_state")

READING_SECONDS = 6 * 3600.0
_BOT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Windows that hold for one family of models only, whatever scope the source gave them.
_FAMILIES = {"opus_week": "opus", "sonnet_week": "sonnet", "fable_week": "fable"}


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
account_rules = _helper("account_rules.py")
quota = _helper("quota.py")


class Unreadable(Exception):
    """An account file is there and cannot be read."""


# -- the account lists --------------------------------------------------------------------------------------------------
def _homes(bot: str) -> Tuple[str, str]:
    """The bot's home and the default bot's."""
    from hermes_constants import get_default_hermes_root, get_hermes_home

    root = os.path.realpath(get_default_hermes_root())
    if bot == (ticket_meta.profile_name() or "default"):
        return os.path.realpath(get_hermes_home()), root
    if bot == "default":
        return root, root
    if not isinstance(bot, str) or not _BOT_RE.fullmatch(bot):
        raise ValueError("not a bot's name.")
    return os.path.join(root, "profiles", bot), root


def _lists(home: str) -> Dict[str, List[Dict[str, Any]]]:
    """Hermes's account rows per provider in *home*'s own file; ``{}`` when there is no file. Not Hermes's reader: that one copies a broken file aside and goes on with an empty list."""
    try:
        with open(os.path.join(home, "auth.json"), encoding="utf-8-sig") as handle:
            store = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Unreadable from None
    if not isinstance(store, dict):
        raise Unreadable
    pool = store.get("credential_pool")
    found = {name: [row for row in rows if isinstance(row, dict)] for name, rows in pool.items() if isinstance(rows, list)} if isinstance(pool, dict) else {}
    return {name: rows for name, rows in found.items() if rows}


def _per_bot(provider: str) -> bool:
    """Whether Hermes never lends the default bot's logins of this provider: the logins of a command-line agent such as Claude Code."""
    try:
        from hermes_cli.auth_plugin_providers import pool_is_per_profile

        return bool(pool_is_per_profile(provider))
    except Exception:  # noqa: BLE001 - a Hermes without that rule has no such logins
        return False


def _not_borrowed(row: Dict[str, Any]) -> bool:
    """A Claude Code login that this bot no longer borrows: the row stays in the list, and Hermes never takes it."""
    if row.get("source") != "claude_code":
        return False
    try:
        from agent.credential_sources import claude_code_row_off

        return bool(claude_code_row_off("anthropic", SimpleNamespace(source="claude_code")))
    except Exception:  # noqa: BLE001
        return False


def _signed_out(row: Dict[str, Any]) -> bool:
    if str(row.get("last_status") or "").strip().lower() == "dead":
        return True
    # A row that Hermes owns and that holds no token. A borrowed key (from the environment, say) is never stored, so its row says nothing.
    owned = str(row.get("source") or "").strip().lower().startswith(("manual", "device_code"))
    return owned and not any(str(row.get(name) or "").strip() for name in ("access_token", "agent_key", "refresh_token"))


def accounts(bot: str, provider: str, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """The bot's accounts with a provider, in Hermes's order. For our own modules: ``marked`` holds ids of Hermes's list.

    ``account`` is the id every feature uses: ``ticket_meta.account_ref`` of the row's id, or for a login of a command-line agent the ``proc:`` id that ``/quota``
    shows, which is the same in every bot. ``account_switch`` files its notes under the hash of the row's id in both cases, so ``refs`` names an account by both.
    """
    now = time.time() if now is None else now
    home, root = _homes(bot)
    rows, per_bot = _lists(home).get(provider, []), _per_bot(provider)
    inherited = False
    if not rows and not per_bot and home != root:
        rows = _lists(root).get(provider, [])
        inherited = bool(rows)
    if per_bot:
        items = quota._process_items(bot, provider, now, rows)
        if not items:  # the one login the agent itself is signed in with, which Hermes does not list
            items = [{"key": quota._hash_id("proc", provider), "row_ids": [], "dead": False}]
        found = [(item["key"], item["row_ids"], item, item["dead"]) for item in items]
    else:
        own = bot == (ticket_meta.profile_name() or "default")  # another bot's setting is not known here
        order = sorted(enumerate(rows), key=lambda pair: (n if (n := quota._number(pair[1].get("priority"))) is not None else float(pair[0]), pair[0]))
        found = [(ticket_meta.account_ref(row.get("id")), [row.get("id")],
                  {"status": str(row.get("last_status") or "").strip().lower(), "status_at": row.get("last_status_at"), "reset_at": row.get("last_error_reset_at"),
                   **quota._mark_fields(row, rows)}, _signed_out(row))
                 for _index, row in order if not (own and provider == "anthropic" and _not_borrowed(row))]
    by_id = {row.get("id"): row for row in rows}
    return [{"account": key, "ref": ticket_meta.account_ref(ids[0]) if ids else key, "refs": {key, *map(ticket_meta.account_ref, ids)}, "inherited": inherited,
             "signed_out": signed_out, "item": item,
             "marked": [rid for rid in ids if rid and not signed_out and (by_id[rid].get("last_status") == "exhausted" or by_id[rid].get("model_cooldowns"))]}
            for key, ids, item, signed_out in found]


# -- the state ----------------------------------------------------------------------------------------------------------
def _full_windows(seen: List[Dict[str, Any]], limit: float, model: str, now: float) -> Tuple[bool, List[Optional[float]]]:
    """``(is there a recent reading, the resets of its windows that are at the limit and have not reset)`` of the newest reading."""
    newest = max((row for row in seen if row["windows"] and row["as_of"] and row["as_of"] / 1000 <= now), key=lambda row: row["as_of"], default=None)
    if newest is None or now - newest["as_of"] / 1000 > READING_SECONDS:
        return False, []
    try:
        windows = [w for w in json.loads(newest["windows"]) if isinstance(w, dict)]
    except (ValueError, TypeError):
        return False, []
    full: List[Optional[float]] = []
    for window in windows:
        family = _FAMILIES.get(window.get("id"), "" if window.get("scope") != "model" else None)
        used, reset = quota._number(window.get("used_percent")), quota._epoch(window.get("resets_at"))
        if family is None or (family and family not in model) or used is None or used < limit or (reset is not None and reset <= now):
            continue
        full.append(reset)
    return bool(windows), full


def _state(found: Dict[str, Any], seen: List[Dict[str, Any]], limit: float, model: str, now: float) -> Dict[str, Any]:
    item = found["item"]
    cooled = item.get("model_cooldowns")
    cooled = {name: until for name, value in cooled.items() if (until := quota._number(value)) is not None and until > now} if isinstance(cooled, dict) else {}
    has_reading, back = _full_windows(seen, limit, model.lower(), now)
    back += [until for until in (quota._out_until(item), cooled.get(model), *(row["blocked_until"] / 1000 for row in seen if row["blocked_until"]))
             if until is not None and until > now]
    state = "signed_out" if found["signed_out"] else "out" if back else "ready" if has_reading else "unknown"
    known = [until for until in back if until is not None]
    return {"account": found["account"], "state": state, "back_at": int(max(known) * 1000) if state == "out" and known else None, "inherited": found["inherited"],
            "models_out": {name: int(until * 1000) for name, until in sorted(cooled.items())}}


def _seen(where: str, values: Tuple[Any, ...]) -> List[Dict[str, Any]]:
    try:
        return ticket_meta.read_rows("quota_seen", where, values)
    except Exception as exc:  # noqa: BLE001 - only the kind of error: its text can hold a path
        logger.warning("account state: our own notes could not be read (%s)", type(exc).__name__)
        return []


def states(bot: str, provider: str, model: Optional[str] = None, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """``[{"account", "state", "back_at" (epoch ms or None), "inherited", "models_out" {model: epoch ms}}]`` in Hermes's order; ``[]``: the bot has no account there.

    Without a *model*, a limit on single models does not make the account ``out``; ``models_out`` names the ones Hermes set aside. ``back_at`` is None when nobody named a time.
    Raises ``Unreadable``, and ``ValueError`` for something that is no bot's name.
    """
    now = time.time() if now is None else now
    found = accounts(bot, provider, now)
    limit = float(account_rules.effective(bot)["early_percent"] or 100)
    # Notes and readings are filed under the bot whose list the account is in.
    seen = _seen("provider = ? AND profile = ?", (provider, "default" if any(a["inherited"] for a in found) else bot))
    return [_state(account, [row for row in seen if row["account"] in account["refs"]], limit, model or "", now) for account in found]


def providers(bot: str) -> List[str]:
    """Every provider the bot has an account with, the ones it takes over from the default bot included."""
    home, root = _homes(bot)
    names = set(_lists(home))
    if home != root:
        names |= {name for name in _lists(root) if not _per_bot(name)}
    return sorted(names | {row["provider"] for row in _seen("profile = ?", (bot,)) if _per_bot(row["provider"])})


# Lets dashboard/plugin_api.py tell this copy from a stale one held by a process that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
