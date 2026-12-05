from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.core import config as config_module
from app.core import realtime_session as rs


class FakeSessionSocket:
    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


@pytest.mark.asyncio
async def test_build_session_config_uses_configured_voice(monkeypatch):
    monkeypatch.setattr(rs, "load_all_capabilities", lambda: None)
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(
        openai_realtime_model="gpt-realtime-mini",
        openai_realtime_voice="ash",
        personal_info={"name": "Amine"},
    ))

    session = rs.RealtimeSession()
    payload = session._build_session_config([])
    cfg = payload["session"]

    assert payload["type"] == "session.update"
    assert cfg["model"] == "gpt-realtime-mini"
    assert cfg["audio"]["output"]["voice"] == "ash"
    assert cfg["tool_choice"] == "none"  # voice layer only speaks; the orchestrator thinks
    assert cfg["audio"]["input"]["turn_detection"]["create_response"] is False
    assert "Amine" in cfg["audio"]["input"]["transcription"]["prompt"]


@pytest.mark.asyncio
async def test_speak_direct_text_is_an_alias_for_speak(monkeypatch):
    monkeypatch.setattr(rs, "load_all_capabilities", lambda: None)
    session = rs.RealtimeSession()
    spoken = []

    async def fake_speak(text, **kwargs):
        spoken.append(text)

    monkeypatch.setattr(session, "speak", fake_speak)
    await session._speak_direct_text("Here is the briefing")
    assert spoken == ["Here is the briefing"]


@pytest.mark.asyncio
async def test_delegate_to_briefing_uses_normal_realtime_pipeline(monkeypatch):
    monkeypatch.setattr(rs, "load_all_capabilities", lambda: None)

    session = rs.RealtimeSession()
    session.ws = FakeSessionSocket()
    session._ws_alive = lambda: True

    spoke = []

    async def fail_if_direct_tts(text: str) -> None:
        spoke.append(text)

    monkeypatch.setattr(session, "_speak_direct_text", fail_if_direct_tts)

    async def fake_call(name, args):
        return {"ok": True, "result": "It’s a quiet day with no events."}

    monkeypatch.setattr(rs.REGISTRY, "call", fake_call)
    monkeypatch.setattr(rs.REGISTRY, "kind_of", lambda name: "agent")

    await session._handle_tool_call({
        "type": "response.function_call_arguments.done",
        "call_id": "call_123",
        "name": "delegate_to_briefing",
        "arguments": "{}",
    })

    payloads = [json.loads(message) for message in session.ws.sent]
    assert spoke == []
    assert payloads[0] == {
        "type": "conversation.item.create",
        "item": {
            "type": "function_call_output",
            "call_id": "call_123",
            "output": "It’s a quiet day with no events.",
        },
    }
    assert payloads[1] == session._build_response_create_event()


@pytest.mark.asyncio
async def test_send_user_text_emits_user_message_and_response(monkeypatch):
    monkeypatch.setattr(rs, "load_all_capabilities", lambda: None)
    session = rs.RealtimeSession()
    session.ws = FakeSessionSocket()
    session._ws_alive = lambda: True

    await session.send_user_text("yes")

    payloads = [json.loads(message) for message in session.ws.sent]
    assert payloads[0]["type"] == "conversation.item.create"
    assert payloads[0]["item"]["role"] == "user"
    assert payloads[0]["item"]["content"][0]["text"] == "yes"
    assert payloads[1] == session._build_response_create_event()


def test_turn_detection_never_lets_voice_layer_reply_or_interrupt(monkeypatch):
    from app.core import realtime_session as rs

    monkeypatch.delenv("JARVIS_SEMANTIC_TURNS", raising=False)
    monkeypatch.delenv("JARVIS_TURN_EAGERNESS", raising=False)
    cfg = rs._turn_detection_config()
    assert cfg == {"type": "semantic_vad", "eagerness": "auto", "create_response": False, "interrupt_response": False}

    monkeypatch.setenv("JARVIS_SEMANTIC_TURNS", "false")
    assert rs._turn_detection_config()["type"] == "server_vad"
    assert rs._turn_detection_config()["create_response"] is False


def test_server_commit_fires_turn_end_callback():
    from app.core import realtime_session as rs

    session = rs.RealtimeSession.__new__(rs.RealtimeSession)
    session._commit_ack_event = None
    fired = []
    session.on_turn_end = lambda: fired.append(True)
    session._handle_commit_event("input_audio_buffer.committed", {"item_id": "x"})
    assert fired == [True]
    assert session._input_buffer_committed is True


def test_upsample_16k_to_24k_keeps_duration_and_shape():
    import numpy as np

    t = np.arange(1280) / 16000
    tone = (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16).tobytes()
    out = np.frombuffer(rs.upsample_pcm16(tone), dtype=np.int16)
    assert out.size == 1920  # 80 ms at 24 kHz
    expected = (np.sin(2 * np.pi * 440 * np.linspace(0, t[-1], 1920)) * 10000)
    assert np.max(np.abs(out - expected)) < 200  # same waveform, just more samples
    assert rs.upsample_pcm16(b"") == b""


@pytest.mark.asyncio
async def test_acknowledge_reacts_to_the_users_audio_and_plays_it_once(monkeypatch):
    from app.core import realtime_session as rs

    played = []
    session = rs.RealtimeSession(on_audio=played.append)
    session._response_done_event = asyncio.Event()
    sent = []

    async def run(words):
        async def fake_send(event):
            sent.append(event)
            for index in (0, 1):  # the model sometimes says it twice
                for word in words:
                    await session._handle_pump_event({
                        "type": "response.output_audio_transcript.delta", "output_index": index, "delta": word,
                    })
                await session._handle_pump_event({
                    "type": "response.output_audio.delta", "output_index": index, "delta": "AAAA",
                })
            await session._handle_pump_event({"type": "response.done", "response": {"status": "completed"}})

        monkeypatch.setattr(session, "send_event", fake_send)
        played.clear()
        session.response_buffer = ""
        await session.acknowledge("item_1")

    await run(["Hmm,", " Nvidia,", " looking."])
    assert sent[0]["response"]["input"] == [{"type": "item_reference", "id": "item_1"}]
    assert sent[0]["response"]["conversation"] == "none"
    assert len(played) == 1  # second copy dropped
    assert session.ack_spoke is True

    await run(["Mm."])
    assert session.ack_spoke is False  # a listening sound is not an announcement
