from datetime import datetime, timedelta

import pytest

from app.tools import reminders as r


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "_DB_PATH", tmp_path / "reminders.db")


@pytest.mark.asyncio
async def test_create_list_cancel():
    assert "in 20 minutes" in await r.reminder_create("call mom", delay_minutes=20)
    later = (datetime.now() + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
    # naive ISO from the model = local time
    assert "tomorrow at 15:00" in await r.reminder_create("dentist", at=later.strftime("%Y-%m-%dT%H:%M"))

    listing = await r.reminder_list()
    assert listing.index("call mom") < listing.index("dentist")  # soonest first

    assert "call mom" in await r.reminder_cancel("MOM")
    assert "dentist" in await r.reminder_cancel("1")
    assert await r.reminder_list() == "No upcoming reminders."


@pytest.mark.asyncio
async def test_rejects_bad_input():
    assert "Error" in await r.reminder_create("")
    assert "Error" in await r.reminder_create("no time given")
    past = (datetime.now() - timedelta(hours=1)).isoformat()
    assert "past" in await r.reminder_create("too late", at=past)
    assert "Error" in await r.reminder_create("garbage", at="tomorrowish")


@pytest.mark.asyncio
async def test_due_reminders_fire_once_and_snooze_brings_back(monkeypatch):
    await r.reminder_create("stretch", delay_minutes=1)
    assert r.pop_due_reminders() == []  # not due yet

    real_now = r._now
    monkeypatch.setattr(r, "_now", lambda: real_now() + timedelta(minutes=2))
    assert r.pop_due_reminders() == ["stretch"]
    assert r.pop_due_reminders() == []  # delivered only once

    # "snooze that" right after it fired targets the delivered reminder
    assert "stretch" in await r.reminder_snooze("that", minutes=5)
    assert "stretch" in await r.reminder_list()


def test_mixed_utc_offsets_sort_by_real_time():
    # 09:30+02:00 is 07:30 UTC, earlier than 08:30+00:00, though it sorts later as a string.
    with r._conn() as conn:
        conn.execute("INSERT INTO reminders (id,text,due_at,created_at) VALUES ('a','first','2030-03-31T09:30:00+02:00','x')")
        conn.execute("INSERT INTO reminders (id,text,due_at,created_at) VALUES ('b','second','2030-03-31T08:30:00+00:00','x')")
    assert [x["text"] for x in r._pending()] == ["first", "second"]
