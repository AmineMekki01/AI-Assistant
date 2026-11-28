from types import SimpleNamespace

import pytest

from app.runtime import orchestrator as orch_mod
from app.runtime.orchestrator import Orchestrator, _flush_sentences


def _chunk(content=None, tool_calls=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def _tc(index, id=None, name=None, arguments=None):
    return SimpleNamespace(index=index, id=id, function=SimpleNamespace(name=name, arguments=arguments))


class FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


def _client(rounds, seen_models):
    async def create(**kwargs):
        assert kwargs["stream"] is True
        seen_models.append(kwargs["model"])
        return FakeStream(rounds.pop(0))

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_flush_sentences_emits_only_complete_sentences():
    out = []
    pos = _flush_sentences("Hello there. How are", 0, out.append)
    assert out == ["Hello there."]
    pos = _flush_sentences("Hello there. How are you? Fine", pos, out.append)
    assert out == ["Hello there.", "How are you?"]
    assert "Hello there. How are you? Fine"[pos:].strip() == "Fine"


@pytest.mark.asyncio
async def test_orchestrator_streams_final_answer_and_runs_tool_round(monkeypatch):
    seen_models = []
    rounds = [
        # Round 1: a tool call split across chunks; must not be spoken.
        [
            _chunk(tool_calls=[_tc(0, id="c1", name="get_time", arguments='{"a"')]),
            _chunk(tool_calls=[_tc(0, arguments=": 1}")]),
        ],
        # Round 2: the spoken answer.
        [_chunk("It is noon. "), _chunk("Anything"), _chunk(" else?")],
    ]
    calls = []

    async def fake_call(name, args):
        calls.append((name, args))
        return {"ok": True, "result": "12:00"}

    monkeypatch.setattr(orch_mod.REGISTRY, "call", fake_call)
    o = Orchestrator(tools=[])
    o._client = _client(rounds, seen_models)

    sentences = []
    reply = await o.handle("what time is it", on_sentence=sentences.append)

    assert calls == [("get_time", {"a": 1})]
    assert sentences == ["It is noon.", "Anything else?"]
    assert reply == "It is noon. Anything else?"
    assert o._get_client() is o._client  # client is reused


def test_model_escalates_after_two_tool_rounds(monkeypatch):
    monkeypatch.setenv("OPENAI_ORCHESTRATOR_MODEL", "small")
    monkeypatch.setenv("OPENAI_ORCHESTRATOR_MODEL_STRONG", "big")
    o = Orchestrator()
    assert [o._model_for(i) for i in range(4)] == ["small", "small", "big", "big"]
    monkeypatch.delenv("OPENAI_ORCHESTRATOR_MODEL_STRONG")
    assert o._model_for(5) == "small"


@pytest.mark.asyncio
async def test_requires_confirm_tool_runs_only_after_user_answers(monkeypatch):
    from app.runtime.registry import RegistryEntry, ToolRegistry

    ran = []

    async def lights_off(room: str = "") -> str:
        ran.append(room)
        return "done"

    reg = ToolRegistry()
    reg.register(RegistryEntry(name="lights_off", description="", parameters={"type": "object", "properties": {}},
                               handler=lights_off, kind="tool", requires_confirm=True))
    monkeypatch.setattr(orch_mod, "REGISTRY", reg)

    def call(args='{"room": "kitchen"}'):
        return [_chunk(tool_calls=[_tc(0, id="c", name="lights_off", arguments=args)])]

    seen = []
    o = Orchestrator(tools=[])
    o._client = _client([
        call(), call(), [_chunk("Shall I?")],  # turn 1: model tries to self-confirm -> both previews
        call(), [_chunk("Done.")],             # turn 2: user said yes -> runs
        call(), [_chunk("Shall I?")],          # turn 3: new request -> preview again
    ], seen)

    await o.handle("turn off the kitchen lights")
    assert ran == []
    await o.handle("yes")
    assert ran == ["kitchen"]
    await o.handle("again please")
    assert ran == ["kitchen"]  # needs a fresh yes


@pytest.mark.asyncio
async def test_stale_preview_does_not_count(monkeypatch):
    o = Orchestrator(tools=[])
    o._turn = 1
    assert o._confirmed("t", {"a": 1}) is False
    o._turn = 4  # user talked about other things since
    assert o._confirmed("t", {"a": 1}) is False
    o._turn = 5
    assert o._confirmed("t", {"a": 1}) is True
