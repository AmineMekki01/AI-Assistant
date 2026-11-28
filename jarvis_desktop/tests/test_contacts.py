from types import SimpleNamespace

import pytest

from app.tools import contacts


@pytest.mark.asyncio
async def test_query_is_passed_as_argv_not_into_script(monkeypatch):
    calls = []

    async def fake_run(args, timeout=10.0):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="Marie Dupont | email: m@x.fr | phone: 06\n", stderr="")

    monkeypatch.setattr(contacts, "_run_subprocess", fake_run)
    out = await contacts.contacts_search('Marie" & do shell script "rm')
    assert out.startswith("Marie Dupont")
    assert calls[0][-1] == 'Marie" & do shell script "rm'  # argv only
    assert 'Marie"' not in calls[0][2]  # never inside the script


@pytest.mark.asyncio
async def test_permission_and_empty_results(monkeypatch):
    async def denied(args, timeout=10.0):
        return SimpleNamespace(returncode=1, stdout="", stderr="Not authorized to send Apple events (-1743)")

    monkeypatch.setattr(contacts, "_run_subprocess", denied)
    assert "Privacy & Security" in await contacts.contacts_search("x")

    async def empty(args, timeout=10.0):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(contacts, "_run_subprocess", empty)
    assert "No contact found" in await contacts.contacts_search("nobody")
    assert "Error" in await contacts.contacts_search("  ")
