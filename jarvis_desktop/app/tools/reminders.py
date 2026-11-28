"""Voice reminders and timers.

Stored in SQLite (~/.jarvis/reminders.db). ``main.py`` runs a background
loop that calls :func:`pop_due_reminders` and speaks them when they are due.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..runtime import tool

_DB_PATH = Path.home() / ".jarvis" / "reminders.db"


def _conn() -> sqlite3.Connection:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            due_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            reminded INTEGER DEFAULT 0,
            recurring TEXT DEFAULT NULL
        )
        """
    )
    return conn


def _now() -> datetime:
    return datetime.now().astimezone()


def _parse_time(value: str) -> datetime:
    """ISO datetime; a value without timezone is taken as local time."""
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt.astimezone()  # naive -> local, aware -> converted to local


def _pending() -> List[Dict[str, Any]]:
    """Not-yet-delivered reminders, soonest first (sorted in Python: stored
    offsets can differ across DST, so string order isn't time order)."""
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM reminders WHERE reminded = 0")]
    for r in rows:
        r["due"] = _parse_time(r["due_at"])
    return sorted(rows, key=lambda r: r["due"])


def _find(identifier: str) -> Optional[Dict[str, Any]]:
    """Match by 1-based number from reminder_list, or by text substring."""
    needle = (identifier or "").strip().lower()
    if not needle:
        return None
    pending = _pending()
    if needle.isdigit():
        idx = int(needle)
        return pending[idx - 1] if 1 <= idx <= len(pending) else None
    return next((r for r in pending if needle in r["text"].lower()), None)


def _friendly(due: datetime, now: datetime) -> str:
    seconds = (due - now).total_seconds()
    if seconds < 0:
        return "overdue"
    if seconds < 60:
        return "in less than a minute"
    if seconds < 3600:
        return f"in {round(seconds / 60)} minutes"
    if due.date() == now.date():
        return f"today at {due.strftime('%H:%M')}"
    if due.date() == (now + timedelta(days=1)).date():
        return f"tomorrow at {due.strftime('%H:%M')}"
    return due.strftime("on %A %d %B at %H:%M")


def pop_due_reminders() -> List[str]:
    """Return texts of reminders that are due now and mark them delivered."""
    now = _now()
    due = [r for r in _pending() if r["due"] <= now]
    if due:
        with _conn() as conn:
            conn.executemany("UPDATE reminders SET reminded = 1 WHERE id = ?", [(r["id"],) for r in due])
    return [r["text"] for r in due]


@tool(
    name="reminder_create",
    description=(
        "Set a reminder or timer that JARVIS will say out loud when due. "
        "Use delay_minutes for relative times ('in 20 minutes' -> 20, 'in 2 hours' -> 120, "
        "a 5 minute timer -> 5). Use at for clock times / dates as local ISO datetime "
        "('2026-03-05T15:00'), computed from the current time you were given."
    ),
    parameters={
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "What to remind the user about, e.g. 'call mom'"},
            "delay_minutes": {"type": "number", "description": "Minutes from now"},
            "at": {"type": "string", "description": "Local ISO datetime; overrides delay_minutes"},
        },
        "required": ["text"],
    },
)
async def reminder_create(text: str, delay_minutes: float = 0, at: str = "") -> str:
    text = (text or "").strip()
    if not text:
        return "Error: reminder text is required."

    now = _now()
    if at:
        try:
            due = _parse_time(at)
        except ValueError:
            return f"Error: could not parse time '{at}'. Use ISO like 2026-03-05T15:00."
    elif delay_minutes and float(delay_minutes) > 0:
        due = now + timedelta(minutes=float(delay_minutes))
    else:
        return "Error: ask the user when they want to be reminded."

    if due <= now:
        return "Error: that time is in the past. Ask the user for a future time."

    with _conn() as conn:
        conn.execute(
            "INSERT INTO reminders (id, text, due_at, created_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), text, due.isoformat(), now.isoformat()),
        )
    return f"Reminder set: '{text}' {_friendly(due, now)}."


@tool(
    name="reminder_list",
    description="List the user's upcoming reminders and timers.",
)
async def reminder_list() -> str:
    pending = _pending()
    if not pending:
        return "No upcoming reminders."
    now = _now()
    lines = [f"{i}. {r['text']} ({_friendly(r['due'], now)})" for i, r in enumerate(pending, 1)]
    return f"Upcoming reminders ({len(pending)}):\n" + "\n".join(lines)


@tool(
    name="reminder_cancel",
    description="Cancel a reminder by its text (or part of it) or its number from reminder_list.",
    parameters={
        "type": "object",
        "properties": {"identifier": {"type": "string", "description": "Reminder text, substring, or number"}},
        "required": ["identifier"],
    },
)
async def reminder_cancel(identifier: str) -> str:
    match = _find(identifier)
    if match is None:
        return f"Could not find a reminder matching '{identifier}'."
    with _conn() as conn:
        conn.execute("DELETE FROM reminders WHERE id = ?", (match["id"],))
    return f"Cancelled reminder: {match['text']}"


@tool(
    name="reminder_snooze",
    description="Snooze a reminder by N minutes, including one that was just announced ('snooze that').",
    parameters={
        "type": "object",
        "properties": {
            "identifier": {"type": "string", "description": "Reminder text, substring, or number"},
            "minutes": {"type": "integer", "description": "Minutes to snooze (default 10)"},
        },
        "required": ["identifier"],
    },
)
async def reminder_snooze(identifier: str, minutes: int = 10) -> str:
    minutes = max(1, int(minutes or 10))
    match = _find(identifier) or _find_recent_delivered(identifier)
    if match is None:
        return f"Could not find a reminder matching '{identifier}'."
    new_due = _now() + timedelta(minutes=minutes)
    with _conn() as conn:
        conn.execute(
            "UPDATE reminders SET due_at = ?, reminded = 0 WHERE id = ?",
            (new_due.isoformat(), match["id"]),
        )
    return f"Snoozed '{match['text']}' for {minutes} minutes."


def _find_recent_delivered(identifier: str) -> Optional[Dict[str, Any]]:
    """Snoozing usually targets the reminder that just fired (already delivered)."""
    needle = (identifier or "").strip().lower()
    with _conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM reminders WHERE reminded = 1")]
    rows.sort(key=lambda r: _parse_time(r["due_at"]), reverse=True)
    return next((r for r in rows if not needle.isdigit() and needle in r["text"].lower()), rows[0] if rows else None)
