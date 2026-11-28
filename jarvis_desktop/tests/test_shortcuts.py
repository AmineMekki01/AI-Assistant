from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tools import shortcuts


def _fake(calls, run_output="done"):
    async def fake_run(args, timeout=10.0):
        calls.append(args)
        if args[:2] == ["shortcuts", "list"]:
            return SimpleNamespace(returncode=0, stdout="Prendre une pause\nLights Off\n", stderr="")
        out = Path(args[args.index("--output-path") + 1])
        out.write_text(run_output)
        if "--input-path" in args:
            calls.append(("input", Path(args[args.index("--input-path") + 1]).read_text()))
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return fake_run


@pytest.mark.asyncio
async def test_run_matches_case_insensitively_and_passes_input(monkeypatch):
    calls = []
    monkeypatch.setattr(shortcuts, "_run_subprocess", _fake(calls))
    out = await shortcuts.shortcuts_run("lights off", input="living room")
    assert out == "Ran 'Lights Off'. Output: done"
    assert calls[1][:3] == ["shortcuts", "run", "Lights Off"]
    assert ("input", "living room") in calls


@pytest.mark.asyncio
async def test_unknown_name_lists_available(monkeypatch):
    calls = []
    monkeypatch.setattr(shortcuts, "_run_subprocess", _fake(calls))
    out = await shortcuts.shortcuts_run("make coffee")
    assert "Prendre une pause" in out and "Lights Off" in out
    assert len(calls) == 1  # never ran anything
    assert "Lights Off" in await shortcuts.shortcuts_list()
