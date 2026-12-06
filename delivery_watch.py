"""v0.5 bot delivery watcher: tells the app how a ``message_agent`` send is getting on.

A ``post_tool_call`` hook sees every tool result in the sending bot's process. For a ``message_agent`` call whose result is a
``queued`` ack with a ``delivery_id`` it starts a *watch*. One daemon thread polls the delivery's receipt file (Hermes's own
``tools.bot_live_delivery.read_delivery_result``, imported lazily) with a backoff, and every status change goes out as
``plugin.positronick.bot_delivery`` through ``hermes_cli.plugin_events.broadcast_plugin_event`` (also imported lazily).

``locate``, ``public``, ``record_mtime`` and ``owned_receipt`` also serve the read endpoint (``dashboard/plugin_api.py``).

The payload holds ``delivery_id, status, from, to, updated_at, session_id, tool_call_id`` and nothing else: never the message, the
reply, the target's session id, a principal or a profile home. The hook is O(1), reads no file and never raises. Fan-out acks
(``fan_out: [...]``) carry no top-level ``delivery_id`` and are ignored.

Shutdown: ``stop()`` (called on unload and before a hot refresh drops this copy), the liveness probes of ``register()`` (the same
tool-handle probe as the proxy runtime: Hermes keeps a removed plugin's hook until the process restarts) and a 60 s idle exit.

stdlib only; Hermes is reached only through the two lazy imports above and ``hermes_constants``.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("positronick.delivery_watch")

PLUGIN_ID = "positronick"
EVENT = "bot_delivery"
MAX_WATCHES = 32
IDLE_EXIT_SECONDS = 60.0
NO_RECORD_SECONDS = 30.0   # a delivery whose receipt never appears is dropped after this
GIVE_UP_SECONDS = 1800.0   # a delivery still not final after this is dropped
MAX_WAIT_SECONDS = 0.5     # longest sleep: bounds how late the thread notices stop() or a dead probe
JOIN_SECONDS = 2.0

STATUSES = frozenset({"queued", "claimed", "settled", "failed", "cancelled", "ambiguous"})
_TERMINAL = frozenset({"settled", "failed", "cancelled", "ambiguous"})  # tools/bot_live_delivery.py:_TERMINAL
_ID_RE = re.compile(r"[0-9a-f]{32,64}")  # tools/bot_live_delivery.py:_delivery_id
_PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_BOT_RE = re.compile(r"[a-z0-9_-]{1,64}")  # the endpoint's ``bot`` query
THREAD_NAME = "positronick-delivery-watch"

# Seams for the tests (and nothing else): the receipt reader, the broadcast, the clocks and the profile of the sender.
_clock: Callable[[], float] = time.monotonic
_wall: Callable[[], float] = time.time


def _interval(age: float) -> float:
    """Seconds between two reads of a delivery that is ``age`` seconds old: 0.5 s for 10 s, 2 s to 2 min, then 10 s."""
    if age < 10:
        return 0.5
    if age < 120:
        return 2.0
    return 10.0


class _Watch:
    __slots__ = ("delivery_id", "sender", "session_id", "tool_call_id", "started", "next_due", "home", "last")

    def __init__(self, delivery_id: str, sender: str, session_id: str, tool_call_id: str, now: float):
        self.delivery_id = delivery_id
        self.sender = sender
        self.session_id = session_id
        self.tool_call_id = tool_call_id
        self.started = now
        self.next_due = now
        self.home: Optional[Path] = None  # where the receipt was found (the target's home)
        self.last: Optional[str] = None   # the last status that was sent


_lock = threading.RLock()
_watches: "collections.OrderedDict[str, _Watch]" = collections.OrderedDict()
_state: Dict[str, Any] = {"thread": None, "stop": None, "probes": [], "released": False, "sender": None}


# ---- seams that reach Hermes (lazy, never at import) ------------------------------------------------------------------------

def _read_delivery(home: Path, delivery_id: str) -> Optional[Dict[str, Any]]:
    from tools.bot_live_delivery import read_delivery_result  # lazy: Hermes owns this name (read-only here)

    record = read_delivery_result(home, delivery_id)
    return record if isinstance(record, dict) else None


def _broadcast(payload: Dict[str, Any]) -> None:
    from hermes_cli.plugin_events import broadcast_plugin_event  # lazy: a plugin-only process has no gateway

    broadcast_plugin_event(PLUGIN_ID, EVENT, payload)


def _root() -> Optional[Path]:
    try:
        from hermes_constants import get_default_hermes_root  # lazy

        return Path(get_default_hermes_root())
    except Exception:  # noqa: BLE001 - no root, no scan: the watch is dropped after NO_RECORD_SECONDS
        env = os.environ.get("HERMES_HOME", "").strip()
        return Path(env) if env else None


def _homes() -> List[Path]:
    """The root home and each ``<root>/profiles/<name>`` (the roster scan of ``tools/bot_mode_dm_coordination.py``)."""
    root = _root()
    if root is None:
        return []
    homes = [root]
    try:
        homes += sorted(path for path in (root / "profiles").iterdir() if path.is_dir())
    except OSError:
        pass
    return homes


def _profile_name(home: Path) -> str:
    return home.name if home.parent.name == "profiles" else "default"


def locate(delivery_id: str) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """``(home, record)`` of the first home on this install that holds the delivery's receipt, else None. Never raises."""
    if not isinstance(delivery_id, str) or not _ID_RE.fullmatch(delivery_id):
        return None
    for home in _homes():
        try:
            record = _read_delivery(home, delivery_id)
        except Exception:  # noqa: BLE001 - an unreadable mailbox is "not here" for this tick
            log.debug("delivery %s: read failed in %s", delivery_id, home, exc_info=True)
            continue
        if record is not None:
            return home, record
    return None


def public(record: Dict[str, Any], home: Path, delivery_id: str, sender: str = "", updated_at: Any = None) -> Dict[str, Any]:
    """The five keys a receipt may show: ``delivery_id, status, from, to, updated_at``. Nothing else is ever copied from a record.

    ``from`` is the record's ``author.id`` without ``bot:``, else ``sender``; ``to`` is the profile of the home the record is in;
    ``status`` is None for a value that is not one of ``STATUSES``.
    """
    author = record.get("author")
    author_id = author.get("id") if isinstance(author, dict) else None
    sender_name = sender
    if isinstance(author_id, str) and author_id.startswith("bot:") and _PROFILE_RE.fullmatch(author_id[4:]):
        sender_name = author_id[4:]
    status = record.get("status")
    return {
        "delivery_id": delivery_id,
        "status": status if status in STATUSES else None,
        "from": sender_name,
        "to": _profile_name(home),
        "updated_at": updated_at,
    }


def record_mtime(home: Path, delivery_id: str) -> Optional[int]:
    """Epoch seconds of the receipt file's last write (``<home>/runtime/bot_live_delivery/<id>.json``), else None. Never raises."""
    if not isinstance(delivery_id, str) or not _ID_RE.fullmatch(delivery_id):
        return None
    try:
        return int((Path(home) / "runtime" / "bot_live_delivery" / f"{delivery_id}.json").stat().st_mtime)
    except (OSError, ValueError, OverflowError):
        return None


def owned_receipt(delivery_id: str, bot: str) -> Optional[Dict[str, Any]]:
    """What ``bot`` may read of one delivery: ``{delivery_id, status, from, to, updated_at}``, or None.

    None for a bad id or bot, an unknown delivery, a record whose ``author.id`` is not exactly ``bot:<bot>`` (the owner rule of
    ``tools/bot_mode_dm_coordination.py``) and a status that is not one of ``STATUSES``: the caller cannot tell these apart.
    Never raises; nothing but the five keys of ``public()`` is copied out of the record.
    """
    try:
        if not isinstance(bot, str) or not _BOT_RE.fullmatch(bot):
            return None
        found = locate(delivery_id)
        if found is None:
            return None
        home, record = found
        author = record.get("author")
        if not isinstance(author, dict) or author.get("id") != f"bot:{bot}":
            return None
        shown = public(record, home, delivery_id, sender=bot, updated_at=record_mtime(home, delivery_id))
        return shown if shown["status"] is not None else None
    except Exception:  # noqa: BLE001 - a read endpoint answers "no status", never a 500
        log.debug("delivery %s: owned_receipt failed", delivery_id, exc_info=True)
        return None


# ---- liveness ---------------------------------------------------------------------------------------------------------------

def set_alive(probe: Optional[Callable[[], Any]]) -> None:
    """Add a liveness probe (one per registration), or clear them all with None. Same idea as ``proxy_runtime.set_alive``."""
    with _lock:
        _state["released"] = False
        if probe is None:
            _state["probes"] = []
            return
        _state["probes"] = [known for known in _state["probes"] if _answers(known)] + [probe]


def _answers(probe: Callable[[], Any]) -> bool:
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001 - a raising probe counts as dead
        return False


def is_alive() -> bool:
    """True when no probe was ever installed, or at least one answers alive. False once every registration was released."""
    with _lock:
        if _state["released"]:
            return False
        probes = list(_state["probes"])
    return not probes or any(_answers(probe) for probe in probes)


def release(probe: Callable[[], Any]) -> None:
    """A registration was unloaded: forget its probe; when no other registration is alive, stop the watcher."""
    with _lock:
        if probe not in _state["probes"]:
            return
        _state["probes"] = [known for known in _state["probes"] if known is not probe]
        others = list(_state["probes"])
    if not any(_answers(known) for known in others):
        with _lock:
            _state["released"] = True
        stop()


def set_sender(provider: Optional[Callable[[], str]]) -> None:
    """The function that names the sending bot's profile (``__init__._updated_by``)."""
    _state["sender"] = provider


def _sender() -> str:
    provider = _state.get("sender")
    try:
        name = provider() if callable(provider) else "bot"
    except Exception:  # noqa: BLE001
        name = "bot"
    return name if isinstance(name, str) and name else "bot"


# ---- the hook ---------------------------------------------------------------------------------------------------------------

def on_post_tool_call(**kw: Any) -> None:
    """``post_tool_call``: start a watch for a ``message_agent`` ``queued`` ack. O(1), reads no file, never raises."""
    try:
        if kw.get("tool_name") != "message_agent":
            return
        raw = kw.get("result")
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8", "replace")
        answer = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(answer, dict) or answer.get("status") != "queued":
            return
        delivery_id = answer.get("delivery_id")
        if not isinstance(delivery_id, str) or not _ID_RE.fullmatch(delivery_id):
            return
        if not is_alive():  # Hermes keeps a removed plugin's hook until the process restarts
            return
        session_id, tool_call_id = kw.get("session_id"), kw.get("tool_call_id")
        watch(delivery_id, sender=_sender(),
              session_id=session_id if isinstance(session_id, str) else "",
              tool_call_id=tool_call_id if isinstance(tool_call_id, str) else "")
    except Exception:  # noqa: BLE001 - an observer must never break the tool call
        log.debug("post_tool_call hook failed", exc_info=True)


# ---- the watcher ------------------------------------------------------------------------------------------------------------

def watch(delivery_id: str, *, sender: str, session_id: str, tool_call_id: str) -> bool:
    """Watch one delivery. The 33rd watch drops the oldest. False when the id is bad or already watched."""
    if not isinstance(delivery_id, str) or not _ID_RE.fullmatch(delivery_id):
        return False
    with _lock:
        if delivery_id in _watches:
            return False
        while len(_watches) >= MAX_WATCHES:
            dropped, _old = _watches.popitem(last=False)
            log.info("delivery watch cap %d reached: dropped the oldest (%s)", MAX_WATCHES, dropped)
        _watches[delivery_id] = _Watch(delivery_id, sender, session_id, tool_call_id, _clock())
        _ensure_thread()
    return True


def watching() -> List[str]:
    with _lock:
        return list(_watches)


def _ensure_thread() -> None:
    """Start the one thread when there is none (caller holds the lock)."""
    thread = _state["thread"]
    if thread is not None and thread.is_alive():
        return
    stop_event = threading.Event()
    thread = threading.Thread(target=_run, args=(stop_event,), name=THREAD_NAME, daemon=True)
    _state.update(thread=thread, stop=stop_event)
    thread.start()


def _payload(w: _Watch, record: Dict[str, Any], home: Path, status: str) -> Dict[str, Any]:
    shown = public(record, home, w.delivery_id, sender=w.sender, updated_at=int(_wall()))
    return {
        "delivery_id": w.delivery_id,
        "status": status,
        "from": shown["from"],
        "to": shown["to"],
        "updated_at": shown["updated_at"],
        "session_id": w.session_id,
        "tool_call_id": w.tool_call_id,
    }


def _drop(w: _Watch) -> None:
    with _lock:
        if _watches.get(w.delivery_id) is w:
            del _watches[w.delivery_id]


def _step(w: _Watch, now: float, stop_event: threading.Event) -> None:
    age = now - w.started
    if age >= GIVE_UP_SECONDS:
        log.debug("delivery %s: not final after %ds, dropped", w.delivery_id, GIVE_UP_SECONDS)
        _drop(w)
        return
    if w.home is None:
        found = locate(w.delivery_id)
        if found is not None:
            w.home = found[0]
        record = found[1] if found is not None else None
    else:
        try:
            record = _read_delivery(w.home, w.delivery_id)
        except Exception:  # noqa: BLE001
            log.debug("delivery %s: read failed", w.delivery_id, exc_info=True)
            record = None
    if record is None and w.home is None and age >= NO_RECORD_SECONDS:
        log.debug("delivery %s: no receipt in %ds, dropped", w.delivery_id, NO_RECORD_SECONDS)
        _drop(w)
        return
    if record is not None and w.home is not None:
        status = record.get("status")
        if status in STATUSES and status != w.last:
            with _lock:
                live = _watches.get(w.delivery_id) is w and not stop_event.is_set()
            if not live:
                return
            w.last = status
            try:
                _broadcast(_payload(w, record, w.home, status))
            except Exception:  # noqa: BLE001 - one lost frame must not kill the watcher
                log.debug("delivery %s: broadcast failed", w.delivery_id, exc_info=True)
        if status in _TERMINAL:
            _drop(w)
            return
    limit = GIVE_UP_SECONDS if w.home is not None else NO_RECORD_SECONDS
    w.next_due = min(now + _interval(age), w.started + limit)  # wake at the deadline itself, not up to 10 s after it


def tick(stop_event: Optional[threading.Event] = None) -> float:
    """Read every watch that is due. Returns the seconds until the next one is (``MAX_WAIT_SECONDS`` at most)."""
    stop_event = stop_event or threading.Event()
    now = _clock()
    with _lock:
        due = [w for w in _watches.values() if w.next_due <= now]
    for w in due:
        if stop_event.is_set():
            break
        try:
            _step(w, now, stop_event)
        except Exception:  # noqa: BLE001 - one bad delivery must not stop the others
            log.debug("delivery %s: step failed", w.delivery_id, exc_info=True)
            w.next_due = now + _interval(now - w.started)
    with _lock:
        soonest = min((w.next_due for w in _watches.values()), default=None)
    if soonest is None:
        return MAX_WAIT_SECONDS
    return max(0.0, min(MAX_WAIT_SECONDS, soonest - _clock()))


def _run(stop_event: threading.Event) -> None:
    idle_since = _clock()
    while not stop_event.is_set():
        if not is_alive():
            log.debug("liveness probe is false: delivery watcher exits")
            with _lock:
                _watches.clear()
                _forget(stop_event)
            return
        delay = tick(stop_event)
        with _lock:
            if _watches:
                idle_since = _clock()
            elif _clock() - idle_since >= IDLE_EXIT_SECONDS:
                _forget(stop_event)  # under the lock: a watch() that follows starts a new thread
                return
        stop_event.wait(delay)
    with _lock:
        _forget(stop_event)


def _forget(stop_event: threading.Event) -> None:
    if _state["stop"] is stop_event:
        _state.update(thread=None, stop=None)


def stop() -> None:
    """End the thread and forget every watch. Waits at most 2 s. Safe to call twice and from the thread itself."""
    with _lock:
        stop_event, thread = _state["stop"], _state["thread"]
        _watches.clear()
        _state.update(thread=None, stop=None)
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(JOIN_SECONDS)


# Lets __init__.py tell this copy from a stale one held by a gateway that loaded an older plugin version.
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)
