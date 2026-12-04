"""Configuration management for JARVIS Desktop"""

import json
import os
from functools import lru_cache
from pathlib import Path


def _default_activation_sound_path() -> str:
    candidate = Path(__file__).resolve().parents[3] / "audio" / "jarvis_guitar_music.m4a"
    return str(candidate) if candidate.exists() else ""


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except Exception:
        return default


_settings_file_cache: tuple = (None, None, {})  # (path, mtime, parsed)


def load_settings_file() -> dict:
    """``~/.jarvis/settings.json``, re-read only when the file changes. The voice loop
    asks many times a second, and a save from the UI must apply without a restart."""
    global _settings_file_cache
    path = Path.home() / ".jarvis" / "settings.json"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    if _settings_file_cache[:2] != (path, mtime):
        try:
            data = json.loads(path.read_text())
        except Exception:
            data = {}
        _settings_file_cache = (path, mtime, data if isinstance(data, dict) else {})
    return _settings_file_cache[2]


class Settings:
    """Application settings loaded from environment variables."""
    
    openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
    openai_realtime_model: str = os.getenv("OPENAI_REALTIME_MODEL", "gpt-4o-mini-realtime-preview")
    openai_realtime_voice: str = os.getenv("OPENAI_REALTIME_VOICE", "ash")
    openai_utility_model: str = os.getenv("OPENAI_UTILITY_MODEL", "gpt-5.4-nano")
    openai_embedding_model: str = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
    
    tavily_api_key: str = os.getenv("TAVILY_API_KEY", "")
    
    google_client_id: str = os.getenv("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = os.getenv("GOOGLE_CLIENT_SECRET", "")
    google_token_path: str = os.path.expanduser("~/.jarvis/google_token.json")
    
    obsidian_vault_path: str = os.path.expanduser(os.getenv("OBSIDIAN_VAULT_PATH", "~/Documents/Obsidian"))
    
    qdrant_url: str = os.getenv("QDRANT_URL", "http://localhost:6333")
    qdrant_memory_collection: str = os.getenv("QDRANT_MEMORY_COLLECTION", "long_term_memory")
    qdrant_vault_collection: str = os.getenv("QDRANT_VAULT_COLLECTION", "obsidian_vault")
    
    jarvis_user_id: str = os.getenv("JARVIS_USER_ID", "user")
    speaker_verification_enabled: bool = _env_bool("JARVIS_SPEAKER_VERIFICATION_ENABLED", False)
    speaker_verification_threshold: float = _env_float("JARVIS_SPEAKER_VERIFICATION_THRESHOLD", 0.35)
    speaker_verification_model_name: str = os.getenv(
        "SPEECHBRAIN_MODEL_NAME",
        os.getenv("JARVIS_SPEAKER_VERIFICATION_MODEL_NAME", "speechbrain/spkrec-ecapa-voxceleb"),
    )
    speaker_profile_path: str = os.path.expanduser(
        os.getenv("JARVIS_SPEAKER_PROFILE_PATH", "~/.jarvis/voice/speaker_profile.json")
    )

    @property
    def personal_info(self) -> dict:
        """Load personal info from saved settings."""
        return load_settings_file().get("personal", {}) or {}

    @property
    def voice_settings(self) -> dict:
        """Load voice wake-word settings from saved settings."""
        voice = load_settings_file().get("voice") or {}
        try:
            sensitivity = float(voice.get("sensitivity", 0.5))
        except (TypeError, ValueError):
            sensitivity = 0.5
        return {
            "enabled": bool(voice.get("enabled", True)),
            "wakeWord": voice.get("wakeWord", "Hey JARVIS"),
            "sensitivity": sensitivity,
            "clapEnabled": bool(voice.get("clapEnabled", True)),
            "introSoundPath": voice.get("introSoundPath") or os.getenv("JARVIS_ACTIVATION_SOUND_PATH") or _default_activation_sound_path(),
            "activationGreeting": voice.get(
                "activationGreeting",
                os.getenv("JARVIS_ACTIVATION_GREETING", "Welcome home, sir."),
            ),
            "announceStatus": bool(voice.get("announceStatus", True)),
            "announceCalendar": bool(voice.get("announceCalendar", True)),
        }

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)
    
    @property
    def tavily_enabled(self) -> bool:
        return bool(self.tavily_api_key)
    
    @property
    def qdrant_enabled(self) -> bool:
        return bool(self.qdrant_url)


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
