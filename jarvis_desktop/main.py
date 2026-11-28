#!/usr/bin/env python3
"""
JARVIS Desktop - WebSocket Edition
Connects to React frontend via WebSocket
"""

import os
import sys
import asyncio
import threading
import queue
from collections import deque
import re
import time
import importlib.util
import io
import wave
from pathlib import Path
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).parent.resolve()
NATIVE_MIC_RESUME_DELAY_SECONDS = 0.2
# Silero VAD speech probabilities (0..1). Start needs confident speech; once
# recording, anything above KEEP counts as still talking.
VAD_START_THRESHOLD = float(os.getenv("JARVIS_VAD_START_THRESHOLD", "0.6"))
VAD_KEEP_THRESHOLD = float(os.getenv("JARVIS_VAD_KEEP_THRESHOLD", "0.35"))
# With semantic turns the server decides the end; this is only a safety net.
SEMANTIC_FALLBACK_SILENCE_SECONDS = 3.0

env_path = SCRIPT_DIR / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)
    print(f"✅ Loaded .env from {env_path}")
else:
    print(f"⚠️  Warning: .env file not found at {env_path}")

sys.path.insert(0, str(SCRIPT_DIR))

from app.core.realtime_session import RealtimeSession, semantic_turns_enabled
from app.core.config import get_settings
from app.core import music_state
from app.core.websocket_bridge import create_bridge, get_bridge
from app.runtime import REGISTRY
from app.runtime.orchestrator import Orchestrator


def is_music_playing(force_refresh: bool = False) -> bool:
    return music_state.is_music_playing(force_refresh=force_refresh)


class JarvisWebSocketApp:
    """JARVIS voice assistant with WebSocket frontend."""
    
    def __init__(self):
        self.session: RealtimeSession = None
        self.event_loop: asyncio.AbstractEventLoop = None
        self.session_thread: threading.Thread = None
        self._native_voice_thread: threading.Thread = None
        self._native_voice_stop = threading.Event()
        self._native_voice_armed = False
        self._commit_in_progress = False
        self._native_voice_last_activity = 0.0
        self._native_recording_started_at = 0.0
        self._native_voice_cooldown_until = 0.0
        self._jarvis_last_output_at = 0.0
        self._native_mic_resume_at = 0.0
        self._native_music_override_until = 0.0
        self._native_listening_window_until = 0.0
        self._native_recording_has_speech = False
        self._native_background_energy = 0.0
        self._native_pre_roll_audio: deque[bytes] = deque(maxlen=6)
        self._native_speech_streak = 0
        self._server_turn_ended = threading.Event()
        self._live_streamed_turn = False
        self._native_voice_last_status = ""
        self._native_voice_last_skip_reason = ""
        self._native_voice_last_heartbeat = 0.0
        self._native_last_frame_energy = 0.0
        self._native_clap_cooldown_until = 0.0
        self._native_voice_frame_count = 0
        self._native_voice_started_at = 0.0
        self._activation_sequence_running = False
        self.pending_mail_draft = None
        self._recording_audio_buffer = []
        self._audio_chunk_count = 0
        self._total_audio_sent = 0
        self._last_user_transcript = ""
        self._last_mail_draft_raw_text = ""
        self._mail_draft_pending = False
        self._pending_voice_texts: queue.Queue[str] = queue.Queue()
        self._speaker_verifier = None

        # The orchestrator is the single reasoning core. Every transcribed user
        # utterance is routed through it; the Realtime model is voice-only.
        self.orchestrator = Orchestrator()
        self._orchestrator_turn_in_progress = False
        self._pending_orchestrator_text: str | None = None
        self._current_turn_text = ""
        self._current_turn_future = None
        self._current_turn_spoke = False
        # ponytail: plain int touched from two threads; fine under the GIL for a gate.
        self._transcriptions_pending = 0
        self._session_turns: list = []  # (datetime, user, assistant) not yet summarised
        
        self.audio_queue = queue.Queue()
        self.audio_thread: threading.Thread = None
        self.is_playing = False
        
        self.bridge = None
        
        self._speaking_timer = None

    @staticmethod
    def _normalize_wake_word(text: str) -> str:
        return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', ' ', (text or "").lower())).strip()

    def _voice_settings(self) -> dict:
        try:
            voice = get_settings().voice_settings
            return {
                "enabled": bool(voice.get("enabled", True)),
                "wakeWord": voice.get("wakeWord", "Hey JARVIS"),
                "sensitivity": float(voice.get("sensitivity", 0.5)),
                "clapEnabled": bool(voice.get("clapEnabled", True)),
                "introSoundPath": str(voice.get("introSoundPath") or "").strip(),
                "activationGreeting": str(voice.get("activationGreeting") or "Welcome home, sir.").strip() or "Welcome home, sir.",
                "announceStatus": bool(voice.get("announceStatus", True)),
                "announceCalendar": bool(voice.get("announceCalendar", True)),
            }
        except Exception as e:
            print(f"⚠️  [VOICE] Failed to load voice settings: {e}")
            return {
                "enabled": True,
                "wakeWord": "Hey JARVIS",
                "sensitivity": 0.5,
                "clapEnabled": True,
                "introSoundPath": "",
                "activationGreeting": "Welcome home, sir.",
                "announceStatus": True,
                "announceCalendar": True,
            }

    @staticmethod
    def _native_voice_dependencies() -> list[str]:
        required = ["openwakeword", "pyaudio"]
        missing = [name for name in required if importlib.util.find_spec(name) is None]
        return missing

    def _get_speaker_verifier(self):
        if self._speaker_verifier is False:
            return None
        if self._speaker_verifier is None:
            try:
                from app.core.speaker_verification import SpeakerVerifier

                self._speaker_verifier = SpeakerVerifier.from_environment()
                if self._speaker_verifier is None:
                    self._speaker_verifier = False
            except Exception as e:
                print(f"⚠️  [VOICE] Speaker verification unavailable: {e}", flush=True)
                self._speaker_verifier = False
                return None
        return self._speaker_verifier

    def _warm_speaker_verifier_cache(self) -> None:
        verifier = self._get_speaker_verifier()
        if verifier is None:
            return

        try:
            warmed = verifier.preload()
            if warmed:
                print(f"✅ [VOICE] Speaker profile warmed in memory: {verifier.profile_path}", flush=True)
            else:
                print(f"ℹ️  [VOICE] No speaker profile to warm at {verifier.profile_path}", flush=True)
        except Exception as e:
            print(f"⚠️  [VOICE] Speaker warmup failed: {e}", flush=True)

    def _start_speaker_verifier_warmup(self) -> None:
        thread = threading.Thread(target=self._warm_speaker_verifier_cache, daemon=True)
        thread.start()

    def _activation_voice_settings(self) -> dict:
        voice = self._voice_settings()
        return {
            "enabled": bool(voice.get("enabled", True)),
            "wakeWord": str(voice.get("wakeWord") or "Hey JARVIS").strip() or "Hey JARVIS",
            "sensitivity": float(voice.get("sensitivity", 0.5)),
            "clapEnabled": bool(voice.get("clapEnabled", True)),
            "introSoundPath": str(voice.get("introSoundPath") or "").strip(),
            "activationGreeting": str(voice.get("activationGreeting") or "Welcome home, sir.").strip() or "Welcome home, sir.",
            "announceStatus": bool(voice.get("announceStatus", True)),
            "announceCalendar": bool(voice.get("announceCalendar", True)),
        }

    @staticmethod
    def _summarize_calendar_output(raw_output: str) -> str:
        lines = [line.strip() for line in (raw_output or "").splitlines() if line.strip()]
        if not lines:
            return ""

        if lines[0].lower().startswith("error"):
            return ""

        if lines[0].lower().startswith("no events"):
            return "No upcoming calendar events."

        items: list[str] = []
        for line in lines:
            if line.startswith("──"):
                continue
            if "event(s)" in line and line.endswith(":"):
                continue

            cleaned = line.lstrip("•").strip()
            if "|" in cleaned:
                when_part, summary_part = cleaned.split("|", 1)
                when = when_part.replace("->", "to").strip()
                summary = summary_part.strip()
                if summary:
                    items.append(f"{summary} at {when}")
            elif cleaned:
                items.append(cleaned)

            if len(items) >= 2:
                break

        if not items:
            return ""
        if len(items) == 1:
            return f"Your next calendar item is {items[0]}."
        return "Your next calendar items are " + "; ".join(items) + "."

    async def _wait_for_session_ready(self, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.session is not None:
                return True
            await asyncio.sleep(0.1)
        return self.session is not None

    async def _play_activation_sound(self, sound_path: str) -> bool:
        if not sound_path:
            return False

        path = Path(sound_path).expanduser()
        if not path.exists():
            print(f"ℹ️  [VOICE] Activation sound not found: {path}", flush=True)
            return False

        import shutil

        if not shutil.which("afplay"):
            print("ℹ️  [VOICE] Cannot play activation sound: afplay unavailable", flush=True)
            return False

        try:
            volume = os.getenv("JARVIS_ACTIVATION_SOUND_VOLUME", "0.65")
            process = await asyncio.create_subprocess_exec(
                "afplay",
                "-v",
                volume,
                str(path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await process.wait()
            return process.returncode == 0
        except Exception as e:
            print(f"⚠️  [VOICE] Activation sound playback failed: {e}", flush=True)
            return False

    async def _speak_activation_text(self, text: str) -> None:
        if not text:
            return

        if self.session is None and not await self._wait_for_session_ready(timeout=5.0):
            print("ℹ️  [VOICE] Activation speech skipped: realtime session not ready", flush=True)
            return

        if self.session is not None:
            await self.session.speak(text)

    async def _build_activation_summary(self) -> str:
        try:
            startup_task = (
                "Produce a very short startup briefing for the user. Keep it to 2-4 "
                "short spoken sentences. Cover the current day, the next 24 hours, "
                "urgent calendar items, unread or actionable mail, and any important "
                "notes or reminders that change the startup picture. Do not use "
                "headings or a preface."
            )
            context_parts: list[str] = ["This is the JARVIS startup sequence."]

            try:
                settings = get_settings()
                speaker_verification_enabled = bool(settings.speaker_verification_enabled)
            except Exception:
                speaker_verification_enabled = self._speaker_verifier is not None

            if self.session and getattr(self.session, "_ws_alive", None) and self.session._ws_alive():
                context_parts.append("The realtime connection is online.")
            elif self.session:
                context_parts.append("The realtime connection is still coming online.")
            else:
                context_parts.append("The realtime session is still starting.")

            if speaker_verification_enabled:
                verifier = self._get_speaker_verifier()
                profile_path = getattr(verifier, "profile_path", None) if verifier is not None else None
                if verifier is not None and profile_path is not None and getattr(profile_path, "exists", lambda: False)():
                    context_parts.append("Speaker verification is ready.")
                else:
                    context_parts.append("Speaker verification is enabled, but no profile is enrolled yet.")
            else:
                context_parts.append("Speaker verification is not enabled.")

            voice = self._activation_voice_settings()
            if voice["clapEnabled"]:
                context_parts.append("Clap and wake word are armed.")
            else:
                context_parts.append("Wake word is armed.")

            if voice["announceCalendar"]:
                context_parts.append("Calendar details are allowed in the startup summary.")

            result = await REGISTRY.call(
                "delegate_to_startup_briefing",
                {
                    "task": startup_task,
                    "context": " ".join(context_parts),
                },
            )
            if result.get("ok"):
                summary = str(result.get("result") or "").strip()
                if summary:
                    return summary
                print("ℹ️  [VOICE] Startup briefing agent returned no text; using fallback summary", flush=True)
            else:
                print(
                    f"ℹ️  [VOICE] Startup briefing agent failed: {result.get('error', 'unknown error')}; using fallback summary",
                    flush=True,
                )
        except Exception as e:
            print(f"⚠️  [VOICE] Startup briefing agent lookup failed: {e}; using fallback summary", flush=True)

        return self._build_activation_summary_fallback()

    async def _build_activation_summary_fallback(self) -> str:
        voice = self._activation_voice_settings()
        try:
            settings = get_settings()
            speaker_verification_enabled = bool(settings.speaker_verification_enabled)
        except Exception:
            speaker_verification_enabled = self._speaker_verifier is not None

        parts: list[str] = []

        if self.session and getattr(self.session, "_ws_alive", None) and self.session._ws_alive():
            parts.append("Connections are online.")
        elif self.session:
            parts.append("The realtime connection is coming online.")
        else:
            parts.append("The realtime session is still starting.")

        if speaker_verification_enabled:
            verifier = self._get_speaker_verifier()
            profile_path = getattr(verifier, "profile_path", None) if verifier is not None else None
            if verifier is not None and profile_path is not None and getattr(profile_path, "exists", lambda: False)():
                parts.append("Speaker verification is ready.")
            else:
                parts.append("Speaker verification is enabled, but no profile is enrolled yet.")
        else:
            parts.append("Speaker verification is not enabled.")

        if voice["clapEnabled"]:
            parts.append("Clap and wake word are armed.")
        else:
            parts.append("Wake word is armed.")

        if voice["announceCalendar"]:
            try:
                result = await asyncio.wait_for(REGISTRY.call("calendar_list", {"max_results": 3}), timeout=1.5)
                if result.get("ok"):
                    calendar_summary = self._summarize_calendar_output(str(result.get("result") or ""))
                    if calendar_summary:
                        parts.append(calendar_summary)
            except asyncio.TimeoutError:
                print("ℹ️  [VOICE] Calendar summary timed out; speaking status without events", flush=True)
            except Exception as e:
                print(f"⚠️  [VOICE] Calendar summary failed: {e}", flush=True)

        return " ".join(parts)

    def _trigger_activation_sequence(self, trigger: str) -> None:
        if self._activation_sequence_running:
            return
        if not self.event_loop:
            print(f"ℹ️  [VOICE] Activation trigger ignored: event loop not ready ({trigger})", flush=True)
            return

        self._activation_sequence_running = True
        future = asyncio.run_coroutine_threadsafe(self._run_activation_sequence(trigger), self.event_loop)

        def _release(_future):
            self._activation_sequence_running = False

        future.add_done_callback(_release)

    async def _run_activation_sequence(self, trigger: str) -> None:
        try:
            voice = self._activation_voice_settings()
            intro_sound_path = voice["introSoundPath"]
            intro_duration_seconds = 3.0
            self._native_voice_cooldown_until = time.time() + 3.0
            self._native_clap_cooldown_until = time.time() + 2.0
            self._native_voice_armed = False
            self._native_recording_has_speech = False
            self._recording_audio_buffer = []
            self._audio_chunk_count = 0
            self._total_audio_sent = 0
            self._native_speech_streak = 0
            self._native_pre_roll_audio.clear()
            self._native_listening_window_until = time.time() + 300.0
            if self.bridge:
                self.bridge.set_recording_state(False)

            summary_task = None
            if voice["announceStatus"]:
                summary_task = asyncio.create_task(self._build_activation_summary())

            sound_task = None
            if intro_sound_path:
                sound_task = asyncio.create_task(self._play_activation_sound(intro_sound_path))

            if summary_task is not None or sound_task is not None:
                await asyncio.sleep(0)

            if self.session is None and not await self._wait_for_session_ready(timeout=5.0):
                print(f"ℹ️  [VOICE] Activation sequence skipped speech: session not ready ({trigger})", flush=True)
                if sound_task is not None:
                    await sound_task
                if summary_task is not None:
                    await summary_task
                return

            if voice["activationGreeting"]:
                await self._speak_activation_text(voice["activationGreeting"])

            if sound_task is not None:
                await sound_task

            if voice["announceStatus"]:
                if summary_task is not None:
                    activation_summary = await summary_task
                else:
                    activation_summary = await self._build_activation_summary()
                if activation_summary:
                    await self._speak_activation_text(activation_summary)
        finally:
            self._activation_sequence_running = False

    def _detect_clap_trigger(self, frame_energy: float) -> bool:
        voice = self._activation_voice_settings()
        if not voice["enabled"] or not voice["clapEnabled"]:
            return False

        now = time.time()
        if now < self._native_clap_cooldown_until:
            return False
        if self.bridge and self.bridge.is_speaking:
            return False

        # Block clap detection for the first 10s after the mic stream opens.
        # Startup clicks, pops, and settling noise consistently trigger false
        # positives in the first few seconds.
        if self._native_voice_started_at and (time.time() - self._native_voice_started_at) < 10.0:
            return False

        spike_threshold = max(0.12, self._native_background_energy * 5.0)
        if frame_energy < spike_threshold:
            return False

        if self._native_last_frame_energy > frame_energy * 0.8:
            return False

        self._native_clap_cooldown_until = now + 1.2
        return True

    def _should_ignore_trigger(self) -> bool:
        return bool(self.bridge and self.bridge.is_speaking)

    @staticmethod
    def _native_silence_timeout(recording_duration: float) -> float:
        """Return an adaptive end-of-speech timeout.

        Short commands still commit quickly, but longer utterances get more
        time so slower speakers and mid-sentence pauses are less likely to be
        cut off.
        """
        if recording_duration < 1.5:
            return 1.2
        if recording_duration < 4.0:
            return 1.8
        return 2.1

    @staticmethod
    def _update_speech_streak(streak: int, speech_prob: float) -> int:
        """Silero-based start detector: confident frames count up, clear
        non-speech counts down, in-between frames hold. A single soft syllable
        no longer resets the count to zero."""
        if speech_prob >= VAD_START_THRESHOLD:
            return streak + 1
        if speech_prob >= VAD_KEEP_THRESHOLD:
            return streak
        return max(0, streak - 1)

    def _stream_live_audio(self, raw_audio: bytes) -> None:
        """Send mic audio to Realtime as it is captured (semantic turn detection)."""
        if self.session is None or self.event_loop is None:
            return
        asyncio.run_coroutine_threadsafe(self.session.append_audio(raw_audio), self.event_loop)

    def _user_still_talking(self) -> bool:
        """True while the user is mid-utterance or their words are still being transcribed."""
        return self._native_voice_armed or self._transcriptions_pending > 0

    async def _wait_until_user_done(self, max_wait: float = 15.0) -> None:
        """Hold JARVIS's reply while the user keeps talking (turn-taking rule #1:
        never talk over the user). A continuation that arrives meanwhile cancels
        this turn via the merge in ``_dispatch_orchestrator_turn``."""
        deadline = time.time() + max_wait
        while self._user_still_talking() and time.time() < deadline:
            await asyncio.sleep(0.05)

    def _on_server_turn_end(self) -> None:
        self._server_turn_ended.set()

    def _set_voice_status(self, state: str, message: str) -> None:
        status_key = f"{state}:{message}"
        if status_key == self._native_voice_last_status:
            return
        self._native_voice_last_status = status_key
        if self.bridge:
            self.bridge.send_status(state, message)

    def _trace_native_voice_skip(self, reason: str) -> None:
        if reason == self._native_voice_last_skip_reason:
            return
        self._native_voice_last_skip_reason = reason
        print(f"🔎 [VOICE] Native listener paused: {reason}", flush=True)

    def _trace_native_voice_heartbeat(self, *, armed: bool, music_playing: bool, allow_passive_followup: bool) -> None:
        now = time.time()
        if now - self._native_voice_last_heartbeat < 5.0:
            return
        self._native_voice_last_heartbeat = now
        speaking = bool(self.bridge and self.bridge.is_speaking)
        print(
            "🫀 [VOICE] heartbeat | "
            f"armed={armed} speaking={speaking} music={music_playing} "
            f"passive_followup={allow_passive_followup} "
            f"cooldown_left={max(0.0, self._native_voice_cooldown_until - now):.1f}s "
            f"mic_resume_left={max(0.0, self._native_mic_resume_at - now):.1f}s "
            f"listen_window_left={max(0.0, self._native_listening_window_until - now):.1f}s",
            flush=True,
        )

        self._send_voice_debug(
            status="recording" if self._native_voice_armed else ("passive_followup" if allow_passive_followup else "listening"),
            armed=armed,
            music_playing=music_playing,
            allow_passive_followup=allow_passive_followup,
            skip_reason=self._native_voice_last_skip_reason,
        )

    def _send_voice_debug(
        self,
        *,
        status: str,
        armed: bool,
        music_playing: bool,
        allow_passive_followup: bool,
        skip_reason: str,
    ) -> None:
        if not self.bridge:
            return

        now = time.time()
        self.bridge.send_voice_debug({
            "status": status,
            "armed": armed,
            "speaking": bool(self.bridge and self.bridge.is_speaking),
            "musicPlaying": music_playing,
            "passiveFollowup": allow_passive_followup,
            "recording": bool(self.bridge and self.bridge.is_recording),
            "skipReason": skip_reason,
            "cooldownRemaining": max(0.0, self._native_voice_cooldown_until - now),
            "micResumeRemaining": max(0.0, self._native_mic_resume_at - now),
            "listenWindowRemaining": max(0.0, self._native_listening_window_until - now),
        })

    def _start_native_voice_listener(self) -> None:
        if self._native_voice_thread and self._native_voice_thread.is_alive():
            return

        missing = self._native_voice_dependencies()
        if missing:
            message = f"Native wake-word disabled: missing Python packages: {', '.join(missing)}"
            print(f"⚠️  [VOICE] {message}", flush=True)
            self._set_voice_status("error", message)
            return

        self._native_voice_stop.clear()
        self._native_voice_thread = threading.Thread(target=self._native_voice_loop, daemon=True)
        self._native_voice_thread.start()
        print("🎙️ Native wake-word listener starting", flush=True)

    def _stop_native_voice_listener(self) -> None:
        self._native_voice_stop.set()

    def _send_text_to_session(self, text: str) -> None:
        """Feed typed/injected text to the orchestrator (the single brain)."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        if not self.event_loop:
            print(f"� [VOICE] Event loop not ready yet, queueing text: {cleaned}")
            self._pending_voice_texts.put(cleaned)
            return
        if self.bridge:
            self.bridge.send_transcript("user", cleaned)
        self._dispatch_orchestrator_turn(cleaned)

    def _strip_wake_word(self, transcript: str, wake_word: str) -> str:
        transcript_norm = self._normalize_wake_word(transcript)
        wake_norm = self._normalize_wake_word(wake_word)
        if not transcript_norm:
            return ""

        candidates = [wake_norm, "hey jarvis", "jarvis"]
        cleaned = transcript_norm
        for candidate in candidates:
            if cleaned.startswith(candidate):
                cleaned = cleaned[len(candidate):].strip()
                break
        return cleaned

    def _native_voice_loop(self) -> None:
        try:
            import numpy as np
            import pyaudio
            from openwakeword.model import Model
        except Exception as e:
            print(f"⚠️  [VOICE] Native wake-word listener unavailable: {e}", flush=True)
            self._set_voice_status("error", "Native wake word unavailable")
            return

        voice_settings = self._voice_settings()
        activation_threshold = max(0.2, min(0.8, 1.0 - float(voice_settings.get("sensitivity", 0.5))))
        wake_word = str(voice_settings.get("wakeWord") or "Hey JARVIS")
        wake_norm = self._normalize_wake_word(wake_word)

        print(
            f"🎙️ [VOICE] Starting native wake-word listener | wakeWord={wake_word} threshold={activation_threshold:.2f}",
            flush=True,
        )

        try:
            import openwakeword
            from openwakeword.utils import download_models

            print("🎙️ [VOICE] Ensuring wake-word models are available...", flush=True)
            download_models()

            wake_model = Model(inference_framework="onnx")
            model_names = list(wake_model.models.keys())
            print(f"🧠 [VOICE] openWakeWord models loaded: {', '.join(model_names)}", flush=True)

            from openwakeword.vad import VAD

            vad = VAD()
            semantic_turns = semantic_turns_enabled()
            print(
                f"🧠 [VOICE] Silero VAD loaded | semantic_turns={semantic_turns} "
                f"start={VAD_START_THRESHOLD} keep={VAD_KEEP_THRESHOLD}",
                flush=True,
            )
        except Exception as e:
            print(f"⚠️  [VOICE] Failed to load openWakeWord model: {e}", flush=True)
            self._set_voice_status("error", "Wake word model unavailable")
            return

        p = None
        stream = None
        chunk_size = 1280  # 80 ms @ 16 kHz
        min_recording_duration = 0.65
        listen_window_seconds = 300.0  # 5 minutes follow-up window
        speech_frames_required = 2  # ~160 ms of confident speech

        try:
            p = pyaudio.PyAudio()
            stream = p.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=16000,
                input=True,
                frames_per_buffer=chunk_size,
            )
            print("🎙️ [VOICE] Microphone stream opened (16kHz mono)", flush=True)
        except Exception as e:
            print(f"⚠️  [VOICE] No microphone available: {e}", flush=True)
            self._set_voice_status("error", "Microphone unavailable")
            if p is not None:
                p.terminate()
            return

        self._set_voice_status("connected", f'Wake word armed — say "{wake_word}"')
        self._native_voice_started_at = time.time()

        try:
            while not self._native_voice_stop.is_set():
                now = time.time()
                music_playing = is_music_playing()
                shared_music_override_active = music_state.voice_followup_override_active()
                music_override_active = now < self._native_music_override_until
                music_blocks_passive = music_playing and not (music_override_active or shared_music_override_active)

                if self._activation_sequence_running:
                    self._send_voice_debug(
                        status="activation_sequence",
                        armed=self._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=False,
                        skip_reason="Activation sequence running",
                    )
                    time.sleep(0.05)
                    continue

                if self.bridge and self.bridge.is_speaking:
                    self._trace_native_voice_skip("JARVIS is speaking")
                    self._send_voice_debug(
                        status="muted_by_speaking",
                        armed=self._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=False,
                        skip_reason="JARVIS is speaking",
                    )
                    if self._native_voice_armed:
                        print("🔇 [VOICE] JARVIS speaking — aborting recording", flush=True)
                        self._recording_audio_buffer = []
                        self._audio_chunk_count = 0
                        self._total_audio_sent = 0
                        self.bridge.set_recording_state(False)
                        self._native_voice_armed = False
                    time.sleep(0.05)
                    continue

                if music_blocks_passive:
                    self._trace_native_voice_skip("Music is playing")
                    self._send_voice_debug(
                        status="music_blocked",
                        armed=self._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=False,
                        skip_reason="Music is playing",
                    )
                    print("🔇 [VOICE] Music is playing — passive follow-up paused", flush=True)
                    if self._native_voice_armed:
                        print("🔇 [VOICE] Music is playing — aborting recording", flush=True)
                        self._recording_audio_buffer = []
                        self._audio_chunk_count = 0
                        self._total_audio_sent = 0
                        if self.bridge:
                            self.bridge.set_recording_state(False)
                        self._native_voice_armed = False

                if time.time() < self._native_mic_resume_at:
                    remaining = self._native_mic_resume_at - time.time()
                    self._trace_native_voice_skip(f"Mic resume delay active ({remaining:.2f}s left)")
                    self._send_voice_debug(
                        status="mic_resume_delay",
                        armed=self._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=False,
                        skip_reason="Mic resume delay",
                    )
                    time.sleep(0.05)
                    continue

                try:
                    raw_audio = stream.read(chunk_size, exception_on_overflow=False)
                except Exception as e:
                    print(f"⚠️  [VOICE] Mic read error: {e}", flush=True)
                    time.sleep(0.1)
                    continue

                self._native_voice_frame_count += 1

                try:
                    audio = np.frombuffer(raw_audio, dtype=np.int16)
                    if audio.size == 0:
                        continue

                    in_listening_window = time.time() < self._native_listening_window_until
                    allow_passive_followup = in_listening_window and not music_blocks_passive
                    self._trace_native_voice_heartbeat(
                        armed=self._native_voice_armed,
                        music_playing=music_playing,
                        allow_passive_followup=allow_passive_followup,
                    )

                    if time.time() < self._native_voice_cooldown_until and not allow_passive_followup:
                        remaining = self._native_voice_cooldown_until - time.time()
                        self._trace_native_voice_skip(f"Commit cooldown active ({remaining:.2f}s left)")
                        self._send_voice_debug(
                            status="cooldown",
                            armed=self._native_voice_armed,
                            music_playing=music_playing,
                            allow_passive_followup=allow_passive_followup,
                            skip_reason="Commit cooldown",
                        )
                        continue

                    seconds_since_output = time.time() - self._jarvis_last_output_at
                    if seconds_since_output < 1.0:
                        self._trace_native_voice_skip(f"Waiting after assistant output ({1.0 - seconds_since_output:.2f}s left)")
                        self._send_voice_debug(
                            status="post_assistant_output",
                            armed=self._native_voice_armed,
                            music_playing=music_playing,
                            allow_passive_followup=allow_passive_followup,
                            skip_reason="Waiting after assistant output",
                        )
                        continue

                    if not self._native_voice_armed:
                        if allow_passive_followup:
                            self._trace_native_voice_skip("Passive follow-up listening")
                            self._send_voice_debug(
                                status="passive_followup",
                                armed=False,
                                music_playing=music_playing,
                                allow_passive_followup=True,
                                skip_reason="Passive follow-up listening",
                            )
                        else:
                            self._trace_native_voice_skip("Waiting for wake word")
                            self._send_voice_debug(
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
                        if (self._native_voice_armed or allow_passive_followup)
                        else 0.0
                    )
                    is_speech_frame = speech_prob >= VAD_KEEP_THRESHOLD

                    if not self._native_voice_armed and not allow_passive_followup:
                        if self._detect_clap_trigger(frame_energy):
                            print("👏 [VOICE] Clap detected — activating assistant", flush=True)
                            self._send_voice_debug(
                                status="clap_detected",
                                armed=False,
                                music_playing=music_playing,
                                allow_passive_followup=False,
                                skip_reason="Clap trigger detected",
                            )
                            if music_playing:
                                self._native_music_override_until = time.time() + 8.0
                            self._trigger_activation_sequence("clap")
                            self._native_last_frame_energy = frame_energy
                            continue

                        try:
                            wake_model.predict(audio)
                        except Exception as e:
                            print(f"⚠️  [VOICE] Wake prediction failed: {e}", flush=True)
                            self._native_last_frame_energy = frame_energy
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

                        best_model, best_score = max(wake_scores, key=lambda item: item[1], default=("", 0.0))
                        if best_model and best_score >= activation_threshold:
                            print(f"🟢 [VOICE] Wake word detected: {best_model}={best_score:.2f} — activating assistant", flush=True)
                            self._send_voice_debug(
                                status="wake_word_detected",
                                armed=False,
                                music_playing=music_playing,
                                allow_passive_followup=False,
                                skip_reason="Wake word trigger detected",
                            )
                            if music_playing:
                                self._native_music_override_until = time.time() + 8.0
                                print("🔓 [VOICE] Wake word heard during music — enabling temporary mic override", flush=True)
                            self._trigger_activation_sequence("wake_word")
                            self._native_last_frame_energy = frame_energy
                            continue

                        self._native_last_frame_energy = frame_energy
                        continue

                    if not self._native_voice_armed and allow_passive_followup:
                        self._native_pre_roll_audio.append(raw_audio)

                        # Background energy is only used by the clap detector now.
                        self._native_background_energy = (
                            self._native_background_energy * 0.995
                        ) + (frame_energy * 0.005)
                        self._native_speech_streak = self._update_speech_streak(
                            self._native_speech_streak, speech_prob
                        )

                        if self._native_speech_streak >= speech_frames_required:
                            self._native_voice_armed = True
                            self._native_voice_last_activity = time.time()
                            self._native_recording_started_at = time.time()
                            self._native_recording_has_speech = True
                            self._recording_audio_buffer = list(self._native_pre_roll_audio)
                            self._audio_chunk_count = len(self._recording_audio_buffer)
                            self._total_audio_sent = sum(len(chunk) for chunk in self._recording_audio_buffer)
                            self._native_pre_roll_audio.clear()
                            self._server_turn_ended.clear()
                            self._live_streamed_turn = semantic_turns and self.session is not None
                            if self._live_streamed_turn:
                                self.session.on_turn_end = self._on_server_turn_end
                                asyncio.run_coroutine_threadsafe(
                                    self.session.send_event({"type": "input_audio_buffer.clear"}),
                                    self.event_loop,
                                )
                                self.session._input_buffer_committed = False
                                for chunk in self._recording_audio_buffer:
                                    self._stream_live_audio(chunk)
                            print(f"🟡 [VOICE] Speech detected (p={speech_prob:.2f}) — starting native recording", flush=True)
                            self._set_voice_status("connected", "Listening — speak your command")
                            if self.bridge:
                                self.bridge.set_recording_state(True)

                        continue

                    if is_speech_frame:
                        self._native_voice_last_activity = time.time()
                        self._native_recording_has_speech = True
                        self._native_background_energy = (
                            self._native_background_energy * 0.99
                        ) + (frame_energy * 0.01)
                    else:
                        self._native_background_energy = (
                            self._native_background_energy * 0.995
                        ) + (frame_energy * 0.005)

                    if self.bridge and self.bridge.is_recording:
                        self._on_input_audio(raw_audio)
                        if self._live_streamed_turn:
                            self._stream_live_audio(raw_audio)

                    recording_duration = time.time() - self._native_recording_started_at
                    silence_timeout = (
                        SEMANTIC_FALLBACK_SILENCE_SECONDS
                        if self._live_streamed_turn
                        else self._native_silence_timeout(recording_duration)
                    )
                    silence_duration = time.time() - self._native_voice_last_activity
                    server_ended = self._live_streamed_turn and self._server_turn_ended.is_set()
                    if server_ended:
                        print(f"🧠 [VOICE] Server semantic VAD: turn complete after {recording_duration:.1f}s", flush=True)

                    if server_ended or (
                        recording_duration >= min_recording_duration and silence_duration >= silence_timeout
                    ):
                        if not self._native_recording_has_speech:
                            print("🛑 [VOICE] Silence detected without confirmed speech — discarding native buffer", flush=True)
                            if self.bridge:
                                self.bridge.set_recording_state(False)
                            self._native_voice_armed = False
                            self._native_voice_cooldown_until = time.time() + 0.5
                            self._native_listening_window_until = time.time() + listen_window_seconds
                            self._native_pre_roll_audio.clear()
                            self._native_speech_streak = 0
                            self._recording_audio_buffer = []
                            continue

                        print(f"🛑 [VOICE] Silence detected (energy={frame_energy:.4f}, silence={silence_duration:.1f}s) — committing native recording", flush=True)
                        if self.bridge:
                            self.bridge.set_recording_state(False)
                        if self._recording_audio_buffer:
                            self._on_commit_audio()
                        self._native_voice_armed = False
                        self._native_voice_cooldown_until = time.time() + 0.5
                        self._native_listening_window_until = time.time() + listen_window_seconds
                        self._native_pre_roll_audio.clear()
                        self._native_speech_streak = 0
                        print("🟡 [VOICE] Listening window extended — next 5 min no wake word needed", flush=True)
                        self._set_voice_status("connected", "Listening window active — speak your command")

                    self._native_last_frame_energy = frame_energy

                except Exception as e:
                    print(f"⚠️  [VOICE] Native iteration error: {e}", flush=True)
                    import traceback
                    traceback.print_exc()
                    time.sleep(0.2)
                    continue

        except Exception as e:
            print(f"💥 [VOICE] Native wake loop crashed: {e}", flush=True)
            self._set_voice_status("error", "Wake word listener crashed")
        finally:
            self._native_voice_armed = False
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass
            self._set_voice_status("connected", "Voice wake stopped")
        
    def start(self):
        """Start the application."""
        print("=" * 60)
        print("🤖 J.A.R.V.I.S. WebSocket Edition")
        print("=" * 60)
        
        self.bridge = create_bridge(
            on_transcript=self._on_transcript,
            on_audio=self._on_input_audio,
            on_commit=self._on_commit_audio,
            on_recording_start=self._on_recording_start,
            on_mail_confirmation=self.confirm_mail_draft,
            host="localhost",
            port=8000
        )

        self._start_session()
        
        import time
        time.sleep(0.5)

        self._start_native_voice_listener()

        self._start_speaker_verifier_warmup()

        self.audio_thread = threading.Thread(target=self._audio_player_thread, daemon=True)
        self.audio_thread.start()
        
        print("\n✅ JARVIS is running!")
        print("🌐 Open http://localhost:5173 in your browser")
        print("\nPress Ctrl+C to stop")
        
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n\n👋 Shutting down...")
            self.stop()
            
    def stop(self):
        """Stop the application."""
        self._stop_native_voice_listener()
        if self.bridge:
            self.bridge.stop()
        if self.session and self.event_loop:
            future = asyncio.run_coroutine_threadsafe(
                self.session.close(),
                self.event_loop
            )
            try:
                future.result(timeout=5)
            except:
                pass
                
    def _start_session(self):
        """Start Realtime API session in background thread."""
        self.session_thread = threading.Thread(target=self._run_session, daemon=True)
        self.session_thread.start()
        
    def _run_session(self):
        """Run the asyncio event loop for Realtime session."""
        self.event_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.event_loop)
        
        try:
            self.event_loop.run_until_complete(self._connect_session())
        except Exception as e:
            print(f"X Session error: {e}")
            import traceback
            traceback.print_exc()
            
    async def _connect_session(self):
        """Connect to Realtime API."""
        try:
            self.session = RealtimeSession(
                on_transcript=self._on_transcript,
                on_audio=self._on_audio,
                on_status=self._on_status,
                on_speaking=self._on_speaking,
                on_mail_draft=self._on_mail_draft,
            )
            
            await self.session.connect()
            await self.session.configure()
            
            if self.bridge:
                self.bridge.send_status("connected", "J.A.R.V.I.S. SYSTEM ONLINE")

            self._drain_pending_voice_texts()
            self._flush_pending_recording()
            
            print("🔌 Connected to OpenAI Realtime API")
            print("🛠️  Tools registered:", len(self.session.tools))

            try:
                from app.tools.music_library import ensure_loaded
                asyncio.create_task(ensure_loaded())
            except Exception as e:
                print(f"⚠️  Could not schedule music library pre-warm: {e}")

            asyncio.create_task(self._reminder_loop())
            asyncio.create_task(self._calendar_alert_loop())
            asyncio.create_task(self._session_summary_loop())
            asyncio.create_task(self._sync_local_memories())

            from app.runtime.mcp_client import run_mcp_servers
            asyncio.create_task(run_mcp_servers())

            while True:
                await asyncio.sleep(1)
                
        except Exception as e:
            print(f"X Connection error: {e}")
            if self.bridge:
                self.bridge.send_status("error", str(e))

    async def _reminder_loop(self, interval: float = 10.0) -> None:
        """Speak reminders when they come due (checked every ``interval`` seconds)."""
        from app.tools.reminders import pop_due_reminders

        print("⏰ Reminder loop started", flush=True)
        while True:
            try:
                for text in await asyncio.to_thread(pop_due_reminders):
                    await self._announce(f"Reminder: {text}.")
            except Exception as e:
                print(f"⚠️  Reminder loop error: {e}", flush=True)
            await asyncio.sleep(interval)

    async def _calendar_alert_loop(self, interval: float = 60.0) -> None:
        """Say "X starts in N minutes" once per event, ``JARVIS_CALENDAR_ALERT_MINUTES``
        (default 10, 0 = off) before it starts."""
        from datetime import datetime, timedelta

        from app.actions.calendar import calendar_list, parse_event_starts

        lead = float(os.getenv("JARVIS_CALENDAR_ALERT_MINUTES", "10"))
        if lead <= 0:
            return
        print(f"📅 Calendar alerts on ({lead:g} min before events)", flush=True)
        announced: set[tuple] = set()
        while True:
            try:
                now = datetime.now().astimezone()
                raw = await calendar_list(
                    start=now.isoformat(), end=(now + timedelta(minutes=lead + 1)).isoformat()
                )
                for start, title in parse_event_starts(raw):
                    key = (start, title)
                    if key in announced or not (now < start <= now + timedelta(minutes=lead)):
                        continue  # already said, or ongoing (Google includes in-progress events)
                    announced.add(key)
                    minutes = max(1, round((start - now).total_seconds() / 60))
                    await self._announce(f"{title} starts in {minutes} minutes, at {start.strftime('%H:%M')}.")
            except Exception as e:
                print(f"⚠️  Calendar alert error: {e}", flush=True)
            await asyncio.sleep(interval)

    async def _session_summary_loop(self, interval: float = 60.0) -> None:
        """Summarise a conversation once it has been quiet for IDLE_SECONDS."""
        from datetime import datetime

        from app.memory import sessions

        while True:
            await asyncio.sleep(interval)
            turns = self._session_turns
            if turns and (datetime.now().astimezone() - turns[-1][0]).total_seconds() >= sessions.IDLE_SECONDS:
                self._session_turns = []
                # ponytail: turns from the last <10 min are lost on quit; flush on shutdown if that matters.
                await sessions.summarize_and_save(turns)

    async def _sync_local_memories(self) -> None:
        from app.tools.memory import sync_local_memories

        moved = await sync_local_memories()
        if moved:
            print(f"🧠 Moved {moved} locally saved memories into Qdrant", flush=True)

    async def _announce(self, text: str) -> None:
        """Proactively say something (reminders, alerts) without talking over the user."""
        print(f"📣 [ANNOUNCE] {text}", flush=True)
        if self.bridge:
            self.bridge.send_status("connected", text)
        if self.session is None:
            return
        await self._wait_until_user_done()
        # Open the follow-up window so "snooze that" works without the wake word.
        self._native_listening_window_until = time.time() + 300.0
        await self.session.speak(text)

    def _drain_pending_voice_texts(self) -> None:
        """Send any speech captured before the realtime session was ready."""
        if not self.session or not self.event_loop:
            return

        drained = 0
        while not self._pending_voice_texts.empty():
            try:
                text = self._pending_voice_texts.get_nowait()
            except queue.Empty:
                break

            drained += 1
            print(f"📨 [VOICE] Flushing queued speech: {text}", flush=True)
            future = asyncio.run_coroutine_threadsafe(self.session.send_user_text(text), self.event_loop)
            try:
                future.result(timeout=5)
            except Exception as e:
                print(f"⚠️  [VOICE] Error flushing queued speech: {e}", flush=True)

        if drained:
            print(f"✅ [VOICE] Flushed {drained} queued utterance(s)", flush=True)

    def _flush_pending_recording(self) -> None:
        """Commit any buffered native recording once the session is available."""
        if not self.session or not self.event_loop or not self._recording_audio_buffer:
            return

        print(f"📨 [VOICE] Flushing pending native recording ({len(self._recording_audio_buffer)} chunk(s))", flush=True)
        self._on_commit_audio()


    @staticmethod
    def _infer_recipient_from_transcript(text: str) -> str:
        email_match = re.search(r'\b([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b', text)
        if email_match:
            return f"{email_match.group(1)}@{email_match.group(2)}"

        spaced_email_match = re.search(
            r'\b((?:[A-Za-z0-9]\s+)+[A-Za-z0-9](?:\s*\.\s*[A-Za-z0-9]+)?)\s+(?:at|@)\s+([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b',
            text,
            re.IGNORECASE,
        )
        if spaced_email_match:
            local_part = re.sub(r'\s+', '', spaced_email_match.group(1))
            return f"{local_part}@{spaced_email_match.group(2).lower()}"

        gmail_match = re.search(r'\b([A-Za-z0-9._%+-]+)\.?gmail\.com\b', text, re.IGNORECASE)
        if gmail_match:
            return f"{gmail_match.group(1)}@gmail.com"

        at_gmail_match = re.search(r'\b([A-Za-z0-9._%+-]+)\s+(?:at|@)\s+gmail\.com\b', text, re.IGNORECASE)
        if at_gmail_match:
            return f"{at_gmail_match.group(1)}@gmail.com"

        return "recipient not captured"

    def _parse_mail_draft_from_transcript(self, assistant_text: str) -> dict | None:
        normalized_text = assistant_text.lower()
        if "subject" not in normalized_text or "body" not in normalized_text:
            return None

        if not re.search(
            r'(shall i send it\?|would you like me to send|does this look correct\?|would you like to adjust|would you like me to adjust|sound good\?|let me know if you\'d like to adjust)',
            assistant_text,
            re.IGNORECASE,
        ):
            return None

        subject_match = re.search(
            r'(?:the\s+)?subject(?:\s+(?:will\s+(?:be|say)|is|should\s+be|will\s+be|say)|:\s*)\s*([\s\S]*?)(?:\n\s*(?:and\s+)?(?:the\s+)?body\b|\n\s*$)',
            assistant_text,
            re.IGNORECASE,
        )
        if not subject_match:
            subject_match = re.search(r'Subject:\s*([\s\S]*?)(?:\n\s*Body:|\n\s*$)', assistant_text, re.IGNORECASE)

        body_match = re.search(
            r'(?:the\s+)?body(?:\s+(?:will\s+(?:say|be)|is|should\s+(?:say|be)|say|be)|:\s*)\s*([\s\S]*?)(?:\n\s*\n(?:Shall I send it\?|Would you like me to send|Does this look correct\?|Would you like to adjust|Would you like me to adjust|Sound good\?|Let me know if you\'d like to adjust)|$)',
            assistant_text,
            re.IGNORECASE,
        )

        if not subject_match or not body_match:
            return None

        subject = " ".join(line.strip() for line in subject_match.group(1).splitlines()).strip(" \"\'“”.,;:")
        body = "\n".join(line.strip() for line in body_match.group(1).splitlines()).strip(" \"\'“”.,;:")

        if not subject or not body:
            return None

        return {
            "account": "gmail",
            "to": self._infer_recipient_from_transcript(self._last_user_transcript),
            "subject": subject,
            "body": body,
            "rawText": assistant_text,
        }

    def _parse_mail_draft_from_user_request(self, user_text: str) -> dict | None:
        normalized_text = user_text.lower()
        if "email" not in normalized_text or "subject" not in normalized_text or "body" not in normalized_text:
            return None

        subject_match = re.search(
            r'(?:subject(?:\s+write|\s+is|\s+to be|\s+called)?\s*[:]?|in the subject\s+write\s*|write the subject\s*)'
            r'([\s\S]*?)(?:\s+(?:and\s+)?(?:in the body|body\s+write|body:)|$)',
            user_text,
            re.IGNORECASE,
        )
        body_match = re.search(
            r'(?:in the body\s+write\s*|body\s+write\s*|body:\s*|write the body\s*)'
            r'([\s\S]*?)(?:$)',
            user_text,
            re.IGNORECASE,
        )

        if not subject_match or not body_match:
            return None

        subject = " ".join(line.strip() for line in subject_match.group(1).splitlines()).strip(" ,.;:")
        body = " ".join(line.strip() for line in body_match.group(1).splitlines()).strip()

        if not subject or not body:
            return None

        return {
            "account": "gmail",
            "to": self._infer_recipient_from_transcript(user_text),
            "subject": subject,
            "body": body,
            "rawText": user_text,
        }
            
    def _on_transcript(self, role: str, text: str):
        """Handle transcript from the Realtime API.

        The user transcript is the orchestrator's input - the orchestrator is
        the single brain. Assistant transcripts originate from ``speak`` and are
        only forwarded to the UI.
        """
        if role == "user":
            print(f"[{role}] {text}")
            self._last_user_transcript = text
            if self.bridge:
                self.bridge.send_transcript(role, text)
            self._dispatch_orchestrator_turn(text)
            return

        if self.bridge:
            self.bridge.send_transcript(role, text)

    def _dispatch_orchestrator_turn(self, text: str) -> None:
        """Schedule the orchestrator to think about one user utterance."""
        cleaned = (text or "").strip()
        if not cleaned or not self.event_loop:
            return
        if self._orchestrator_turn_in_progress:
            if not self._current_turn_spoke and self._current_turn_future is not None:
                # User kept talking before JARVIS said anything: the previous
                # utterance was a half-sentence ("remind me" ... "call my mom").
                # Drop the in-flight turn and rerun with both parts joined.
                merged = f"{self._current_turn_text} {cleaned}"
                print(f"🔗 [ORCH] Continuation before reply - merging: {merged!r}", flush=True)
                self._pending_orchestrator_text = merged
                self._current_turn_future.cancel()
                return
            # ponytail: keep only the latest utterance; it runs after the current turn.
            print("ℹ️  [ORCH] Turn in progress - queued follow-up transcript", flush=True)
            self._pending_orchestrator_text = cleaned
            return

        self._orchestrator_turn_in_progress = True
        self._current_turn_text = cleaned
        self._current_turn_spoke = False
        future = asyncio.run_coroutine_threadsafe(
            self._run_orchestrator_turn(cleaned), self.event_loop
        )
        self._current_turn_future = future

        def _release(_future):
            self._orchestrator_turn_in_progress = False
            self._current_turn_future = None
            pending, self._pending_orchestrator_text = self._pending_orchestrator_text, None
            if pending:
                self._dispatch_orchestrator_turn(pending)

        future.add_done_callback(_release)

    async def _run_orchestrator_turn(self, text: str) -> None:
        """Run the orchestrator on one utterance, speaking sentences as they stream."""
        pending: list[str] = []
        speaker: asyncio.Future | None = None
        streamed = False

        async def _speak_pending() -> None:
            # Whatever accumulated while the previous chunk played goes out as
            # one chunk, keeping gaps between sentences short.
            await self._wait_until_user_done()
            while pending:
                chunk = " ".join(pending)
                pending.clear()
                self._current_turn_spoke = True
                try:
                    await self.session.speak(chunk, emit_transcript=False)
                except Exception as e:
                    print(f"⚠️  [ORCH] speak failed: {e}", flush=True)

        def _on_sentence(sentence: str) -> None:
            nonlocal speaker, streamed
            if self.session is None:
                return
            streamed = True
            pending.append(sentence)
            if speaker is None or speaker.done():
                speaker = asyncio.ensure_future(_speak_pending())

        reply = ""
        try:
            if self.bridge:
                self.bridge.send_status("connected", "Thinking…")
            from app.memory.sessions import recent_summaries

            reply = await self.orchestrator.handle(
                text,
                context=recent_summaries(),
                on_event=self._on_orchestrator_event,
                on_sentence=_on_sentence,
            )
        except asyncio.CancelledError:
            # Superseded by a merged continuation; stop any speech we started.
            if speaker is not None:
                speaker.cancel()
            raise
        except Exception as e:
            print(f"⚠️  [ORCH] Orchestrator failed: {e}", flush=True)
            reply = "Sorry, something went wrong while I was working on that."
        finally:
            if self.bridge:
                self.bridge.send_status("connected", "J.A.R.V.I.S. SYSTEM ONLINE")

        reply = (reply or "").strip()
        if reply:
            from datetime import datetime
            self._session_turns.append((datetime.now().astimezone(), text, reply))
        if os.getenv("MEMORY_AUTO_EXTRACT", "true").lower() == "true":
            from app.memory import remember_new_facts
            asyncio.ensure_future(remember_new_facts(text, reply))  # off the reply path
        # Always push the full text to the UI, even if the session isn't ready.
        if reply and self.bridge:
            self.bridge.send_transcript("assistant", reply)

        if self.session is None:
            if reply:
                print(f"ℹ️  [ORCH] Session not ready, reply queued for display only: {reply[:120]}")
            return

        if streamed:
            if speaker is not None:
                await speaker
            return

        if reply:
            await self._wait_until_user_done()
            self._current_turn_spoke = True
            try:
                await self.session.speak(reply, emit_transcript=False)
            except Exception as e:
                print(f"⚠️  [ORCH] speak failed: {e}", flush=True)

    def _on_orchestrator_event(self, kind: str, payload: dict) -> None:
        """Surface orchestrator side-effects (mail drafts, status) to the UI."""
        if kind == "mail_draft":
            self._last_mail_draft_raw_text = payload.get("rawText", "")
            self._mail_draft_pending = True
            if self.bridge:
                self.bridge.send_mail_draft(payload)
        elif kind == "status":
            message = payload.get("message")
            if message and self.bridge:
                self.bridge.send_status("connected", message)

    def _on_status(self, state: str, message: str):
        """Handle status updates from the realtime session."""
        print(f"[status] {state}: {message}")

        if self.bridge:
            self.bridge.send_status(state, message)

    def _on_speaking(self, is_speaking: bool):
        """Handle speaking-state updates from the realtime session."""
        if self.bridge:
            self.bridge.set_speaking_state(is_speaking)
        if not is_speaking:
            self._jarvis_last_output_at = time.time()
            self._native_mic_resume_at = time.time() + NATIVE_MIC_RESUME_DELAY_SECONDS
        else:
            self._native_mic_resume_at = float("inf")

    def _on_mail_draft(self, draft: dict):
        """Handle structured mail drafts from the realtime session."""
        print("[mail_draft] preview ready")

        if self.bridge:
            self.bridge.send_mail_draft(draft)
            
    def _on_audio(self, audio_bytes: bytes):
        """Handle audio OUTPUT from Realtime API (JARVIS speaking)."""
        if self.bridge and self.bridge.is_recording:
            self._clear_audio_queue()
            return

        if self.bridge:
            if not self.bridge.is_speaking:
                self._on_speaking(True)
            
        self.audio_queue.put(audio_bytes)
        self._jarvis_last_output_at = time.time()
        
    def _on_input_audio(self, audio_bytes: bytes):
        """Handle audio INPUT from frontend (user speaking) - send to OpenAI."""
        if self.bridge and self.bridge.is_recording:
            self._recording_audio_buffer.append(audio_bytes)
            self._audio_chunk_count += 1
            if self._audio_chunk_count <= 5 or self._audio_chunk_count % 20 == 0:
                print(f"🧠 [AUDIO] Buffered chunk #{self._audio_chunk_count} until recording stops")
            return

        if not self.session or not self.event_loop:
            print("⚠️  [AUDIO] Session not ready, dropping audio")
            return

        if self.bridge and self.bridge.is_speaking:
            print(f"🔇 [AUDIO] JARVIS speaking, dropping {len(audio_bytes)} bytes")
            return
            
        if not hasattr(self, '_total_audio_sent'):
            self._total_audio_sent = 0
            self._audio_chunk_count = 0
            print(f"🎵 [AUDIO] First chunk received: {len(audio_bytes)} bytes")
        
        self._total_audio_sent += len(audio_bytes)
        self._audio_chunk_count += 1
        
        if self._audio_chunk_count <= 5 or self._audio_chunk_count % 20 == 0:
            print(f"📥 [AUDIO] Chunk #{self._audio_chunk_count}: {len(audio_bytes)} bytes (total: {self._total_audio_sent})")

        if self.bridge and self.bridge.is_recording:
            self._recording_audio_buffer.append(audio_bytes)
            if self._audio_chunk_count <= 5 or self._audio_chunk_count % 20 == 0:
                print(f"🧠 [AUDIO] Buffered chunk #{self._audio_chunk_count} until recording stops")
            return
            
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.session.append_audio(audio_bytes),
                self.event_loop
            )
            future.result(timeout=0.5)
        except Exception as e:
            print(f"X [AUDIO] Error sending chunk #{self._audio_chunk_count}: {e}")

    @staticmethod
    def _pcm16_to_wav(pcm16_bytes: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
        """Wrap raw PCM16 bytes in a valid WAV container for Whisper."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm16_bytes)
        return buf.getvalue()

    async def _commit_buffered_audio(self, buffered_chunks):
        try:
            await self._commit_and_transcribe(buffered_chunks)
        finally:
            self._transcriptions_pending = max(0, self._transcriptions_pending - 1)

    async def _commit_and_transcribe(self, buffered_chunks):
        if self.session._commit_ack_event is not None:
            self.session._commit_ack_event.clear()
        if not self._live_streamed_turn:
            for chunk in buffered_chunks:
                await self.session.append_audio(chunk)
            await asyncio.sleep(0.3)
        self._live_streamed_turn = False
        await self.session.commit_audio()


        raw_audio = b"".join(buffered_chunks)
        if len(raw_audio) < 6400:  # ~200ms
            return

        try:
            from openai import AsyncOpenAI
            client = AsyncOpenAI()
            wav_bytes = self._pcm16_to_wav(raw_audio)
            resp = await client.audio.transcriptions.create(
                file=("audio.wav", io.BytesIO(wav_bytes)),
                model="whisper-1",
            )
            transcript = (resp.text or "").strip()
            if transcript:
                print(f"🎤 WHISPER_TRANSCRIPT | {transcript}")
                self._on_transcript("user", transcript)
        except Exception as e:
            print(f"⚠️  Whisper transcription failed: {e}")
            
    def _on_commit_audio(self):
        """Commit audio buffer when user stops recording."""
        if self._commit_in_progress:
            print("⚠️  Commit already in progress, skipping duplicate")
            return
        self._commit_in_progress = True
        try:
            if self.session and self.event_loop:
                total_sent = getattr(self, '_total_audio_sent', 0)
                chunk_count = getattr(self, '_audio_chunk_count', 0)
                print(f"🎯 Preparing to commit... received {chunk_count} chunks, {total_sent} bytes")
                
                import time
                if not self._server_turn_ended.is_set():
                    time.sleep(0.2)
                
                new_count = getattr(self, '_audio_chunk_count', 0)
                if new_count > chunk_count:
                    print(f"📥 Received {new_count - chunk_count} more chunks during wait")
                
                print(f"🎯 Committing audio buffer... (total: {new_count} chunks)")

                buffered_chunks = list(self._recording_audio_buffer)
                self._recording_audio_buffer = []
                if not buffered_chunks:
                    print("⚠️  No buffered audio to commit")
                    self._total_audio_sent = 0
                    self._audio_chunk_count = 0
                    return

            verifier = self._get_speaker_verifier()
            if verifier is not None:
                verification = verifier.verify_audio(b"".join(buffered_chunks))
                if verification.active and not verification.allowed:
                    similarity_text = "n/a" if verification.similarity is None else f"{verification.similarity:.2f}"
                    threshold_text = "n/a" if verification.threshold is None else f"{verification.threshold:.2f}"
                    print(
                        f"🚫 [VOICE] Speaker verification failed (similarity={similarity_text}, threshold={threshold_text}) — discarding recording",
                        flush=True,
                    )
                    self._total_audio_sent = 0
                    self._audio_chunk_count = 0
                    self._native_recording_has_speech = False
                    self._native_voice_armed = False
                    self._native_voice_cooldown_until = time.time() + 1.0
                    self._native_listening_window_until = time.time() + 300.0
                    self._native_speech_streak = 0
                    self._native_pre_roll_audio.clear()
                    if self.bridge:
                        self.bridge.set_recording_state(False)
                        self.bridge.send_status("connected", "Speaker verification rejected — try again")
                        self.bridge.send_voice_debug({
                            "status": "speaker_verification_rejected",
                            "armed": False,
                            "musicPlaying": False,
                            "passiveFollowup": False,
                            "recording": False,
                            "skipReason": "Speaker verification rejected",
                            "cooldownRemaining": 1.0,
                            "micResumeRemaining": 0.0,
                            "listenWindowRemaining": 0.0,
                        })
                    return
                if verification.active:
                    similarity_text = "n/a" if verification.similarity is None else f"{verification.similarity:.2f}"
                    threshold_text = "n/a" if verification.threshold is None else f"{verification.threshold:.2f}"
                    print(
                        f"✅ [VOICE] Speaker verification passed (similarity={similarity_text}, threshold={threshold_text})",
                        flush=True,
                    )

            # Fire and forget: the mic thread must keep listening while Whisper
            # runs, or a continuation ("...to call my mom") is lost.
            self._transcriptions_pending += 1
            future = asyncio.run_coroutine_threadsafe(
                self._commit_buffered_audio(buffered_chunks),
                self.event_loop
            )

            def _log_commit_error(f):
                if not f.cancelled() and f.exception() is not None:
                    print(f"⚠️  Error committing audio: {f.exception()}")

            future.add_done_callback(_log_commit_error)

            self._total_audio_sent = 0
            self._audio_chunk_count = 0
        finally:
            self._commit_in_progress = False

    def _clear_audio_queue(self):
        """Drop any queued assistant audio when the user interrupts."""
        cleared = 0
        while True:
            try:
                self.audio_queue.get_nowait()
                cleared += 1
            except queue.Empty:
                break

        if cleared:
            print(f"🧹 Cleared {cleared} queued audio chunk(s)")
    
    def _on_recording_start(self):
        """Reset state when recording starts."""
        print("🔄 Recording started - resetting response state")
        self._recording_audio_buffer = []
        self._last_mail_draft_raw_text = ""
        self._mail_draft_pending = False
        if self.session:
            future = asyncio.run_coroutine_threadsafe(
                self.session.interrupt_active_response(),
                self.event_loop,
            )
            try:
                future.result(timeout=0.5)
            except Exception as e:
                print(f"⚠️  Error interrupting active response: {e}")

        if self.bridge:
            if self._speaking_timer:
                self._speaking_timer.cancel()
                self._speaking_timer = None
            self.bridge.set_speaking_state(False)
            print("🔊 Speaking state cleared - ready for input")

        self._clear_audio_queue()

    async def _send_confirmed_mail_draft(self, draft: dict):
        """Send the edited mail draft directly through the registry."""
        payload = {
            "to": (draft.get("to") or "").strip(),
            "subject": (draft.get("subject") or "").strip(),
            "body": draft.get("body") or "",
            "account": (draft.get("account") or "gmail").strip().lower(),
            "confirmed": True,
        }

        if self.session:
            try:
                await self.session.interrupt_active_response()
            except Exception as e:
                print(f"⚠️  [MAIL] Error interrupting active response: {e}")

        result = await REGISTRY.call("mail_send", payload)
        if result.get("ok"):
            print("✅ [MAIL] Draft sent successfully")
            if self.bridge:
                self.bridge.send_status("connected", "Email sent")
        else:
            error_msg = result.get("error", "Unknown mail error")
            print(f"⚠️  [MAIL] Failed to send edited draft: {error_msg}")
            if self.bridge:
                self.bridge.send_status("error", f"Email send failed: {error_msg}")

    def confirm_mail_draft(self, payload: dict | bool = True):
        """Confirm or cancel a pending mail draft from the UI."""
        if not self.session or not self.event_loop:
            print("⚠️  [MAIL] Session not ready for confirmation")
            return

        if isinstance(payload, dict):
            accepted = bool(payload.get("accepted", True))
            draft = payload.get("draft") if isinstance(payload.get("draft"), dict) else None
        else:
            accepted = bool(payload)
            draft = None

        self._mail_draft_pending = False

        if not accepted:
            self._last_mail_draft_raw_text = ""
            return

        if draft:
            future = asyncio.run_coroutine_threadsafe(
                self._send_confirmed_mail_draft(draft),
                self.event_loop,
            )
        else:
            future = asyncio.run_coroutine_threadsafe(
                self.session.send_user_text("yes"),
                self.event_loop,
            )

        try:
            future.result(timeout=2)
        except Exception as e:
            print(f"⚠️  [MAIL] Error sending confirmation: {e}")
        
    def _audio_player_thread(self):
        """Play audio from queue with buffering for smooth playback."""
        try:
            import pyaudio
            import time
            
            p = pyaudio.PyAudio()
            
            stream = p.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=24000,
                output=True,
                frames_per_buffer=2048
            )
            
            print("🔊 Audio output ready")
            
            audio_buffer = bytearray()
            min_buffer_size = 4800
            idle_clear_seconds = 1.0
            
            while True:
                try:
                    audio_chunk = self.audio_queue.get(timeout=0.05)
                    audio_buffer.extend(audio_chunk)
                    
                    while len(audio_buffer) >= min_buffer_size:
                        write_size = min(len(audio_buffer), 4800)
                        stream.write(bytes(audio_buffer[:write_size]))
                        audio_buffer = audio_buffer[write_size:]
                        
                except queue.Empty:
                    if len(audio_buffer) > 0:
                        stream.write(bytes(audio_buffer))
                        audio_buffer = bytearray()
                    if (
                        self.bridge
                        and self.bridge.is_speaking
                        and len(audio_buffer) == 0
                        and (time.time() - self._jarvis_last_output_at) >= idle_clear_seconds
                    ):
                        self._on_speaking(False)
                    continue
                    
        except Exception as e:
            print(f"X Audio error: {e}")
            import traceback
            traceback.print_exc()


def main():
    """Main entry point."""
    api_key = os.getenv("OPENAI_API_KEY", "")
    
    if api_key:
        masked = api_key[:10] + "..." + api_key[-4:] if len(api_key) > 14 else "***"
        print(f"🔑 API Key loaded: {masked}")
    else:
        print("X Error: OPENAI_API_KEY not set")
        print("Please set your OpenAI API key in the .env file")
        print(f"Looking for: {SCRIPT_DIR / '.env'}")
        sys.exit(1)
        
    app = JarvisWebSocketApp()
    app.start()


if __name__ == "__main__":
    main()
