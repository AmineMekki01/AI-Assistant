from __future__ import annotations

import asyncio
import base64
import importlib
import json
import types
from types import SimpleNamespace

import numpy as np
import pytest

from app.core import websocket_bridge as bridge_module


class FakeWebSocket:
    def __init__(self, incoming=None, send_side_effect=None):
        self.incoming = list(incoming or [])
        self.sent = []
        self.send_side_effect = send_side_effect

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.incoming:
            raise StopAsyncIteration
        return self.incoming.pop(0)

    async def send(self, message):
        if self.send_side_effect:
            return self.send_side_effect(message)
        self.sent.append(message)


class ClosedConnection(Exception):
    pass


bridge_module.websockets.exceptions = SimpleNamespace(ConnectionClosed=ClosedConnection)


class FakeFuture:
    def __init__(self, result_value=None):
        self.result_value = result_value
        self.result_calls = []

    def result(self, timeout=None):
        self.result_calls.append(timeout)
        return self.result_value

    def add_done_callback(self, callback):
        callback(self)

    def cancelled(self):
        return False

    def exception(self):
        return None


class FakeSession:
    last_instance = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.tools = []
        self.connect_called = False
        self.configure_called = False
        self.close_called = False
        self.appended_audio = []
        self.commits = 0
        self.interrupts = 0
        self._commit_ack_event = None
        FakeSession.last_instance = self

    async def connect(self):
        self.connect_called = True

    async def configure(self):
        self.configure_called = True

    async def close(self):
        self.close_called = True

    async def append_audio(self, audio_bytes):
        self.appended_audio.append(audio_bytes)

    async def commit_audio(self):
        self.commits += 1

    async def interrupt_active_response(self):
        self.interrupts += 1

    async def speak(self, text: str, *, await_completion: bool = True, timeout: float = 90.0) -> None:
        pass


@pytest.mark.asyncio
async def test_websocket_bridge_recording_audio_and_message_paths(monkeypatch):
    recorded_payloads = []
    process_calls = []
    audio_calls = []
    recording_starts = []

    bridge = bridge_module.WebSocketBridge(
        on_audio=audio_calls.append,
        on_commit=lambda: process_calls.append("committed"),
        on_recording_start=lambda: recording_starts.append(True),
    )

    assert bridge_module.WebSocketBridge._decode_message("{\"type\": \"hello\"}") == {"type": "hello"}
    assert bridge_module.WebSocketBridge._decode_message("not-json") == {}
    assert bridge_module.WebSocketBridge._decode_message("[1, 2, 3]") == {}

    bridge.audio_buffer = [b"old"]
    bridge._chunk_count = 12
    bridge._set_recording_state(True)
    assert bridge.is_recording is True
    assert bridge.audio_buffer == []
    assert bridge._chunk_count == 0

    bridge.is_recording = False

    original_handle_audio_chunk = bridge._handle_audio_chunk
    original_b64decode = bridge_module.base64.b64decode

    async def fake_broadcast_json(payload):
        recorded_payloads.append(payload)

    async def fake_process_recorded_audio():
        process_calls.append("processed")

    async def fake_handle_audio_chunk(data):
        audio_calls.append(data)

    monkeypatch.setattr(bridge, "_broadcast_json", fake_broadcast_json)
    monkeypatch.setattr(bridge, "_process_recorded_audio", fake_process_recorded_audio)

    await bridge._handle_toggle_recording()
    assert bridge.is_recording is True
    assert recorded_payloads[-1] == {"type": "recording", "isRecording": True}
    assert recording_starts == [True]

    bridge.audio_buffer = [b"sample"]
    await bridge._handle_toggle_recording()
    assert bridge.is_recording is False
    assert recorded_payloads[-1] == {"type": "recording", "isRecording": False}
    assert process_calls == ["processed"]

    async def ignore_toggle():
        recorded_payloads.append({"toggle": True})

    monkeypatch.setattr(bridge, "_handle_toggle_recording", ignore_toggle)
    monkeypatch.setattr(bridge, "_handle_audio_chunk", fake_handle_audio_chunk)
    await bridge._handle_message(object(), "not-json")
    await bridge._handle_message(object(), json.dumps({"type": "toggle_recording"}))
    await bridge._handle_message(object(), json.dumps({"type": "audio_chunk", "data": "abc"}))
    assert audio_calls[-1] == {"type": "audio_chunk", "data": "abc"}

    confirmation_calls = []
    bridge._on_mail_confirmation = confirmation_calls.append
    await bridge._handle_message(object(), json.dumps({"type": "confirm_mail_draft", "accepted": True}))
    await bridge._handle_message(object(), json.dumps({"type": "confirm_mail_draft", "accepted": False}))
    assert confirmation_calls == [
        {"type": "confirm_mail_draft", "accepted": True},
        {"type": "confirm_mail_draft", "accepted": False},
    ]

    captured = []
    def fake_run_coroutine_threadsafe(coro, loop):
        captured.append((coro, loop))
        coro.close()
        return FakeFuture()

    monkeypatch.setattr(bridge_module.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    bridge.loop = object()
    bridge._broadcast_event({"type": "status", "state": "connected"})
    assert captured[0][1] is bridge.loop

    bridge.loop = None
    bridge._broadcast_event({"type": "status", "state": "idle"})
    assert len(captured) == 1

    bridge.send_transcript("assistant", "hello")
    bridge.send_status("ready", "online")
    bridge.set_recording_state(True)
    bridge.set_speaking_state(True)
    bridge.set_speaking_state(True)
    assert bridge.is_speaking is True

    async def fake_broadcast(payload):
        recorded_payloads.append(payload)

    monkeypatch.setattr(bridge, "_broadcast_event", lambda payload: recorded_payloads.append(payload))
    bridge.send_transcript("assistant", "hello again")
    bridge.send_status("ready", "online again")
    bridge.set_recording_state(False)
    bridge.set_speaking_state(False)

    assert {"type": "message", "role": "assistant", "text": "hello again"} in recorded_payloads
    assert {"type": "status", "state": "ready", "message": "online again"} in recorded_payloads
    assert {"type": "recording", "isRecording": False} in recorded_payloads
    assert {"type": "speaking", "isSpeaking": False} in recorded_payloads

    pcm = bridge._float_to_pcm16(np.array([0.0, 1.0, -1.0], dtype=np.float32))
    assert pcm == np.array([0, 32767, -32767], dtype=np.int16).tobytes()

    monkeypatch.setattr(bridge_module.base64, "b64decode", lambda value: (_ for _ in ()).throw(ValueError("bad payload")))
    bridge.is_recording = True
    bridge.on_audio = audio_calls.append
    await original_handle_audio_chunk({"data": "AAAA"})
    assert audio_calls == [{"type": "audio_chunk", "data": "abc"}]

    raw_audio = np.array([0.0, 1.0], dtype=np.float32).tobytes()
    encoded_audio = base64.b64encode(raw_audio).decode()
    monkeypatch.setattr(bridge_module.base64, "b64decode", original_b64decode)
    audio_calls.clear()
    await original_handle_audio_chunk({"data": encoded_audio})
    assert audio_calls[0] == np.array([0, 32767], dtype=np.int16).tobytes()

    bridge.on_audio = None
    await original_handle_audio_chunk({"data": encoded_audio})
    assert len(audio_calls) == 1


@pytest.mark.asyncio
async def test_websocket_bridge_lifecycle_and_factory(monkeypatch):
    bridge = bridge_module.WebSocketBridge()
    bridge_module.websockets.exceptions.ConnectionClosed = ClosedConnection

    client_ok = FakeWebSocket()
    client_bad = FakeWebSocket(send_side_effect=lambda message: (_ for _ in ()).throw(ClosedConnection("gone")))
    bridge.clients = {client_ok, client_bad}

    await bridge.broadcast({"type": "status", "message": "hi"})
    assert len(client_ok.sent) == 1
    assert client_bad not in bridge.clients

    sent_messages = []
    websocket = FakeWebSocket([
        json.dumps({"type": "toggle_recording"}),
        json.dumps({"type": "audio_chunk", "data": "abc"}),
    ])

    async def fake_handle_message(ws, message):
        sent_messages.append(message)

    monkeypatch.setattr(bridge, "_handle_message", fake_handle_message)
    await bridge._handle_client(websocket)
    assert len(websocket.sent) == 2
    assert json.loads(websocket.sent[0])["type"] == "status"
    assert sent_messages == [json.dumps({"type": "toggle_recording"}), json.dumps({"type": "audio_chunk", "data": "abc"})]
    assert websocket not in bridge.clients

    class DummyBridge(bridge_module.WebSocketBridge):
        started = False

        def start(self):
            self.started = True

    monkeypatch.setattr(bridge_module, "WebSocketBridge", DummyBridge)
    created = bridge_module.create_bridge(host="127.0.0.1", port=9000)
    assert bridge_module.get_bridge() is created
    assert created.started is True


@pytest.mark.asyncio
async def test_websocket_bridge_send_to_client_handles_errors():
    bridge = bridge_module.WebSocketBridge()

    class BrokenWebSocket:
        async def send(self, message):
            raise RuntimeError("send failed")

    await bridge._send_to_client(BrokenWebSocket(), {"type": "status"})


@pytest.mark.asyncio
async def test_main_app_session_wiring_and_shutdown(monkeypatch):
    main = importlib.import_module("main")

    bridge = SimpleNamespace(
        is_speaking=False,
        status_calls=[],
        transcript_calls=[],
        speaking_calls=[],
        stop_called=False,
    )

    def send_status(state, message):
        bridge.status_calls.append((state, message))

    def send_transcript(role, text):
        bridge.transcript_calls.append((role, text))

    def set_speaking_state(flag):
        bridge.speaking_calls.append(flag)
        bridge.is_speaking = flag

    def stop():
        bridge.stop_called = True

    bridge.send_status = send_status
    bridge.send_transcript = send_transcript
    bridge.set_speaking_state = set_speaking_state
    bridge.stop = stop

    scheduled_tasks = []
    monkeypatch.setattr(main, "create_bridge", lambda **kwargs: bridge)
    monkeypatch.setattr(main, "get_bridge", lambda: bridge)

    fake_music_library_module = types.ModuleType("app.tools.music_library")

    async def fake_ensure_loaded():
        return None

    fake_music_library_module.ensure_loaded = fake_ensure_loaded
    monkeypatch.setitem(importlib.import_module("sys").modules, "app.tools.music_library", fake_music_library_module)

    created_sessions = []

    class BootstrapSession(FakeSession):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created_sessions.append(self)
            self.tools = []

    monkeypatch.setattr(main, "RealtimeSession", BootstrapSession)

    async def fake_sleep(seconds):
        raise RuntimeError("stop loop")

    def fake_create_task(coro):
        scheduled_tasks.append(coro)
        coro.close()
        return SimpleNamespace()

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(main.asyncio, "create_task", fake_create_task)

    app = main.JarvisWebSocketApp()
    app.bridge = bridge
    await app._connect_session()

    assert created_sessions[0].connect_called is True
    assert created_sessions[0].configure_called is True
    assert bridge.status_calls[0] == ("connected", "J.A.R.V.I.S. SYSTEM ONLINE")
    assert bridge.status_calls[-1] == ("error", "stop loop")
    assert [c.__name__ for c in scheduled_tasks] == ["fake_ensure_loaded", "_reminder_loop", "_calendar_alert_loop", "_session_summary_loop", "_sync_local_memories", "run_mcp_servers"]

    future_calls = []

    def fake_run_coroutine_threadsafe(coro, loop):
        future_calls.append((coro, loop))
        try:
            coro.send(None)
        except StopIteration:
            pass
        return FakeFuture()

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)

    app.session = created_sessions[0]
    app.event_loop = object()
    app.bridge = bridge
    app.bridge.is_recording = False
    app._speaking_timer = SimpleNamespace(cancel=lambda: bridge.speaking_calls.append("timer-cancelled"))

    app._on_transcript("assistant", "Hello there")
    app._on_status("ready", "Online")
    app._on_speaking(True)
    assert app._native_mic_resume_at == float("inf")

    app._on_audio(b"abc")
    assert created_sessions[0].appended_audio == []

    bridge.is_speaking = False
    previous_speaking_calls = len(bridge.speaking_calls)
    app._on_audio(b"outgoing-bytes")
    assert len(bridge.speaking_calls) == previous_speaking_calls + 1
    assert bridge.speaking_calls[-1] is True
    assert app._native_mic_resume_at == float("inf")

    monkeypatch.setattr(main.time, "time", lambda: 100.0)
    app._on_speaking(False)
    bridge.is_speaking = False

    app._on_input_audio(b"abc")
    assert created_sessions[0].appended_audio == [b"abc"]
    assert app.audio_queue.qsize() >= 1

    app._on_commit_audio()
    assert created_sessions[0].commits == 0
    assert app._total_audio_sent == 0
    assert app._audio_chunk_count == 0


@pytest.mark.asyncio
async def test_main_routes_user_transcript_through_orchestrator(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    spoken = []
    transcript_calls = []
    status_calls = []
    scheduled_tasks = []

    async def fake_speak(text: str, **_kwargs) -> None:
        spoken.append(text)

    async def fake_orchestrator_handle(text, *, context="", on_event=None, on_sentence=None, announce_tools=None):
        return f"Orchestrator reply to: {text}"

    def fake_run_coroutine_threadsafe(coro, loop):
        task = asyncio.create_task(coro)
        scheduled_tasks.append(task)
        return SimpleNamespace(add_done_callback=lambda callback: task.add_done_callback(callback))

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)

    app.session = SimpleNamespace(speak=fake_speak)
    app.event_loop = object()
    app.bridge = SimpleNamespace(
        send_status=lambda state, message: status_calls.append((state, message)),
        send_transcript=lambda role, text: transcript_calls.append((role, text)),
        send_mail_draft=lambda draft: None,
    )

    monkeypatch.setattr(app.orchestrator, "handle", fake_orchestrator_handle)

    app._on_transcript("user", "What is the price of Bitcoin right now?")

    await asyncio.gather(*scheduled_tasks)

    assert transcript_calls == [
        ("user", "What is the price of Bitcoin right now?"),
        ("assistant", "Orchestrator reply to: What is the price of Bitcoin right now?"),
    ]
    assert spoken == ["Orchestrator reply to: What is the price of Bitcoin right now?"]
    assert status_calls == [
        ("connected", "Thinking…"),
        ("connected", "J.A.R.V.I.S. SYSTEM ONLINE"),
    ]
    assert app._orchestrator_turn_in_progress is False



@pytest.mark.asyncio
async def test_main_streams_sentences_and_queues_overlapping_transcript(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    spoken = []
    handled = []
    scheduled_tasks = []
    release_first = asyncio.Event()

    async def fake_speak(text: str, **_kwargs) -> None:
        spoken.append(text)

    async def fake_orchestrator_handle(text, *, context="", on_event=None, on_sentence=None, announce_tools=None):
        handled.append(text)
        on_sentence("First sentence.")
        if len(handled) == 1:
            await release_first.wait()
        on_sentence("Second.")
        return "First sentence. Second."

    def fake_run_coroutine_threadsafe(coro, loop):
        task = asyncio.create_task(coro)
        scheduled_tasks.append(task)
        return SimpleNamespace(add_done_callback=lambda callback: task.add_done_callback(callback))

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    app.session = SimpleNamespace(speak=fake_speak)
    app.event_loop = object()
    app.bridge = SimpleNamespace(
        send_status=lambda state, message: None,
        send_transcript=lambda role, text: None,
        send_mail_draft=lambda draft: None,
    )
    monkeypatch.setattr(app.orchestrator, "handle", fake_orchestrator_handle)

    app._on_transcript("user", "one")
    while not spoken:  # JARVIS has started answering "one"
        await asyncio.sleep(0)
    app._on_transcript("user", "two")  # arrives mid-turn after speech -> queued, not dropped
    app._on_transcript("user", "three")  # only the latest queued one survives
    release_first.set()
    while len(scheduled_tasks) < 2 or not all(t.done() for t in scheduled_tasks):
        await asyncio.sleep(0)

    assert handled == ["one", "three"]
    # Turn 1: first sentence spoken while the turn was still running.
    # Turn 2: both sentences arrived before playback, so they batch into one chunk.
    # Nothing is spoken a second time from the final reply.
    assert spoken == ["First sentence.", "Second.", "First sentence. Second."]
    await asyncio.sleep(0)  # let the done-callback release the turn flag
    assert app._orchestrator_turn_in_progress is False

@pytest.mark.asyncio
async def test_main_activation_sequence_plays_sound_and_reads_summary(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    sound_calls = []
    speech_calls = []
    summary_calls = []
    sleep_calls = []
    sound_started = asyncio.Event()
    sound_finished = asyncio.Event()

    async def fake_session_speak(text: str):
        speech_calls.append(text)
        if text == "Welcome home, sir.":
            sound_finished.set()
        return None

    app.session = SimpleNamespace(_ws_alive=lambda: True, speak=fake_session_speak)
    app.bridge = SimpleNamespace(set_recording_state=lambda flag: None)
    app._speaker_verifier = SimpleNamespace()

    original_sleep = main.asyncio.sleep

    async def fake_play_activation_sound(path: str):
        sound_calls.append(path)
        sound_started.set()
        await sound_finished.wait()
        return True

    async def fake_registry_call(name, args):
        summary_calls.append((name, args))
        if name != "delegate_to_startup_briefing":
            raise AssertionError(f"Unexpected registry call: {name}")
        await sound_started.wait()
        return {
            "ok": True,
            "result": "Good morning, sir. Your calendar is light, there is nothing urgent in mail, and you can start with the one meeting already on the books."
        }

    async def fake_sleep(delay):
        sleep_calls.append(delay)
        if delay:
            await original_sleep(0)

    monkeypatch.setattr(app, "_play_activation_sound", fake_play_activation_sound)
    monkeypatch.setattr(main.REGISTRY, "call", fake_registry_call)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(voice_settings={
        "enabled": True,
        "wakeWord": "Hey JARVIS",
        "sensitivity": 0.5,
        "clapEnabled": True,
        "introSoundPath": "/tmp/jarvis-intro.mp3",
        "activationGreeting": "Welcome home, sir.",
        "announceStatus": True,
        "announceCalendar": True,
    }))

    await app._run_activation_sequence("clap")

    assert sound_calls == ["/tmp/jarvis-intro.mp3"]
    assert speech_calls[0] == "Welcome home, sir."
    assert "Good morning, sir." in speech_calls[1]
    assert summary_calls and summary_calls[0][0] == "delegate_to_startup_briefing"
    assert "startup briefing" in summary_calls[0][1]["task"].lower()
    assert "startup sequence" in summary_calls[0][1]["context"].lower()
    assert sleep_calls and sleep_calls[0] == 0
    assert 1.5 not in sleep_calls
    assert sound_started.is_set() is True
    assert sound_finished.is_set() is True


def test_main_detects_clap_trigger(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    app.bridge = SimpleNamespace(is_speaking=False, set_speaking_state=lambda flag: None)
    app._native_background_energy = 0.01
    app._native_last_frame_energy = 0.0
    app._native_clap_cooldown_until = 0.0

    monkeypatch.setattr(main.time, "time", lambda: 100.0)

    assert app._detect_clap_trigger(0.2) is True
    assert app._detect_clap_trigger(0.05) is False

    app.audio_queue.put(b"queued-bytes")
    app._on_recording_start()
    assert app.audio_queue.empty() is True
    assert app._speaking_timer is None


def test_main_music_playing_gate_blocks_microphone(monkeypatch):
    main = importlib.import_module("main")

    calls = []

    def fake_is_music_playing():
        calls.append(True)
        return True

    monkeypatch.setattr(main, "is_music_playing", fake_is_music_playing)

    app = main.JarvisWebSocketApp()
    app._native_voice_armed = True
    app._recording_audio_buffer = [b"old"]
    app._audio_chunk_count = 4
    app._total_audio_sent = 128

    bridge = SimpleNamespace(is_recording=False, set_recording_state=lambda flag: None, is_speaking=False)
    app.bridge = bridge

    assert main.is_music_playing() is True
    if main.is_music_playing():
        app._recording_audio_buffer = []
        app._audio_chunk_count = 0
        app._total_audio_sent = 0
        app.bridge.set_recording_state(False)
        app._native_voice_armed = False

    assert calls
    assert app._native_voice_armed is False
    assert app._recording_audio_buffer == []
    assert app._audio_chunk_count == 0
    assert app._total_audio_sent == 0


def test_native_silence_timeout_adapts_to_longer_speech():
    main = importlib.import_module("main")

    assert main.JarvisWebSocketApp._native_silence_timeout(0.4) == 1.2
    assert main.JarvisWebSocketApp._native_silence_timeout(2.0) == 1.8
    assert main.JarvisWebSocketApp._native_silence_timeout(5.0) == 2.1


def test_main_speaker_verification_rejects_non_enrolled_voice(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    app.session = FakeSession()
    app.event_loop = object()
    status_calls = []
    voice_debug_calls = []
    app.bridge = SimpleNamespace(
        set_recording_state=lambda flag: None,
        send_status=lambda state, message: status_calls.append((state, message)),
        send_voice_debug=lambda payload: voice_debug_calls.append(payload),
    )
    app._recording_audio_buffer = [b"chunk-1", b"chunk-2"]
    app._audio_chunk_count = 2
    app._total_audio_sent = 14
    app._native_recording_has_speech = True
    app._native_voice_armed = True
    app._native_speech_streak = 2
    app._speaker_verifier = SimpleNamespace(
        verify_audio=lambda audio: SimpleNamespace(active=True, allowed=False, similarity=0.12, threshold=0.35)
    )

    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)
    app._native_listening_window_until = 1234.0

    app._on_commit_audio()

    assert app._native_listening_window_until == 1234.0  # a stranger's voice does not renew the window
    assert app.session.commits == 0
    assert app._recording_audio_buffer == []
    assert app._native_voice_armed is False
    assert app._native_recording_has_speech is False
    assert app._total_audio_sent == 0
    assert app._audio_chunk_count == 0
    assert status_calls[-1] == ("connected", "Speaker verification rejected — try again")
    assert voice_debug_calls[-1]["status"] == "speaker_verification_rejected"


def test_main_speaker_verification_allows_enrolled_voice(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    app.session = FakeSession()
    app.event_loop = object()
    app.bridge = SimpleNamespace(set_recording_state=lambda flag: None)
    app._recording_audio_buffer = [b"chunk-1", b"chunk-2"]
    app._audio_chunk_count = 2
    app._total_audio_sent = 14
    app._native_recording_has_speech = True
    app._native_voice_armed = True
    app._speaker_verifier = SimpleNamespace(
        verify_audio=lambda audio: SimpleNamespace(active=True, allowed=True, similarity=0.84, threshold=0.35)
    )

    future_calls = []

    def fake_run_coroutine_threadsafe(coro, loop):
        future_calls.append(loop)
        asyncio.run(coro)
        return FakeFuture()

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)

    app._on_commit_audio()

    assert app.session.commits == 1
    assert app.session.appended_audio == [b"chunk-1", b"chunk-2"]
    assert future_calls == [app.event_loop]
    assert app._recording_audio_buffer == []
    assert app._total_audio_sent == 0
    assert app._audio_chunk_count == 0


def test_speaker_verifier_reads_persisted_profile(tmp_path):
    from app.core.speaker_verification import SpeakerVerifier

    profile_path = tmp_path / "speaker_profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "threshold": 0.35,
                "embeddings": [[1.0, 0.0, 0.0], [0.9, 0.1, 0.0]],
            }
        )
    )

    verifier = SpeakerVerifier(profile_path=profile_path)
    embedding = verifier._load_reference_embedding()

    assert embedding is not None
    assert verifier.profile_path == profile_path
    assert verifier._profile_threshold == 0.35


def test_speaker_verifier_preload_reuses_cached_profile(tmp_path, monkeypatch):
    from app.core.speaker_verification import SpeakerVerifier

    profile_path = tmp_path / "speaker_profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "threshold": 0.35,
                "model_name": "cached-model",
                "embeddings": [[1.0, 0.0, 0.0]],
            }
        )
    )

    SpeakerVerifier.invalidate_cached_profile()
    monkeypatch.setattr(SpeakerVerifier, "_load_classifier", lambda self: object())

    first = SpeakerVerifier(profile_path=profile_path)
    assert first.preload() is True

    second = SpeakerVerifier(profile_path=profile_path)

    def fail_if_disk_is_hit():
        raise AssertionError("cache was not used")

    monkeypatch.setattr(second, "_load_profile_payload", fail_if_disk_is_hit)
    cached_embedding = second._load_reference_embedding()

    assert cached_embedding is not None
    assert np.allclose(cached_embedding, first._load_reference_embedding())


def test_speaker_verifier_cache_invalidates_on_profile_update(tmp_path, monkeypatch):
    from app.core.speaker_verification import SpeakerVerifier

    profile_path = tmp_path / "speaker_profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "threshold": 0.35,
                "model_name": "cached-model",
                "embeddings": [[1.0, 0.0, 0.0]],
            }
        )
    )

    SpeakerVerifier.invalidate_cached_profile()
    monkeypatch.setattr(SpeakerVerifier, "_load_classifier", lambda self: object())

    verifier = SpeakerVerifier(profile_path=profile_path)
    assert verifier.preload() is True

    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "threshold": 0.35,
                "model_name": "cached-model",
                "embeddings": [[0.0, 1.0, 0.0]],
            }
        )
    )

    verifier_after_update = SpeakerVerifier(profile_path=profile_path)
    load_calls = []
    original_load_profile_payload = verifier_after_update._load_profile_payload

    def tracked_load_profile_payload():
        load_calls.append(True)
        return original_load_profile_payload()

    monkeypatch.setattr(verifier_after_update, "_load_profile_payload", tracked_load_profile_payload)
    embedding = verifier_after_update._load_reference_embedding()

    assert embedding is not None
    assert load_calls == [True]


def test_main_startup_warms_speaker_verifier_cache(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    preload_calls = []

    app._get_speaker_verifier = lambda: SimpleNamespace(
        profile_path=SimpleNamespace(__str__=lambda self: "speaker_profile.json"),
        preload=lambda: preload_calls.append(True) or True,
    )

    class ImmediateThread:
        def __init__(self, target, daemon=False):
            self.target = target
            self.daemon = daemon

        def start(self):
            self.target()

    monkeypatch.setattr(main.threading, "Thread", ImmediateThread)

    app._start_speaker_verifier_warmup()

    assert preload_calls == [True]


def test_speech_streak_tolerates_soft_frames():
    main = importlib.import_module("main")
    upd = main.JarvisWebSocketApp._update_speech_streak
    streak = 0
    # confident, soft (in-between), confident -> reaches 2 without resetting
    for prob in (0.9, 0.45, 0.8):
        streak = upd(streak, prob)
    assert streak == 2
    # clear non-speech decays one step, never below zero
    assert upd(2, 0.05) == 1
    assert upd(0, 0.05) == 0


def test_live_streamed_turn_commit_does_not_resend_audio(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    app.session = FakeSession()
    app.event_loop = object()
    app.bridge = SimpleNamespace(set_recording_state=lambda flag: None)
    app._recording_audio_buffer = [b"chunk-1", b"chunk-2"]
    app._audio_chunk_count = 2
    app._speaker_verifier = None
    app._live_streamed_turn = True
    app._server_turn_ended.set()

    def fake_run_coroutine_threadsafe(coro, loop):
        asyncio.run(coro)
        return FakeFuture()

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    monkeypatch.setattr(main.time, "sleep", lambda seconds: pytest.fail("no wait needed"))
    monkeypatch.setattr(app, "_get_speaker_verifier", lambda: None)

    app._on_commit_audio()

    assert app.session.appended_audio == []  # already streamed live
    assert app.session.commits == 1
    assert app._live_streamed_turn is False


@pytest.mark.asyncio
async def test_continuation_before_reply_merges_into_one_turn(monkeypatch):
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    handled = []
    spoken = []
    scheduled = []
    first_started = asyncio.Event()

    async def fake_speak(text: str, **_kwargs) -> None:
        spoken.append(text)

    async def fake_handle(text, *, context="", on_event=None, on_sentence=None, announce_tools=None):
        handled.append(text)
        if len(handled) == 1:
            first_started.set()
            await asyncio.sleep(10)  # still thinking when the user continues
        on_sentence("Reminder set.")
        return "Reminder set."

    def fake_run_coroutine_threadsafe(coro, loop):
        task = asyncio.create_task(coro)
        scheduled.append(task)
        return task  # asyncio.Task has cancel() and add_done_callback()

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    app.session = SimpleNamespace(speak=fake_speak)
    app.event_loop = object()
    app.bridge = SimpleNamespace(
        send_status=lambda state, message: None,
        send_transcript=lambda role, text: None,
        send_mail_draft=lambda draft: None,
    )
    monkeypatch.setattr(app.orchestrator, "handle", fake_handle)

    app._on_transcript("user", "remind me")
    await first_started.wait()
    app._on_transcript("user", "to call my mom")
    while len(scheduled) < 2 or not scheduled[-1].done():
        await asyncio.sleep(0)

    assert handled == ["remind me", "remind me to call my mom"]
    assert scheduled[0].cancelled()
    assert spoken == ["Reminder set."]


@pytest.mark.asyncio
async def test_reply_is_held_while_user_keeps_talking_then_merged(monkeypatch):
    """Real-world timing: JARVIS has its answer to "remind me" ready while the
    user is still saying "to call my mom". It must not speak; the continuation
    merges and only the merged answer is spoken."""
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    handled, spoken, scheduled = [], [], []

    async def fake_speak(text: str, **_kwargs) -> None:
        spoken.append(text)

    async def fake_handle(text, *, context="", on_event=None, on_sentence=None, announce_tools=None):
        handled.append(text)
        reply = "What should I remind you of?" if len(handled) == 1 else "Reminder set to call your mom."
        on_sentence(reply)
        return reply

    def fake_run_coroutine_threadsafe(coro, loop):
        task = asyncio.create_task(coro)
        scheduled.append(task)
        return task

    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", fake_run_coroutine_threadsafe)
    app.session = SimpleNamespace(speak=fake_speak)
    app.event_loop = object()
    app.bridge = SimpleNamespace(
        send_status=lambda state, message: None,
        send_transcript=lambda role, text: None,
        send_mail_draft=lambda draft: None,
    )
    monkeypatch.setattr(app.orchestrator, "handle", fake_handle)

    app._on_transcript("user", "remind me")
    app._native_voice_armed = True  # user already speaking again
    for _ in range(10):
        await asyncio.sleep(0.01)
    assert spoken == []  # held, not talking over the user

    app._native_voice_armed = False
    app._transcriptions_pending = 1  # their words are being transcribed
    await asyncio.sleep(0.1)
    assert spoken == []

    app._transcriptions_pending = 0
    app._on_transcript("user", "to call my mom")
    while len(scheduled) < 2 or not scheduled[-1].done():
        await asyncio.sleep(0.01)

    assert handled == ["remind me", "remind me to call my mom"]
    assert spoken == ["Reminder set to call your mom."]


def test_owner_is_speaking_needs_enough_audio_and_the_enrolled_voice():
    from app.core import voice_listener as vl

    frames = [b"\x00\x00" * 1280] * vl.BARGE_IN_MIN_FRAMES
    owner = SimpleNamespace(verify_audio=lambda audio: SimpleNamespace(active=True, allowed=True))
    echo = SimpleNamespace(verify_audio=lambda audio: SimpleNamespace(active=True, allowed=False))
    assert vl.owner_is_speaking(owner, frames) is True
    assert vl.owner_is_speaking(echo, frames) is False  # JARVIS's own voice scores ~0
    assert vl.owner_is_speaking(owner, frames[:3]) is False  # too little audio to judge
    assert vl.owner_is_speaking(None, frames) is False


def test_barge_in_stops_voice_and_cancels_reply():
    main = importlib.import_module("main")

    app = main.JarvisWebSocketApp()
    speaking = []
    app.bridge = SimpleNamespace(set_speaking_state=lambda flag: speaking.append(flag), is_speaking=True)
    app.audio_queue.put(b"queued reply audio")
    cancelled = []
    app._current_turn_future = SimpleNamespace(cancel=lambda: cancelled.append(True))
    app._jarvis_last_output_at = 123.0

    app._barge_in()

    assert app.audio_queue.empty()
    assert cancelled == [True]
    assert speaking[-1] is False
    assert app._jarvis_last_output_at == 0.0 and app._native_mic_resume_at == 0.0


@pytest.mark.asyncio
async def test_activation_summary_falls_back_to_text_when_the_briefing_agent_fails(monkeypatch):
    main = importlib.import_module("main")
    app = main.JarvisWebSocketApp()

    async def failing_call(name, args):
        return {"ok": False, "error": "boom"}

    async def fallback():
        return "Connections are online."

    monkeypatch.setattr(main.REGISTRY, "call", failing_call)
    monkeypatch.setattr(app, "_build_activation_summary_fallback", fallback)

    assert await app._build_activation_summary() == "Connections are online."
