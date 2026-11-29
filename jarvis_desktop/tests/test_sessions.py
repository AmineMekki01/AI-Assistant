import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.memory import sessions


@pytest.mark.asyncio
async def test_summaries_are_saved_and_only_recent_ones_returned(tmp_path, monkeypatch):
    path = tmp_path / "sessions.jsonl"
    sent = []

    class Completions:
        async def create(self, **kwargs):
            sent.append(kwargs["messages"][1]["content"])
            msg = SimpleNamespace(content=f"Summary {len(sent)}.")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    import openai

    monkeypatch.setattr(openai, "AsyncOpenAI", lambda: SimpleNamespace(chat=SimpleNamespace(completions=Completions())))

    assert sessions.recent_summaries(path=path) == ""
    t0 = datetime(2026, 11, 27, 14, 5).astimezone()
    for i in range(4):
        turns = [(t0 + timedelta(days=i), f"question {i}", "answer"), (t0 + timedelta(days=i, minutes=3), "thanks", "ok")]
        assert await sessions.summarize_and_save(turns, path=path) == f"Summary {i + 1}."

    assert "User: question 0\nJARVIS: answer" in sent[0]
    block = sessions.recent_summaries(n=3, path=path)
    assert "Summary 1." not in block and "Summary 4." in block
    assert block.splitlines()[1].startswith("- Sat 28 Nov 14:05")
    assert json.loads(path.read_text().splitlines()[0])["end"].startswith("2026-11-27T14:08")


@pytest.mark.asyncio
async def test_failed_summary_writes_nothing(tmp_path, monkeypatch):
    import openai

    def broken():
        raise RuntimeError("offline")

    monkeypatch.setattr(openai, "AsyncOpenAI", broken)
    path = tmp_path / "s.jsonl"
    assert await sessions.summarize_and_save([(datetime.now().astimezone(), "hi there you", "hello")], path=path) == ""
    assert not path.exists()
