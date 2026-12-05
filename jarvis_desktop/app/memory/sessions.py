"""Short summaries of past conversations, so JARVIS remembers what you talked about.

A conversation ends after ``IDLE_SECONDS`` of silence; it is summarised in 2-3
sentences and appended to ~/.jarvis/sessions.jsonl. The latest summaries are
added to every orchestrator turn.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from ..core.logging import StructuredLog

log = StructuredLog(__name__)

PATH = Path.home() / ".jarvis" / "sessions.jsonl"
IDLE_SECONDS = 600

Turn = Tuple[datetime, str, str]  # (when, user, assistant)


async def summarize_and_save(turns: List[Turn], path: Path | None = None) -> str:
    """Summarise one finished conversation and append it. Returns the summary ('' on failure)."""
    if not turns:
        return ""
    path = path or PATH
    transcript = "\n".join(f"User: {u}\nJARVIS: {a}" for _, u, a in turns)
    try:
        from openai import AsyncOpenAI

        resp = await AsyncOpenAI().chat.completions.create(
            model=os.getenv("OPENAI_UTILITY_MODEL", "gpt-5.4-nano"),
            messages=[
                {"role": "system", "content": (
                    "Summarise this conversation between a user and their assistant JARVIS in 2-3 "
                    "short sentences, for JARVIS to recall later: topics, decisions, anything left "
                    "to follow up. Plain text, third person ('The user asked ...')."
                )},
                {"role": "user", "content": transcript[-12000:]},
            ],
        )
        summary = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        log.warning("sessions.summary_failed", error=str(e))
        return ""
    if summary:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "start": turns[0][0].isoformat(timespec="minutes"),
                "end": turns[-1][0].isoformat(timespec="minutes"),
                "summary": summary,
            }, ensure_ascii=False) + "\n")
        log.info("sessions.saved", turns=len(turns), summary=summary[:120])
    return summary


def recent_summaries(n: int = 3, path: Path | None = None) -> str:
    """The last ``n`` summaries as a context block ('' if none)."""
    path = path or PATH
    if not path.exists():
        return ""
    # ponytail: reads the whole file each turn; fine for years of daily use (~KBs), tail it if it grows.
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()][-n:]
    if not rows:
        return ""
    lines = []
    for r in rows:
        start = datetime.fromisoformat(r["start"])
        lines.append(f"- {start.strftime('%a %d %b %H:%M')}: {r['summary']}")
    return "Earlier conversations with the user (oldest first):\n" + "\n".join(lines)
