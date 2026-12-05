"""Native microphone loop: wake word, clap, Silero VAD, recording and turn end.

Runs in its own thread (``JarvisWebSocketApp._native_voice_loop``) and drives the
app's state directly; ``app`` is the JarvisWebSocketApp instance.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque

from . import music_state
from .realtime_session import semantic_turns_enabled

# Silero VAD speech probabilities (0..1). Start needs confident speech; once
# recording, anything above KEEP counts as still talking.
VAD_START_THRESHOLD = float(os.getenv("JARVIS_VAD_START_THRESHOLD", "0.6"))
VAD_KEEP_THRESHOLD = float(os.getenv("JARVIS_VAD_KEEP_THRESHOLD", "0.35"))
# With semantic turns the server decides the end; this is only a safety net.
SEMANTIC_FALLBACK_SILENCE_SECONDS = float(os.getenv("JARVIS_FALLBACK_SILENCE_SECONDS", "1.5"))

# Barge-in: while JARVIS talks, the mic keeps listening; speech that passes speaker
# verification (the owner, not JARVIS's own echo, which scores ~0) interrupts it.
BARGE_IN_ENABLED = os.getenv("JARVIS_BARGE_IN", "true").lower() != "false"
BARGE_IN_WINDOW_FRAMES = 19  # ~1.5 s of 80 ms frames verified at once
BARGE_IN_MIN_FRAMES = 10  # need ~0.8 s of audio before judging
BARGE_IN_SPEECH_FRAMES = 4  # ~320 ms of confident speech first
BARGE_IN_CHECK_EVERY = 0.3  # seconds between verifications (~17 ms each)


MIC_ERRORS_BEFORE_REOPEN = 3
MIC_DEVICE_CHECK_SECONDS = 2.0


def default_input_device_id() -> int | None:
    """macOS id of the current default microphone (changes when AirPods or a headset
    connect). Read straight from CoreAudio: PortAudio only notices after a full restart.
    None anywhere it cannot be read, which simply disables the device-change check."""
    try:
        import ctypes

        core_audio = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")

        class _Address(ctypes.Structure):
            _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("element", ctypes.c_uint32)]

        def fourcc(code: str) -> int:
            return int.from_bytes(code.encode(), "big")

        address = _Address(fourcc("dIn "), fourcc("glob"), 0)  # default input, global scope
        device = ctypes.c_uint32(0)
        size = ctypes.c_uint32(ctypes.sizeof(device))
        error = core_audio.AudioObjectGetPropertyData(
            1, ctypes.byref(address), 0, None, ctypes.byref(size), ctypes.byref(device)
        )
        return device.value if error == 0 and device.value else None
    except Exception:
        return None


class Microphone:
    """16 kHz mono input that survives read errors and follows the default device."""

    def __init__(self, pyaudio_module, chunk_size: int, device_id=default_input_device_id):
        self._pyaudio = pyaudio_module
        self._chunk_size = chunk_size
        self._device_id = device_id
        self._p = None
        self._stream = None
        self._errors = 0
        self._opened_device = None
        self._last_check = 0.0
        self.name = ""

    def open(self) -> None:
        self.close()
        self._p = self._pyaudio.PyAudio()
        self._stream = self._p.open(
            format=self._pyaudio.paInt16, channels=1, rate=16000, input=True,
            frames_per_buffer=self._chunk_size,
        )
        self._opened_device = self._device_id()
        self._errors = 0
        try:
            self.name = self._p.get_default_input_device_info().get("name", "?")
        except Exception:
            self.name = "?"
        print(f"🎙️ [VOICE] Microphone: {self.name} (16kHz mono)", flush=True)

    def close(self) -> None:
        for closer in (
            lambda: self._stream.stop_stream(), lambda: self._stream.close(), lambda: self._p.terminate(),
        ):
            try:
                closer()
            except Exception:
                pass
        self._stream = self._p = None

    def _reopen(self, why: str) -> bool:
        print(f"🎙️ [VOICE] Reopening microphone: {why}", flush=True)
        try:
            self.open()
            return True
        except Exception as e:
            print(f"⚠️  [VOICE] Microphone reopen failed: {e}", flush=True)
            time.sleep(1.0)  # e.g. no input device at all; try again on the next read
            return False

    def follow_default_device(self) -> None:
        """Call only while idle (reopening drops a few frames): switch to a new default mic."""
        now = time.time()
        if now - self._last_check < MIC_DEVICE_CHECK_SECONDS:
            return
        self._last_check = now
        current = self._device_id()
        if current is not None and current != self._opened_device:
            self._reopen("default input device changed")

    def read(self) -> bytes | None:
        """One frame, or None if the mic failed (it is reopened after a few failures)."""
        if self._stream is None and not self._reopen("no open stream"):
            return None
        try:
            data = self._stream.read(self._chunk_size, exception_on_overflow=False)
            self._errors = 0
            return data
        except Exception as e:
            self._errors += 1
            print(f"⚠️  [VOICE] Mic read error: {e}", flush=True)
            if self._errors >= MIC_ERRORS_BEFORE_REOPEN:
                self._reopen(f"{self._errors} read errors in a row")
            else:
                time.sleep(0.1)
            return None


def start_recording(app, initial_chunks, semantic_turns: bool) -> None:
    """Arm a recording seeded with audio already captured (pre-roll / barge-in window)."""
    app._native_voice_armed = True
    app._native_voice_last_activity = time.time()
    app._native_recording_started_at = time.time()
    app._native_recording_has_speech = True
    app._recording_audio_buffer = list(initial_chunks)
    app._audio_chunk_count = len(app._recording_audio_buffer)
    app._total_audio_sent = sum(len(chunk) for chunk in app._recording_audio_buffer)
    app._server_turn_ended.clear()
    app._live_streamed_turn = semantic_turns and app.session is not None
    if app._live_streamed_turn:
        app.session.on_turn_end = app._on_server_turn_end
        asyncio.run_coroutine_threadsafe(
            app.session.send_event({"type": "input_audio_buffer.clear"}),
            app.event_loop,
        )
        app.session._input_buffer_committed = False
        for chunk in app._recording_audio_buffer:
            app._stream_live_audio(chunk)
    app._set_voice_status("connected", "Listening — speak your command")
    if app.bridge:
        app.bridge.set_recording_state(True)


def owner_is_speaking(verifier, frames) -> bool:
    """Speaker verification on the recent window: True only for the enrolled voice."""
    if verifier is None or len(frames) < BARGE_IN_MIN_FRAMES:
        return False
    result = verifier.verify_audio(b"".join(frames))
    return bool(result.active and result.allowed)


def is_music_playing(force_refresh: bool = False) -> bool:
    return music_state.is_music_playing(force_refresh=force_refresh)


def run_native_voice_loop(app) -> None:
    try:
        import numpy as np
        import pyaudio
        from openwakeword.model import Model
    except Exception as e:
        print(f"⚠️  [VOICE] Native wake-word listener unavailable: {e}", flush=True)
        app._set_voice_status("error", "Native wake word unavailable")
        return

    voice_settings = app._voice_settings()
    activation_threshold = max(0.2, min(0.8, 1.0 - float(voice_settings.get("sensitivity", 0.5))))
    wake_word = str(voice_settings.get("wakeWord") or "Hey JARVIS")

    print(
        f"🎙️ [VOICE] Starting native wake-word listener | wakeWord={wake_word} threshold={activation_threshold:.2f}",
        flush=True,
    )

    try:
        from openwakeword.utils import download_models

        print("🎙️ [VOICE] Ensuring wake-word models are available...", flush=True)
        download_models()

        wake_model = Model(inference_framework="onnx")
        model_names = list(wake_model.models.keys())
        print(f"🧠 [VOICE] openWakeWord models loaded: {', '.join(model_names)}", flush=True)

        from openwakeword.vad import VAD

        vad = VAD()
        semantic_turns = semantic_turns_enabled()
        verifier = app._get_speaker_verifier()
        barge_in = BARGE_IN_ENABLED and verifier is not None and verifier.profile_path.exists()
        barge_frames: deque = deque(maxlen=BARGE_IN_WINDOW_FRAMES)
        barge_streak = 0
        last_barge_check = 0.0
        print(f"✋ [VOICE] Barge-in {'on' if barge_in else 'off (needs JARVIS_BARGE_IN and an enrolled speaker profile)'}", flush=True)
        print(
            f"🧠 [VOICE] Silero VAD loaded | semantic_turns={semantic_turns} "
            f"start={VAD_START_THRESHOLD} keep={VAD_KEEP_THRESHOLD}",
            flush=True,
        )
    except Exception as e:
        print(f"⚠️  [VOICE] Failed to load openWakeWord model: {e}", flush=True)
        app._set_voice_status("error", "Wake word model unavailable")
        return

    chunk_size = 1280  # 80 ms @ 16 kHz
    mic = Microphone(pyaudio, chunk_size)
    min_recording_duration = 0.65
    listen_window_seconds = 300.0  # 5 minutes follow-up window
    speech_frames_required = 2  # ~160 ms of confident speech

    try:
        mic.open()
    except Exception as e:
        print(f"⚠️  [VOICE] No microphone available: {e}", flush=True)
        app._set_voice_status("error", "Microphone unavailable")
        mic.close()
        return

    app._set_voice_status("connected", f'Wake word armed — say "{wake_word}"')
    app._native_voice_started_at = time.time()

    try:
        while not app._native_voice_stop.is_set():
            now = time.time()
            music_playing = is_music_playing()
            shared_music_override_active = music_state.voice_followup_override_active()
            music_override_active = now < app._native_music_override_until
            music_blocks_passive = music_playing and not (music_override_active or shared_music_override_active)

            if app._activation_sequence_running:
                app._send_voice_debug(
                    status="activation_sequence",
                    armed=app._native_voice_armed,
                    music_playing=music_playing,
                    allow_passive_followup=False,
                    skip_reason="Activation sequence running",
                )
                time.sleep(0.05)
                continue

            # Already recording a barge-in: late audio from the cancelled reply must not abort it.
            barge_recording = barge_in and app._native_voice_armed
            if app.bridge and app.bridge.is_speaking and barge_in and not barge_recording:
                # Keep listening while JARVIS talks: interrupt only for the owner's voice.
                raw_audio = mic.read()
                if raw_audio is None:
                    continue
                barge_frames.append(raw_audio)
                barge_prob = float(vad.predict(np.frombuffer(raw_audio, dtype=np.int16), frame_size=640))
                barge_streak = app._update_speech_streak(barge_streak, barge_prob)
                if (
                    barge_streak >= BARGE_IN_SPEECH_FRAMES
                    and time.time() - last_barge_check >= BARGE_IN_CHECK_EVERY
                ):
                    last_barge_check = time.time()
                    if owner_is_speaking(verifier, barge_frames):
                        print("✋ [VOICE] Barge-in: you spoke over JARVIS — stopping and listening", flush=True)
                        app._barge_in()
                        start_recording(app, list(barge_frames), semantic_turns)
                        barge_frames.clear()
                        barge_streak = 0
                continue

            if app.bridge and app.bridge.is_speaking and not barge_recording:
                app._trace_native_voice_skip("JARVIS is speaking")
                app._send_voice_debug(
                    status="muted_by_speaking",
                    armed=app._native_voice_armed,
                    music_playing=music_playing,
                    allow_passive_followup=False,
                    skip_reason="JARVIS is speaking",
                )
                if app._native_voice_armed:
                    print("🔇 [VOICE] JARVIS speaking — aborting recording", flush=True)
                    app._recording_audio_buffer = []
                    app._audio_chunk_count = 0
                    app._total_audio_sent = 0
                    app.bridge.set_recording_state(False)
                    app._native_voice_armed = False
                time.sleep(0.05)
                continue

            if music_blocks_passive:
                app._trace_native_voice_skip("Music is playing")
                app._send_voice_debug(
                    status="music_blocked",
                    armed=app._native_voice_armed,
                    music_playing=music_playing,
                    allow_passive_followup=False,
                    skip_reason="Music is playing",
                )
                if app._native_voice_armed:
                    print("🔇 [VOICE] Music is playing — aborting recording", flush=True)
                    app._recording_audio_buffer = []
                    app._audio_chunk_count = 0
                    app._total_audio_sent = 0
                    if app.bridge:
                        app.bridge.set_recording_state(False)
                    app._native_voice_armed = False

            if time.time() < app._native_mic_resume_at:
                remaining = app._native_mic_resume_at - time.time()
                app._trace_native_voice_skip(f"Mic resume delay active ({remaining:.2f}s left)")
                app._send_voice_debug(
                    status="mic_resume_delay",
                    armed=app._native_voice_armed,
                    music_playing=music_playing,
                    allow_passive_followup=False,
                    skip_reason="Mic resume delay",
                )
                time.sleep(0.05)
                continue

            if not app._native_voice_armed:
                mic.follow_default_device()  # AirPods / headset connected or removed
            raw_audio = mic.read()
            if raw_audio is None:
                continue

            app._native_voice_frame_count += 1

            try:
                audio = np.frombuffer(raw_audio, dtype=np.int16)
                if audio.size == 0:
                    continue

                in_listening_window = time.time() < app._native_listening_window_until
                allow_passive_followup = in_listening_window and not music_blocks_passive
                app._trace_native_voice_heartbeat(
                    armed=app._native_voice_armed,
                    music_playing=music_playing,
                    allow_passive_followup=allow_passive_followup,
                )

                if time.time() < app._native_voice_cooldown_until and not allow_passive_followup:
                    remaining = app._native_voice_cooldown_until - time.time()
                    app._trace_native_voice_skip(f"Commit cooldown active ({remaining:.2f}s left)")
                    app._send_voice_debug(
                        status="cooldown",
                        armed=app._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=allow_passive_followup,
                        skip_reason="Commit cooldown",
                    )
                    continue

                seconds_since_output = time.time() - app._jarvis_last_output_at
                if seconds_since_output < 1.0:
                    app._trace_native_voice_skip(f"Waiting after assistant output ({1.0 - seconds_since_output:.2f}s left)")
                    app._send_voice_debug(
                        status="post_assistant_output",
                        armed=app._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=allow_passive_followup,
                        skip_reason="Waiting after assistant output",
                    )
                    continue

                if not app._native_voice_armed:
                    if allow_passive_followup:
                        app._trace_native_voice_skip("Passive follow-up listening")
                        app._send_voice_debug(
                            status="passive_followup",
                            armed=False,
                            music_playing=music_playing,
                            allow_passive_followup=True,
                            skip_reason="Passive follow-up listening",
                        )
                    else:
                        app._trace_native_voice_skip("Waiting for wake word")
                        app._send_voice_debug(
                            status="waiting_for_wake_word",
                            armed=False,
                            music_playing=music_playing,
                            allow_passive_followup=False,
                            skip_reason="Waiting for wake word",
                        )

                frame_energy = float(np.mean(np.abs(audio.astype(np.float32))) / 32768.0)
                # Silero only runs while it matters; wake-word mode uses openWakeWord.
                speech_prob = (
                    float(vad.predict(audio, frame_size=640))
                    if (app._native_voice_armed or allow_passive_followup)
                    else 0.0
                )
                is_speech_frame = speech_prob >= VAD_KEEP_THRESHOLD

                if not app._native_voice_armed and not allow_passive_followup:
                    if app._detect_clap_trigger(frame_energy):
                        print("👏 [VOICE] Clap detected — activating assistant", flush=True)
                        app._send_voice_debug(
                            status="clap_detected",
                            armed=False,
                            music_playing=music_playing,
                            allow_passive_followup=False,
                            skip_reason="Clap trigger detected",
                        )
                        if music_playing:
                            app._native_music_override_until = time.time() + 8.0
                        app._trigger_activation_sequence("clap")
                        app._native_last_frame_energy = frame_energy
                        continue

                    try:
                        wake_model.predict(audio)
                    except Exception as e:
                        print(f"⚠️  [VOICE] Wake prediction failed: {e}", flush=True)
                        app._native_last_frame_energy = frame_energy
                        time.sleep(0.1)
                        continue

                    wake_scores: list[tuple[str, float]] = []
                    for model_name, prediction_buffer in wake_model.prediction_buffer.items():
                        if "jarvis" not in model_name.lower():
                            continue
                        try:
                            scores = list(prediction_buffer)
                            curr_score = float(scores[-1]) if scores else 0.0
                            wake_scores.append((model_name, curr_score))
                        except Exception:
                            continue

                    # Read every pass (cached by file mtime): a new sensitivity applies at once.
                    activation_threshold = max(
                        0.2, min(0.8, 1.0 - float(app._voice_settings().get("sensitivity", 0.5)))
                    )
                    best_model, best_score = max(wake_scores, key=lambda item: item[1], default=("", 0.0))
                    if best_model and best_score >= activation_threshold:
                        print(f"🟢 [VOICE] Wake word detected: {best_model}={best_score:.2f} — activating assistant", flush=True)
                        app._send_voice_debug(
                            status="wake_word_detected",
                            armed=False,
                            music_playing=music_playing,
                            allow_passive_followup=False,
                            skip_reason="Wake word trigger detected",
                        )
                        if music_playing:
                            app._native_music_override_until = time.time() + 8.0
                            print("🔓 [VOICE] Wake word heard during music — enabling temporary mic override", flush=True)
                        app._trigger_activation_sequence("wake_word")
                        app._native_last_frame_energy = frame_energy
                        continue

                    app._native_last_frame_energy = frame_energy
                    continue

                if not app._native_voice_armed and allow_passive_followup:
                    app._native_pre_roll_audio.append(raw_audio)

                    # Background energy is only used by the clap detector now.
                    app._native_background_energy = (
                        app._native_background_energy * 0.995
                    ) + (frame_energy * 0.005)
                    app._native_speech_streak = app._update_speech_streak(
                        app._native_speech_streak, speech_prob
                    )

                    if app._native_speech_streak >= speech_frames_required:
                        start_recording(app, list(app._native_pre_roll_audio), semantic_turns)
                        app._native_pre_roll_audio.clear()
                        print(f"🟡 [VOICE] Speech detected (p={speech_prob:.2f}) — starting native recording", flush=True)

                    continue

                if is_speech_frame:
                    app._native_voice_last_activity = time.time()
                    app._native_recording_has_speech = True
                    app._native_background_energy = (
                        app._native_background_energy * 0.99
                    ) + (frame_energy * 0.01)
                else:
                    app._native_background_energy = (
                        app._native_background_energy * 0.995
                    ) + (frame_energy * 0.005)

                if app.bridge and app.bridge.is_recording:
                    app._on_input_audio(raw_audio)
                    if app._live_streamed_turn:
                        app._stream_live_audio(raw_audio)

                recording_duration = time.time() - app._native_recording_started_at
                silence_timeout = (
                    SEMANTIC_FALLBACK_SILENCE_SECONDS
                    if app._live_streamed_turn
                    else app._native_silence_timeout(recording_duration)
                )
                silence_duration = time.time() - app._native_voice_last_activity
                server_ended = app._live_streamed_turn and app._server_turn_ended.is_set()
                if server_ended:
                    print(f"🧠 [VOICE] Server semantic VAD: turn complete after {recording_duration:.1f}s", flush=True)

                if server_ended or (
                    recording_duration >= min_recording_duration and silence_duration >= silence_timeout
                ):
                    if not app._native_recording_has_speech:
                        print("🛑 [VOICE] Silence detected without confirmed speech — discarding native buffer", flush=True)
                        if app.bridge:
                            app.bridge.set_recording_state(False)
                        app._native_voice_armed = False
                        app._native_voice_cooldown_until = time.time() + 0.5
                        app._native_pre_roll_audio.clear()
                        app._native_speech_streak = 0
                        app._recording_audio_buffer = []
                        continue

                    print(f"🛑 [VOICE] Silence detected (energy={frame_energy:.4f}, silence={silence_duration:.1f}s) — committing native recording", flush=True)
                    if app.bridge:
                        app.bridge.set_recording_state(False)
                    if app._recording_audio_buffer:
                        app._on_commit_audio()
                    app._native_voice_armed = False
                    app._native_voice_cooldown_until = time.time() + 0.5
                    app._native_listening_window_until = time.time() + listen_window_seconds
                    app._native_pre_roll_audio.clear()
                    app._native_speech_streak = 0
                    print("🟡 [VOICE] Listening window extended — next 5 min no wake word needed", flush=True)
                    app._set_voice_status("connected", "Listening window active — speak your command")

                app._native_last_frame_energy = frame_energy

            except Exception as e:
                print(f"⚠️  [VOICE] Native iteration error: {e}", flush=True)
                import traceback
                traceback.print_exc()
                time.sleep(0.2)
                continue

    except Exception as e:
        print(f"💥 [VOICE] Native wake loop crashed: {e}", flush=True)
        app._set_voice_status("error", "Wake word listener crashed")
    finally:
        app._native_voice_armed = False
        mic.close()
        app._set_voice_status("connected", "Voice wake stopped")
