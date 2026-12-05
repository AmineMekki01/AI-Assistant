from __future__ import annotations

import json
from pathlib import Path

from app.core import config as config_module


def test_get_settings_reads_environment_and_caches(monkeypatch):
    monkeypatch.setattr(config_module.Settings, "openai_api_key", "test-key")
    monkeypatch.setattr(config_module.Settings, "openai_realtime_voice", "ash")
    monkeypatch.setattr(config_module.Settings, "google_client_id", "client-id")
    monkeypatch.setattr(config_module.Settings, "google_client_secret", "client-secret")
    monkeypatch.setattr(config_module.Settings, "qdrant_url", "http://localhost:6333")
    monkeypatch.setattr(config_module.Settings, "speaker_profile_path", "~/.jarvis/voice/speaker_profile.json")

    config_module.get_settings.cache_clear()
    settings_1 = config_module.get_settings()
    settings_2 = config_module.get_settings()

    assert settings_1 is settings_2
    assert settings_1.openai_api_key == "test-key"
    assert settings_1.openai_realtime_voice == "ash"
    assert settings_1.google_enabled is True
    assert settings_1.qdrant_enabled is True
    assert settings_1.speaker_profile_path.endswith(".jarvis/voice/speaker_profile.json")

    config_module.get_settings.cache_clear()


def test_personal_info_reads_home_settings(temp_home):
    settings_path = temp_home / ".jarvis" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"personal": {"name": "Amine", "timezone": "Europe/Paris"}})
    )

    settings = config_module.Settings()
    assert settings.personal_info == {"name": "Amine", "timezone": "Europe/Paris"}


def test_voice_settings_include_activation_defaults(temp_home):
    settings_path = temp_home / ".jarvis" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"voice": {"enabled": True, "wakeWord": "Jarvis"}}))

    settings = config_module.Settings()
    voice = settings.voice_settings
    default_intro = str(Path(__file__).resolve().parents[2] / "audio" / "jarvis_guitar_music.m4a")

    assert voice["enabled"] is True
    assert voice["wakeWord"] == "Jarvis"
    assert voice["clapEnabled"] is True
    assert voice["introSoundPath"] == default_intro
    assert voice["activationGreeting"] == "Welcome home, sir."
    assert voice["announceStatus"] is True
    assert voice["announceCalendar"] is True


def test_settings_file_is_read_once_until_it_changes(temp_home, monkeypatch):
    import os

    settings_path = temp_home / ".jarvis" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"voice": {"sensitivity": 0.3}}))

    reads = []
    real_read_text = Path.read_text

    def counting_read_text(self, *args, **kwargs):
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    settings = config_module.Settings()
    assert [settings.voice_settings["sensitivity"] for _ in range(50)] == [0.3] * 50
    assert len(reads) == 1

    settings_path.write_text(json.dumps({"voice": {"sensitivity": 0.8}}))
    stat = settings_path.stat()
    os.utime(settings_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert settings.voice_settings["sensitivity"] == 0.8  # a save applies without a restart
