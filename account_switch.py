"""When a ticket run is refused because its account is used up, the ticket's next run starts on the bot's next account.

Stock Hermes gives a chat the bot's account list: a refusal marks the account and the chat goes on with the next one. A ticket run gets one key
and no list, so nothing is marked and the next run takes the same account again. This module fills that gap from inside the ticket's own
process, with three hooks: ``transform_api_error_classification`` looks at the error (and always returns None, so Hermes's verdict stands),
``api_request_error`` gives the verdict, and ``on_session_end`` waits for our own write. The mark is Hermes's own
(``CredentialPool.mark_exhausted_and_rotate``): it ends by itself when the account is back, and a chat writes the same one.

What it never does:
* act outside a ticket run (``HERMES_KANBAN_TASK``) or in a delegated child, which has the list already (``undo`` is the person's own request, from the app);
* mark anything when the person switched it off for tickets, or when that setting can't be read (``account_rules``);
* mark on a guess: only ``rate_limit`` or ``billing`` with a return time at least 5 minutes away, or a 402, and only the one account whose key
  the turn used;
* mark the bot's last ready account: with every account marked, stock starts the next run with a placeholder key and the ticket gets blocked.
  That account's return time goes into our own table ``quota_seen`` instead;
* mark a plain key taken over from the default bot: Hermes would copy that bot's keys into this one;
* open ``auth.json`` for writing, or renew a login (see ``_offline``);
* store or log a key, a token, an email or a path. Accounts are stored as hashes (``account_ref``).

Hermes internals are imported on use. When one is missing or has changed, the feature is off, ``status()`` says why, and the run goes on.
"""
from __future__ import annotations

import contextvars
import importlib
import importlib.util
import inspect
import json
import logging
import math
import os
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

logger = logging.getLogger("positronick.account_switch")

HOOKS = ("transform_api_error_classification", "api_request_error", "on_session_end")
VERDICTS = ("rate_limit", "billing")
MIN_AWAY_SECONDS = 300.0  # a return time nearer than this is a hiccup: the ticket's own pause covers it
SETTLE_SECONDS = 2.0  # time for Hermes to save its own mark first
END_WAIT_SECONDS = 20.0  # more than all the waits before a mark: no mark starts later than that
STORE_WAIT_SECONDS = 15.0  # for opening our database, all of Hermes's locks and loading the list together
CLAIM_WAIT_MS = 1_000  # short, because Hermes's locks are held meanwhile: a bot that needs a login waits for them
NO_TIME_SECONDS = 3600.0  # Hermes tries a 402 without a return time again after an hour
KEEP_MOVES = 200  # per bot
# Sign-ins that Hermes writes back to the default bot's own list. For any other key a named bot takes over, a write would copy it into this bot.
SHARED_SIGN_INS = frozenset({"anthropic", "openai-codex", "xai-oauth", "nous"})
_NOUS_WINDOW_CODE = "usage_window_and_credits_exhausted"

# (message, details) of the error this thread of work looked at last. A context variable, because a delegated child shares this process: Hermes
# runs the first hook in the turn's own context and hands the second one a copy of it.
_looked: contextvars.ContextVar = contextvars.ContextVar("positronick_account_switch_looked", default=None)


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
account_ref = ticket_meta.account_ref


# -- Hermes's internals -------------------------------------------------------------------------------------------------
class Unavailable(Exception):
    """This Hermes lacks something the feature needs. The text names it and nothing else."""


_NEEDED = (
    ("agent.agent_runtime_helpers", "extract_api_error_context"),
    ("agent.auxiliary_client", "_affordable_max_tokens_from_error"),
    ("agent.auxiliary_client", "_runtime_main_value"),
    ("agent.credential_pool", "CredentialPool"),
    ("agent.credential_pool", "load_pool"),
    ("agent.credential_pool", "_pool_owner_lock"),
    ("agent.credential_pool", "resolve_runtime_pool_key"),
    ("agent.credential_pool", "credential_pool_entry_serves_endpoint"),
    ("agent.credential_pool_model_cooldowns", "pool_failure_reason"),
    ("agent.credential_pool_selection", "eligible_pool_entries"),
    ("agent.credential_pool_timestamps", "_parse_absolute_timestamp"),
    ("agent.credential_sources", "claude_code_row_off"),
    ("agent.error_classifier", "FailoverReason"),
    ("hermes_cli.auth", "_auth_file_path"),
    ("hermes_cli.auth", "_auth_store_lock"),
    ("hermes_cli.auth", "_global_auth_file_path"),
    ("hermes_cli.auth", "uses_single_use_refresh_grants"),
)
# The steps of Hermes's rotation that can reach the network, and what each answers for our own pool object (see _offline).
_OFFLINE = {"_entry_needs_refresh": False, "_refresh_pending_entries": None, "_codex_quota_restored_upstream": False}
_POOL_METHODS = ("entries", "entry_id_for_api_key", "mark_exhausted_and_rotate", "_mark_failed_entry", "_sync_anthropic_entry_from_credentials_file",
                 *_OFFLINE)
_MARK_FIELDS = ("status_code", "error_context", "credential_id", "failure_reason", "model")


def _hermes() -> SimpleNamespace:
    """Everything we use of Hermes, or ``Unavailable``."""
    found = {}
    for module_name, name in _NEEDED:
        try:
            found[name] = getattr(importlib.import_module(module_name), name)
        except (ImportError, AttributeError):
            raise Unavailable(f"this Hermes has no {module_name}.{name}") from None
    pool = found["CredentialPool"]
    for name in _POOL_METHODS:
        if not callable(getattr(pool, name, None)):
            raise Unavailable(f"this Hermes has no CredentialPool.{name}")
    try:
        inspect.signature(pool._mark_failed_entry).bind(None, **dict.fromkeys(_MARK_FIELDS))
    except TypeError:
        raise Unavailable("CredentialPool.mark_exhausted_and_rotate takes other arguments in this Hermes") from None
    return SimpleNamespace(**found)


def _missing_hook() -> str:
    try:
        from hermes_cli.plugins import VALID_HOOKS
    except ImportError:
        return HOOKS[0]
    return next((name for name in HOOKS if name not in VALID_HOOKS), "")


def status() -> Dict[str, Any]:
    """``{"on": bool, "why": str}``: whether this Hermes has all the feature needs, and what is missing when it doesn't. Never raises."""
    try:
        missing = _missing_hook()
        if missing:
            return {"on": False, "why": f"this Hermes has no hook {missing}"}
        _hermes()
    except Unavailable as exc:
        return {"on": False, "why": str(exc)}
    except Exception as exc:  # noqa: BLE001 - an internal that breaks on import is a missing one
        return {"on": False, "why": f"a part of Hermes could not be loaded ({type(exc).__name__})"}
    return {"on": True, "why": ""}


# -- small decisions ----------------------------------------------------------------------------------------------------
def back_at(details: Dict[str, Any], status_code: Any, parse, now: float) -> Optional[float]:
    """When a used-up account is back (epoch seconds), or None when this refusal doesn't show that the account is used up."""
    reset = parse(details.get("reset_at"))
    if reset is not None and not math.isfinite(reset):
        reset = None
    if status_code == 402:
        return reset if reset is not None and reset > now else now + NO_TIME_SECONDS
    if details.get("account_window_open"):  # the provider says the plan still has room: a throttle, whatever time it named
        return None
    return reset if reset is not None and reset - now >= MIN_AWAY_SECONDS else None


def _may_mark(hermes: SimpleNamespace, provider: str) -> bool:
    """Whether a mark stays in the list it belongs to: this bot's own list, or a sign-in Hermes writes back to the default bot's."""
    return provider in SHARED_SIGN_INS or _own_list(hermes, provider)


def _own_list(hermes: SimpleNamespace, provider: str) -> bool:
    """Whether this bot has a list of its own for the provider. Reads its own file, never Hermes's fallback. A file that can't be read is no proof of one."""
    if hermes._global_auth_file_path() is None:
        return True  # the default bot itself
    try:
        with open(hermes._auth_file_path(), encoding="utf-8-sig") as handle:
            rows = json.load(handle)["credential_pool"][provider]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return isinstance(rows, list) and bool(rows)


def _ready_ids(hermes: SimpleNamespace, pool: Any, used: str, model: str, base_url: str) -> set:
    """Ids of the accounts a next run on this address could take now."""
    rows = [row for row in pool.entries() if not hermes.claude_code_row_off(pool.provider, row)]
    here = {row.id for row in rows if hermes.credential_pool_entry_serves_endpoint(row, base_url)}
    if used not in here:  # the bot's config names an address that no row records: Hermes then picks from all of them
        here = {row.id for row in rows}
    return {row.id for row in hermes.eligible_pool_entries(rows, model=model or None, ids=here)}


@contextmanager
def _store_locks(hermes: SimpleNamespace, provider: str, deadline: float):
    """Hold every account-file lock that loading and marking take, in Hermes's own order: this bot's file, then the default bot's.

    Raises ``TimeoutError`` when they aren't all free by *deadline* (``time.monotonic()``). The same thread can take them again inside.
    """
    def left() -> float:
        return max(0.0, deadline - time.monotonic())

    with hermes._auth_store_lock(left()), hermes._pool_owner_lock(provider, left()):
        root = hermes._global_auth_file_path()
        if root is None or not hermes.uses_single_use_refresh_grants(provider):
            yield
            return
        # _pool_owner_lock takes nothing for a bot with its own sign-ins, but load_pool may still compare them with the default bot's.
        with hermes._auth_store_lock(left(), target_path=root):
            yield


def _offline(pool: Any) -> Any:
    """Keep Hermes's rotation on OUR pool object off the network and away from the Mac's Keychain.

    After the mark Hermes picks the next account and may renew its login first. Such a renewal spends a token that works once, and a ticket's
    process can end before the new one is saved: that login would be lost. The next run renews it anyway, in the normal way, when it takes it.
    """
    for name, answer in _OFFLINE.items():
        setattr(pool, name, lambda *_args, _answer=answer, **_kwargs: _answer)
    # After a 402 on the Claude Code login the rotation reads that login again, which can take seconds; load_pool has just read it.
    pool._sync_anthropic_entry_from_credentials_file = lambda entry, *_args, **_kwargs: entry
    if hasattr(pool, "_hydrate_replacement_claude_code_row"):  # since 1.1.0: looks for a newer Claude Code login, in the Keychain too
        pool._hydrate_replacement_claude_code_row = lambda *_args, **_kwargs: None
    return pool


# -- the hooks ----------------------------------------------------------------------------------------------------------
class AccountSwitch:
    """The three hooks of one registration. ``in_child`` tells whether the calling code runs for a delegated child."""

    def __init__(self, in_child) -> None:
        self._in_child = in_child
        self._lock = threading.Lock()
        self._running: Dict[tuple, threading.Thread] = {}
        self._said_off = False

    def _active(self) -> bool:
        return bool(os.environ.get("HERMES_KANBAN_TASK", "").strip()) and not self._in_child()

    def _off(self, exc: BaseException) -> None:
        """Say once per run that nothing was done, and why. Only our own text or the error's type: an error's text can hold a key or a path."""
        if not self._said_off:
            self._said_off = True
            logger.warning("account switch: nothing was done: %s", exc if isinstance(exc, Unavailable) else type(exc).__name__)

    def on_classify(self, error: Any = None, error_code: Any = "", **_kwargs: Any) -> None:
        """Keep the error's details for ``on_refused``. Returns None on every path: Hermes's own verdict stands."""
        try:
            _looked.set(None)
            if not self._active() or error is None:
                return None
            hermes = _hermes()
            if hermes._affordable_max_tokens_from_error(error) is not None:
                return None  # a 402 that only asks for a shorter answer: the account has credit, and Hermes tries again with less
            details = dict(hermes.extract_api_error_context(error))
            if error_code == _NOUS_WINDOW_CODE:
                details.update(_nous_window(error))
            _looked.set((str(error), details))
        except Exception as exc:  # noqa: BLE001 - looking must never change what Hermes does
            self._off(exc)
        return None

    def on_refused(self, provider: Any = "", base_url: Any = "", model: Any = "", reason: Any = None, status_code: Any = None,
                   error: Any = None, **_kwargs: Any) -> None:
        """A model call failed. When it shows a used-up account, start our write in the background: the run itself is not held up."""
        try:
            if reason not in VERDICTS or not self._active():
                return
            message, details = _looked.get() or (None, None)
            if details is None or message != (error or {}).get("message"):
                return
            hermes = _hermes()
            until = back_at(details, status_code, hermes._parse_absolute_timestamp, time.time())
            if until is None:
                return
            # The turn's own route, as Hermes published it when the turn began. A fallback answers on another one, and its key isn't published.
            value = hermes._runtime_main_value
            route = (str(provider or "").strip().lower(), str(base_url or "").strip(), str(model or "").strip())
            key = value("api_key")
            if route != (value("provider"), value("base_url"), value("model")) or not isinstance(key, str) or not key:
                return
            refusal = SimpleNamespace(provider=route[0], base_url=route[1], model=route[2], key=key, details=details, reason=reason, until=until,
                                      status=status_code if status_code is not None else 402 if reason == "billing" else 429)
            with self._lock:
                running = self._running.get((*route, key))
                if running is not None and running.is_alive():
                    return
                # A daemon: the end of the process never waits for it. The copied context keeps the bot's own home.
                thread = threading.Thread(target=contextvars.copy_context().run, args=(self._settle, refusal),
                                          name="positronick-account-switch", daemon=True)
                thread.start()
                self._running[(*route, key)] = thread
        except Exception as exc:  # noqa: BLE001 - the run goes on as without the plugin
            self._off(exc)

    def on_run_end(self, **_kwargs: Any) -> None:
        """Let a write that has started finish, at most ``END_WAIT_SECONDS`` in all."""
        try:
            if not self._active():
                return
            deadline = time.monotonic() + END_WAIT_SECONDS
            with self._lock:
                threads = list(self._running.values())
            for thread in threads:
                thread.join(max(0.0, deadline - time.monotonic()))
        except Exception as exc:  # noqa: BLE001
            self._off(exc)

    def _settle(self, refusal: SimpleNamespace) -> None:
        try:
            time.sleep(SETTLE_SECONDS)
            settle(refusal)
        except Exception as exc:  # noqa: BLE001 - a locked database, a busy account file: the next refusal tries again
            logger.warning("account switch: the used-up account was not set aside (%s)", type(exc).__name__)


def _nous_window(error: Any) -> Dict[str, Any]:
    """What Hermes adds for Nous's plan limit: it refuses one model, until the time in the answer's headers."""
    found: Dict[str, Any] = {"usage_window": True}
    try:
        from agent.credits_tracker import parse_credits_headers, window_stop_resets_at_ms

        state = parse_credits_headers(getattr(getattr(error, "response", None), "headers", None) or {})
        reset_ms = window_stop_resets_at_ms(state) if state is not None else None
        if reset_ms:
            found["reset_at"] = reset_ms / 1000
    except Exception:  # noqa: BLE001 - no time then: Hermes uses its own hour
        pass
    return found


def settle(refusal: SimpleNamespace) -> str:
    """Mark the account the refused call used, or note it when it is the last ready one. Returns what was done, for the tests."""
    profile = ticket_meta.profile_name()
    rules = account_rules.effective(profile)
    if "error" in rules:
        logger.warning("account switch: nothing was done: the rules could not be read (%s)", rules["error"])
    if rules["tickets"] is not True:
        return "switched off"
    hermes = _hermes()
    provider = hermes.resolve_runtime_pool_key(refusal.provider, refusal.base_url)
    if not provider or not _may_mark(hermes, provider):  # before load_pool, which can write what it loads
        return "not ours"
    deadline = time.monotonic() + STORE_WAIT_SECONDS
    # Hermes's locks before our write lock: another process can hold them for seconds while it renews a login, and every bot writes to our database.
    # Opening it comes first of all: that can wait too, and nobody should wait for Hermes's locks because of it.
    with closing(ticket_meta.connect()) as conn, _store_locks(hermes, provider, deadline), conn:
        # A fresh list: with no account selected, two rows with this key give no id. For ``anthropic`` on a Mac this can wait for the Keychain.
        pool = hermes.load_pool(provider)
        if time.monotonic() > deadline:  # too late to finish within END_WAIT_SECONDS: the process could end in the middle of the mark
            raise TimeoutError
        conn.execute(f"PRAGMA busy_timeout = {int(CLAIM_WAIT_MS)}")
        # From here to the commit nothing may wait: no process, no connection, no sleep, no lock. Every bot writes to this database.
        # Hermes's locks already keep two runs refused on A and on B apart: the second one's list has the first one's mark.
        conn.execute("BEGIN IMMEDIATE")
        used = pool.entry_id_for_api_key(refusal.key)
        if not used:
            return "unknown account"
        ready = _ready_ids(hermes, pool, used, refusal.model, refusal.base_url)
        if used not in ready:
            return "already marked"
        if ready == {used}:
            conn.execute(
                "INSERT INTO quota_seen (profile, provider, account, blocked_until) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(profile, provider, account) DO UPDATE SET blocked_until = excluded.blocked_until",
                (profile if _own_list(hermes, provider) else "default", provider, account_ref(used), int(refusal.until * 1000)))  # filed under the bot whose list it is in
            logger.info("account switch: the bot's last ready account is used up; it stays in use and the ticket waits")
            return "last one"
        if not _may_mark(hermes, provider):  # the bot's own list can have gone since the first look
            return "not ours"
        following = _offline(pool).mark_exhausted_and_rotate(
            status_code=refusal.status, credential_id=used, error_context=refusal.details, model=refusal.model or None,
            failure_reason=hermes.pool_failure_reason(hermes.FailoverReason(refusal.reason), refusal.details, False))
        _add_move(conn, profile, provider, account_ref(used), account_ref(following.id) if following is not None else None, "used_up", int(refusal.until * 1000))
        logger.info("account switch: a used-up account was set aside; the ticket's next run takes the bot's next account")
        return "marked"


def _add_move(conn: Any, profile: str, provider: str, from_id: str, to_id: Optional[str], why: str, back: Optional[int]) -> None:
    conn.execute("INSERT INTO account_moves (profile, provider, from_id, to_id, why, back_at, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (profile, provider, from_id, to_id, why, back, int(time.time() * 1000)))
    conn.execute("DELETE FROM account_moves WHERE profile = ? AND id NOT IN "
                 "(SELECT id FROM account_moves WHERE profile = ? ORDER BY id DESC LIMIT ?)", (profile, profile, KEEP_MOVES))


# -- undo ---------------------------------------------------------------------------------------------------------------
class UnknownAccount(Exception):
    """The bot's list for this provider has no such account."""


class Inherited(Exception):
    """The account is in the default bot's list: only that bot can clear its mark."""


class RulesUnreadable(Exception):
    """Our database can't be read. Then nothing is written to any account, on a person's request either."""


def undo(provider: str, account: str, account_state: Any = None) -> bool:
    """"Try this account now": clear Hermes's mark on one of this bot's own accounts, and our own note and reading of it. False when nothing held it back,
    or when the account is signed out.

    *account* is an id that ``account_state.states`` gave; *account_state* is the caller's own copy of that module. A signed-out account stays signed
    out: clearing that would only hide it.
    Raises ``Unavailable``, ``UnknownAccount``, ``Inherited``, ``RulesUnreadable``, ``account_state.Unreadable``, or ``TimeoutError`` when Hermes's locks stay busy.
    """
    account_state = account_state or _helper("account_state.py")  # here: a ticket's own process never needs it
    hermes = _hermes()
    if not callable(getattr(hermes.CredentialPool, "reset_status", None)):
        raise Unavailable("this Hermes has no CredentialPool.reset_status")
    profile = ticket_meta.profile_name() or "default"
    if "error" in account_rules.effective(profile):
        raise RulesUnreadable

    def look() -> Dict[str, Any]:
        found = next((item for item in account_state.accounts(profile, provider) if item["account"] == account), None)
        if found is None:
            raise UnknownAccount
        if found["inherited"]:
            raise Inherited
        return found

    look()  # a refusal needs no lock
    deadline = time.monotonic() + STORE_WAIT_SECONDS
    with closing(ticket_meta.connect()) as conn, _store_locks(hermes, provider, deadline):  # the order of ``settle``
        found = look()  # the bot's own list can have gone meanwhile
        state = next(item for item in account_state.states(profile, provider) if item["account"] == account)
        if state["state"] == "signed_out" or (state["state"] != "out" and not state["models_out"]):
            return False  # signed out, another undo came first, or it was never held back
        if found["marked"]:
            pool = hermes.load_pool(provider)
            if time.monotonic() > deadline:
                raise TimeoutError
            if None in [pool.reset_status(rid) for rid in found["marked"]]:  # every row of the login; None: Hermes dropped the row when it loaded the list
                raise UnknownAccount
        refs = sorted(found["refs"])
        here = f"profile = ? AND provider = ? AND %s IN ({', '.join('?' * len(refs))})"
        conn.execute(f"PRAGMA busy_timeout = {int(CLAIM_WAIT_MS)}")
        with conn:  # as in ``settle``: from here to the commit nothing may wait
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time() * 1000)
            # The reading goes too: one that says 100 % would keep the account out. as_of stays, so that only a newer reading is saved after this.
            conn.execute(f"UPDATE quota_seen SET blocked_until = NULL, windows = NULL, as_of = ? WHERE {here % 'account'}", (now, profile, provider, *refs))
            conn.execute(f"UPDATE account_moves SET undone_at = ? WHERE id = (SELECT MAX(id) FROM account_moves WHERE {here % 'from_id'} AND why = 'used_up') "
                         "AND undone_at IS NULL", (now, profile, provider, *refs))
            _add_move(conn, profile, provider, found["ref"], found["ref"], "undo", None)
    logger.info("account switch: a person put a set-aside account back in use")
    return True


def register(ctx: Any) -> Optional[AccountSwitch]:
    """Register the hooks in a ticket's own process. Anywhere else, or on a Hermes without one of them, nothing is registered."""
    if not os.environ.get("HERMES_KANBAN_TASK", "").strip():
        return None
    missing = _missing_hook()
    in_child = getattr(ctx, "in_delegated_child", None)
    if missing or not callable(in_child):
        logger.warning("account switch: off for this run: this Hermes has no %s", f"hook {missing}" if missing else "in_delegated_child")
        return None
    switch = AccountSwitch(in_child)
    for name, callback in zip(HOOKS, (switch.on_classify, switch.on_refused, switch.on_run_end)):
        ctx.register_hook(name, callback)
    return switch


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
