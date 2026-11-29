from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tools import files, screen


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "Docs").mkdir()
    (tmp_path / "Docs" / "notes.txt").write_text("invoice march 120 EUR")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_rsa").write_text("SECRET")
    (tmp_path / "Docs" / "photo.bin").write_bytes(b"\x89PNG\x00\x00")
    return tmp_path


@pytest.mark.asyncio
async def test_read_allows_home_text_and_blocks_secrets(home):
    assert "120 EUR" in await files.files_read(str(home / "Docs" / "notes.txt"))
    assert "off limits" in await files.files_read(str(home / ".ssh" / "id_rsa"))
    assert "home folder" in await files.files_read("/etc/hosts")
    assert "off limits" in await files.files_read(str(home / "Docs" / ".." / ".ssh" / "id_rsa"))  # no traversal
    assert "binary" in await files.files_read(str(home / "Docs" / "photo.bin"))


@pytest.mark.asyncio
async def test_search_drops_hidden_paths(home, monkeypatch):
    out = f"{home}/Docs/notes.txt\n{home}/.ssh/id_rsa\n"

    async def fake_run(args, timeout=10.0):
        assert args[:3] == ["mdfind", "-onlyin", str(home)]
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(files, "_run_subprocess", fake_run)
    assert await files.files_search("invoice") == f"{home}/Docs/notes.txt"


@pytest.mark.asyncio
async def test_clipboard_empty(monkeypatch):
    async def fake_run(args, timeout=10.0):
        return SimpleNamespace(returncode=0, stdout="  ", stderr="")

    monkeypatch.setattr(screen, "_run_subprocess", fake_run)
    assert "empty" in await screen.clipboard_get()
