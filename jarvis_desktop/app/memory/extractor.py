"""Save durable facts about the user that come up in conversation.

After every turn, one small structured-output call pulls out facts worth keeping
("my sister Lina lives in Lyon"); anything already stored (similarity >= 0.9)
is skipped. Explicit "remember that ..." still goes through the memory_remember tool.
"""

from __future__ import annotations

import json
import os
from typing import Dict, List

from ..core.logging import StructuredLog

log = StructuredLog(__name__)

CATEGORIES = ["identity", "preference", "relationship", "goal", "schedule", "other"]
DUPLICATE_SIMILARITY = 0.9

_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "category": {"type": "string", "enum": CATEGORIES},
                },
                "required": ["content", "category"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}

_INSTRUCTIONS = """You decide what a personal assistant should remember long-term about its user.
Extract only DURABLE facts the user stated about themselves: identity, preferences,
relationships (names!), goals, recurring schedule. Write each as one short sentence
starting with "The user" (e.g. "The user's sister is named Lina and lives in Lyon").
Preferences stated inside a request still count: "I hate jazz, play something else"
-> "The user dislikes jazz".
Do NOT extract: questions, requests, one-off tasks or reminders, today's plans,
moods, facts about the world, or anything the assistant said.
Most turns contain nothing worth keeping: return {"facts": []}."""


async def extract_facts(user_text: str, assistant_text: str = "") -> List[Dict[str, str]]:
    from openai import AsyncOpenAI

    resp = await AsyncOpenAI().chat.completions.create(
        model=os.getenv("MEMORY_LLM_MODEL") or os.getenv("OPENAI_UTILITY_MODEL", "gpt-5.4-nano"),
        messages=[
            {"role": "system", "content": _INSTRUCTIONS},
            {"role": "user", "content": f"User said: {user_text}\nAssistant replied: {assistant_text}"},
        ],
        response_format={"type": "json_schema", "json_schema": {"name": "facts", "strict": True, "schema": _SCHEMA}},
    )
    facts = json.loads(resp.choices[0].message.content or "{}").get("facts", [])
    return [f for f in facts if f.get("content", "").strip()]


async def remember_new_facts(user_text: str, assistant_text: str = "") -> List[str]:
    """Extract facts from one turn and store the ones not already known. Never raises."""
    if len((user_text or "").split()) < 3:  # "yes", "stop", "next song"
        return []
    try:
        from ..tools.memory import memory_remember
        from .retrieval import smart_recall

        stored = []
        for fact in await extract_facts(user_text, assistant_text):
            hits, _ = await smart_recall(fact["content"], top_k=1)
            if hits and hits[0].raw_similarity >= DUPLICATE_SIMILARITY:
                continue
            await memory_remember(fact["content"], fact["category"])
            stored.append(fact["content"])
        if stored:
            log.info("memory.auto_stored", facts=stored)
        return stored
    except Exception as e:
        log.warning("memory.extraction_failed", error=str(e))
        return []
