"""Needs you (v0.9): the kanban cards that wait on the person, across every board, and the answer that resumes one.

A bot that cannot go on without the person blocks its card with kind ``needs_input`` (stock ``kanban_block``). Those cards sit in each board's
blocked column, one board at a time. This module lists them across all boards for one page in the app, and takes the person's answer.

- ``list_items()`` reads every board that is not archived through its own READ-ONLY connection (``mode=ro`` and ``query_only``): the cards with
  ``status = 'blocked' AND block_kind = 'needs_input'``, newest block first, each with the reason the bot gave, the last comment, and the
  choices the bot offered. A board that cannot be read is named in ``errors`` and the others still answer. Nothing is written.
- ``answer()`` writes the person's words as a comment (``ANSWER: <text>``) and unblocks the card, both through STOCK's own calls
  (``hermes_cli.kanban_db.add_comment`` and ``unblock_task`` on ``kanban_db_connect.connect(board=)``), so the board's events, guards and the
  dispatcher see exactly what a comment and an unblock from the board itself would give them. With ``resume=False`` only the comment is
  written and the card stays blocked (a parked card that should stay parked). A card that is not blocked on ``needs_input`` is refused and
  nothing is written; a board that does not exist is never created. When the comment is written and the unblock then fails or changes
  nothing, that is an error that says the answer was saved (``NotResumed``), never a success.

The choices convention (optional, for the bot that blocks): one line ``Choices: first | second | third`` in the block reason, or in a later
comment. The page shows them as buttons; the person can always type instead.

Pure stdlib at module load; the stock Hermes imports happen inside the functions.
"""
from __future__ import annotations

import getpass
import importlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WAITING_KIND = "needs_input"
ANSWER_PREFIX = "ANSWER: "
MAX_ANSWER_CHARS = 4000
MAX_REASON_CHARS = 1200
MAX_BODY_CHARS = 2000
MAX_COMMENT_CHARS = 1200
MAX_CHOICES = 6
MAX_CHOICE_CHARS = 80
MAX_ITEMS = 300
CONNECT_TIMEOUT_SECONDS = 2.0

# Stock's own slug rule (1-64 chars, lowercase alphanumerics, hyphens and underscores, not starting with '-' or '_'), kept here so a bad
# name is refused before any path is built from it.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CHOICES_RE = re.compile(r"^[ \t]*choices[ \t]*:[ \t]*(.+?)[ \t]*$", re.IGNORECASE | re.MULTILINE)


class NotFound(LookupError):
    """The board or the card does not exist."""


class NotWaiting(RuntimeError):
    """The card exists but is not blocked on ``needs_input`` (already answered, done, or blocked for another reason)."""


class NotResumed(RuntimeError):
    """The answer WAS written as a comment, but the card could not be unblocked. ``status`` is the card's status now ("" when it could
    not be read); ``failed`` is True when stock's unblock raised, False when it answered that it changed nothing."""

    def __init__(self, message: str, *, status: str = "", failed: bool = False):
        super().__init__(message)
        self.status = status
        self.failed = failed


def _kanban():
    return importlib.import_module("hermes_cli.kanban_db")


def _slug(board: Any) -> str:
    slug = str(board or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise ValueError("board must be a board name: 1 to 64 lowercase letters, digits, hyphens or underscores.")
    return slug


def _cut(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def split_choices(text: Any) -> Tuple[str, List[str]]:
    """``(text without its Choices line, the choices)``. The last ``Choices:`` line wins; at most MAX_CHOICES, each cut to MAX_CHOICE_CHARS."""
    raw = str(text or "")
    found = list(_CHOICES_RE.finditer(raw))
    if not found:
        return raw.strip(), []
    last = found[-1]
    choices = [part.strip()[:MAX_CHOICE_CHARS].rstrip() for part in last.group(1).split("|")]
    choices = [c for c in choices if c][:MAX_CHOICES]
    rest = (raw[:last.start()] + raw[last.end():]).strip()
    return rest, choices


def open_readonly(path: Path) -> sqlite3.Connection:
    """A board through a read-only URI with ``query_only``: the list can never write to a board. Raises when the file is missing or unreadable."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA query_only=1")
        conn.row_factory = sqlite3.Row
    except BaseException:
        conn.close()
        raise
    return conn


def _reason_of(payload: Any) -> str:
    try:
        data = json.loads(payload) if isinstance(payload, str) else payload
    except ValueError:
        return ""
    return str(data.get("reason") or "") if isinstance(data, dict) else ""


def _board_items(slug: str, name: str, path: Path) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    with closing(open_readonly(path)) as conn:
        rows = conn.execute(
            "SELECT id, title, body, assignee, priority, created_at FROM tasks WHERE status = 'blocked' AND block_kind = ? "
            "ORDER BY created_at DESC LIMIT ?", (WAITING_KIND, MAX_ITEMS)).fetchall()
        for row in rows:
            event = conn.execute("SELECT payload, created_at FROM task_events WHERE task_id = ? AND kind = 'blocked' ORDER BY id DESC LIMIT 1",
                                 (row["id"],)).fetchone()
            comment = conn.execute("SELECT author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                                   (row["id"],)).fetchone()
            reason, choices = split_choices(_reason_of(event["payload"]) if event else "")
            last_comment = None
            if comment is not None:
                comment_text, comment_choices = split_choices(comment["body"])
                choices = comment_choices or choices  # a later comment that offers choices replaces the ones in the reason
                last_comment = {"author": str(comment["author"] or ""), "body": _cut(comment_text, MAX_COMMENT_CHARS),
                                "at": int(comment["created_at"] or 0)}
            asked = f"{reason}\n{last_comment['body'] if last_comment else ''}"
            items.append({
                "board": slug, "board_name": name, "id": str(row["id"]), "title": _cut(row["title"], 300),
                "assignee": str(row["assignee"] or ""), "priority": int(row["priority"] or 0),
                "reason": _cut(reason, MAX_REASON_CHARS), "body": _cut(row["body"], MAX_BODY_CHARS), "choices": choices,
                "question": bool(choices) or "?" in asked, "last_comment": last_comment,
                "blocked_at": int((event["created_at"] if event else row["created_at"]) or 0),
            })
    return items


def list_items() -> Dict[str, Any]:
    """Every card blocked on ``needs_input`` on every board that is not archived: ``{items, boards, errors}``, newest block first."""
    kanban_db = _kanban()
    items: List[Dict[str, Any]] = []
    boards: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for meta in kanban_db.list_boards(include_archived=False):
        slug = str(meta.get("slug") or "")
        if not _SLUG_RE.match(slug):
            continue
        name = str(meta.get("name") or slug)
        path = Path(kanban_db.kanban_db_path(slug))
        found: List[Dict[str, Any]] = []
        if path.is_file():
            try:
                found = _board_items(slug, name, path)
            except (sqlite3.Error, OSError) as exc:
                errors.append({"board": slug, "error": f"{type(exc).__name__}: {exc}"[:200]})
                continue
        boards.append({"slug": slug, "name": name, "waiting": len(found)})
        items.extend(found)
    items.sort(key=lambda item: (-item["blocked_at"], item["board"], item["id"]))
    return {"items": items[:MAX_ITEMS], "boards": boards, "errors": errors, "kind": WAITING_KIND}


def host_user() -> str:
    """The OS account running this Hermes, or ``""`` when it has no name: who an answer is from when nobody signed in."""
    try:
        return getpass.getuser().strip()
    except (KeyError, OSError):
        return ""


def answer(board: Any, task_id: Any, text: Any, *, author: Any = None, resume: Any = True) -> Dict[str, Any]:
    """Write ``text`` as a comment on a card blocked on ``needs_input`` and, unless ``resume`` is False, unblock it. Both through stock.

    Raises ``ValueError`` (bad board name, empty or overlong text, ``resume`` not a boolean), ``NotFound`` (no such board or card) and
    ``NotWaiting`` (the card is not blocked on ``needs_input``): nothing is written before every check has passed. A comment that cannot
    be written raises what stock raised, and the unblock is never tried. ``NotResumed``: the comment was written and the unblock was not
    done (stock answered false, or raised); the card can be answered again.
    """
    slug = _slug(board)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text is required: the answer in your own words.")
    body = text.strip()
    if len(body) > MAX_ANSWER_CHARS:
        raise ValueError(f"text is limited to {MAX_ANSWER_CHARS} characters.")
    if not isinstance(resume, bool):
        raise ValueError("resume must be true or false.")
    card = str(task_id or "").strip()
    if not card or len(card) > 128:
        raise ValueError("task_id is required.")
    who = str(author or "").strip() or host_user() or "dashboard"

    kanban_db = _kanban()
    known = {str(meta.get("slug") or "") for meta in kanban_db.list_boards(include_archived=False)}
    path = Path(kanban_db.kanban_db_path(slug))
    if slug not in known or not path.is_file():  # stock's connect(board=) would create a missing board: never reach it for one
        raise NotFound(f"No board named '{slug}'.")
    connect = importlib.import_module("hermes_cli.kanban_db_connect").connect
    with closing(connect(board=slug)) as conn:
        task = kanban_db.get_task(conn, card)
        if task is None:
            raise NotFound(f"No card {card} on board '{slug}'.")
        if task.status != "blocked" or getattr(task, "block_kind", None) != WAITING_KIND:
            raise NotWaiting(f"Card {card} is not waiting for an answer (status {task.status}).")
        kanban_db.add_comment(conn, card, who, ANSWER_PREFIX + body)
        resumed, failure = False, None
        if resume:
            try:
                resumed = bool(kanban_db.unblock_task(conn, card))
            except Exception as exc:  # noqa: BLE001 - the comment is already written: say so, whatever stopped the unblock
                failure = exc
            if not resumed:  # stock refused or failed, or another writer moved the card between the check and the unblock
                try:
                    now = str(getattr(kanban_db.get_task(conn, card), "status", "") or "")
                except Exception:  # noqa: BLE001
                    now = ""
                why = f" ({type(failure).__name__})" if failure is not None else ""
                raise NotResumed(f"Your answer was saved as a comment on card {card}, but the card could not be unblocked{why}"
                                 f"{': it is still ' + now if now else ''}.", status=now, failed=failure is not None) from failure
        after = kanban_db.get_task(conn, card)
    return {"ok": True, "board": slug, "id": card, "status": str(getattr(after, "status", "") or ""), "resumed": resumed}


# Lets dashboard/plugin_api.py tell this copy from a stale one held by a process that loaded an older plugin version.
_positronick_fingerprint = (Path(__file__).stat().st_mtime_ns, Path(__file__).stat().st_size)
