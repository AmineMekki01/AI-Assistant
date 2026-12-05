import json
from types import SimpleNamespace

import pytest

from app.memory import extractor, retrieval
from app.tools import memory as memory_tools


def _fake_openai(monkeypatch, facts, seen):
    class Completions:
        async def create(self, **kwargs):
            seen.append(kwargs)
            msg = SimpleNamespace(content=json.dumps({"facts": facts}))
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    import openai

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda: fake)


@pytest.mark.asyncio
async def test_new_facts_are_stored_and_known_ones_skipped(monkeypatch):
    seen, stored = [], []
    _fake_openai(monkeypatch, [
        {"content": "The user's sister is named Lina", "category": "relationship"},
        {"content": "The user likes jazz", "category": "preference"},
    ], seen)

    async def fake_recall(query, top_k=5, **_):
        sim = 0.95 if "jazz" in query else 0.2  # jazz already known
        return [SimpleNamespace(raw_similarity=sim)], "ok"

    async def fake_remember(content, category):
        stored.append((content, category))

    monkeypatch.setattr(retrieval, "smart_recall", fake_recall)
    monkeypatch.setattr(memory_tools, "memory_remember", fake_remember)

    out = await extractor.remember_new_facts("my sister Lina is coming and I love jazz", "Lovely.")
    assert out == ["The user's sister is named Lina"]
    assert stored == [("The user's sister is named Lina", "relationship")]
    assert seen[0]["response_format"]["json_schema"]["strict"] is True


@pytest.mark.asyncio
async def test_short_turns_skip_and_errors_never_raise(monkeypatch):
    seen = []
    _fake_openai(monkeypatch, [], seen)
    assert await extractor.remember_new_facts("next song") == []
    assert seen == []  # no API call for tiny commands

    import openai

    def broken():
        raise RuntimeError("no network")

    monkeypatch.setattr(openai, "AsyncOpenAI", broken)
    assert await extractor.remember_new_facts("my name is Amine and I live in Montpellier") == []
