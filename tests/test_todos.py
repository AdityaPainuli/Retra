"""Todos: typed in one line, planned by day, timed ones on the calendar with
a reminder, and suggestions from what Retra knows."""

import json
import os
from datetime import date, datetime, timedelta

import pytest

from config import settings as settings_mod
from todos import core, suggest
from todos.parse import parse
from storage.database import Database

NOW = datetime(2026, 12, 8, 11, 20)  # a Tuesday
TODAY = NOW.date()


@pytest.mark.parametrize("line, text, day, due, minutes", [
    ("Read multi-hop research paper @2pm today", "Read multi-hop research paper", TODAY, NOW.replace(hour=14, minute=0), None),
    ("Call Pietro tomorrow at 10:30 for 15m", "Call Pietro", TODAY + timedelta(1), datetime(2026, 12, 9, 10, 30), 15),
    ("Review RFC friday", "Review RFC", date(2026, 12, 11), None, None),
    ("Stretch in 20m", "Stretch", TODAY, datetime(2026, 12, 8, 11, 40), None),
    ("Ship the release @9am mon", "Ship the release", date(2026, 12, 14), datetime(2026, 12, 14, 9, 0), None),
    ("Read 3 papers", "Read 3 papers", TODAY, None, None),
    ("standup @9am", "standup", TODAY + timedelta(1), datetime(2026, 12, 9, 9, 0), None),  # 9am is gone today
    ("Lunch @11am", "Lunch", TODAY, datetime(2026, 12, 8, 11, 0), None),                   # just gone: still today
    ("Deep work 14:00 for 1.5h", "Deep work", TODAY, datetime(2026, 12, 8, 14, 0), 90),
    ("Pay rent next tue", "Pay rent", date(2026, 12, 15), None, None),
    ("Email Anna @3", "Email Anna", TODAY, datetime(2026, 12, 8, 15, 0), None),
    ("Plan Q1 on 2026-12-15", "Plan Q1", date(2026, 12, 15), None, None),
])
def test_one_line_todos_are_read(line, text, day, due, minutes):
    p = parse(line, NOW)
    assert (p.text, p.day, p.due, p.minutes) == (text, day, due, minutes)


class FakeCalendar:
    def __init__(self, fail=False):
        self.events, self.fail, self.n = {}, fail, 0

    def add(self, title, start, end, todo_id):
        if self.fail:
            raise RuntimeError("no calendar named x")
        self.n += 1
        self.events[f"ev{self.n}"] = (title, start, end)
        return f"ev{self.n}"

    def move(self, item_id, start, end):
        self.events[item_id] = (self.events[item_id][0], start, end)

    def remove(self, item_id):
        del self.events[item_id]


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "retra.db")


def test_a_timed_todo_becomes_an_event_and_follows_moves(db):
    cal = FakeCalendar()
    t = core.add(db, "Read multi-hop paper @2pm for 1h", now=NOW, calendar=cal)
    assert cal.events[t["calendar_item"]] == ("Read multi-hop paper", datetime(2026, 12, 8, 14), datetime(2026, 12, 8, 15))
    untimed = core.add(db, "Review RFC", now=NOW, calendar=cal)
    assert untimed["calendar_item"] is None and len(cal.events) == 1

    core.move_to(db, t["id"], TODAY + timedelta(1), calendar=cal)
    assert cal.events[t["calendar_item"]][1] == datetime(2026, 12, 9, 14)
    core.drop(db, t["id"], calendar=cal)
    assert cal.events == {} and db.get_todo(t["id"])["status"] == "dropped"


def test_a_calendar_failure_is_kept_and_the_menubar_reminds_instead(db):
    t = core.add(db, "Call Pietro @11:25", now=NOW, calendar=FakeCalendar(fail=True))
    assert t["calendar_item"] is None and "no calendar" in t["calendar_error"]
    # From 10 minutes before (the default), once.
    assert core.due_reminders(db, NOW - timedelta(minutes=10)) == []
    assert [r["id"] for r in core.due_reminders(db, NOW)] == [t["id"]]
    assert core.due_reminders(db, NOW + timedelta(minutes=1)) == []


def test_todays_list_carries_over_and_keeps_what_was_done(db):
    old = db.add_todo("Old thing", TODAY - timedelta(2))
    later = db.add_todo("Later thing", TODAY + timedelta(3))
    timed = db.add_todo("Timed", TODAY, datetime(2026, 12, 8, 9, 0))
    done = db.add_todo("Done today", TODAY)
    core.set_done(db, done)
    db.update_todo(done, done_at=NOW.isoformat())
    ids = [t["id"] for t in db.todos_for_day(TODAY)]
    assert ids == [timed, old, done]
    assert [t["id"] for t in db.upcoming_todos(TODAY)] == [later]
    core.set_done(db, done, done=False)
    assert db.get_todo(done)["status"] == "open" and db.get_todo(done)["done_at"] is None


def _event(eid, title, start, attendees=(), notes=None):
    return {"event_id": f"{eid}@{start.isoformat()}", "calendar": "Work", "title": title,
            "start": start.isoformat(), "end": (start + timedelta(minutes=30)).isoformat(), "all_day": 0,
            "location": None, "meet_code": None, "join_url": None, "organizer": None, "my_status": "accepted",
            "notes": notes, "attendees": json.dumps([{"name": n, "email": e, "status": "accepted", "me": False}
                                                     for n, e in attendees]), "synced_at": NOW.isoformat()}


def test_suggestions_from_promises_meetings_and_unfinished_sessions(db):
    db.record_commitment("mine", "Pietro", "Send the pricing deck", "2026-12-09", None, None, "retra://event/x",
                         "event", "q", NOW)
    db.record_commitment("mine", "Bo", "Review the RFC", "2027-03-01", None, None, "retra://event/y", "event", "q", NOW)
    db.record_commitment("theirs", "Anna", "Share data", "2026-12-09", None, None, "retra://event/z", "event", "q", NOW)
    db.replace_calendar_events(datetime(2026, 12, 8), datetime(2026, 12, 9), [
        _event("m", "Pricing review", NOW + timedelta(hours=2), [("Pietro Rossi", "p@acme.com")]),
        _event("solo", "Focus block", NOW + timedelta(hours=3)),
        _event("t", "Read paper", NOW + timedelta(hours=4), notes="Added from Retra todos (retra-todo:1)"),
    ])
    db.save_agent_session({
        "session_id": "s1", "source": "claude-code", "cwd": "/work/retra", "project": "retra", "branch": "main",
        "title": "Todo menubar", "started_at": (NOW - timedelta(hours=2)).isoformat(),
        "ended_at": (NOW - timedelta(hours=1)).isoformat(), "prompt_count": 1, "files": "[]", "prs": "[]",
        "last_status": "Menu builds. Next steps: real calendar test.", "last_reply": None,
        "log_path": "/x", "log_size": 1, "log_mtime": 1.0}, [])

    got = {s["ref"].split(":")[0]: s for s in suggest.refresh(db, now=NOW, llm=None)}
    assert got["commitment"]["text"] == "Send the pricing deck" and "Pietro" in got["commitment"]["reason"]
    assert got["prep"]["text"] == "Prep for Pricing review @13:20"
    assert got["session"]["text"] == 'Pick up "Todo menubar"'
    assert len(got) == 3  # not Bo's (not due soon), not Anna's (theirs), not the solo block or the todo's own event

    t = suggest.accept(db, got["commitment"]["ref"], now=NOW)
    assert t["source"] == "suggestion" and t["text"] == "Send the pricing deck"
    suggest.dismiss(db, got["session"]["ref"])
    refs = {s["ref"] for s in suggest.refresh(db, now=NOW, llm=None)}
    assert refs == {got["prep"]["ref"]}  # added and dismissed ones don't come back


def test_claude_adds_suggestions_without_repeating_the_list(db, monkeypatch):
    from mcp_server import brief
    monkeypatch.setattr(brief, "build", lambda cwd, now=None: "## Meetings today\n- 15:00 Investor call with Kim")
    core.add(db, "Read multi-hop paper", now=NOW)
    seen = []

    def llm(prompt):
        seen.append(prompt)
        return {"suggestions": [{"text": "Draft talking points for the investor call", "reason": "Call with Kim at 15:00"},
                                {"text": "read multi-hop paper", "reason": "dupe"}, {"text": "  ", "reason": "empty"}]}
    got = suggest.refresh(db, now=NOW, llm=llm)
    assert [s["text"] for s in got] == ["Draft talking points for the investor call"]
    assert "Read multi-hop paper" in seen[0] and "Investor call with Kim" in seen[0]

    def broken(prompt):
        raise RuntimeError("Failed to authenticate")
    assert suggest.refresh(db, now=NOW, llm=broken) == []  # rules only, no crash


def test_personal_settings_come_from_a_local_file(tmp_path):
    (tmp_path / "settings.toml").write_text('[todos]\nreminder_minutes = 5\n[sources]\ncalendar = false\n')
    (tmp_path / "settings.local.toml").write_text('[todos]\ncalendar = "me@gmail.com"\n')
    orig = settings_mod.CONFIG_DIR
    try:
        settings_mod.CONFIG_DIR = tmp_path
        s = settings_mod.load_settings()
    finally:
        settings_mod.CONFIG_DIR = orig
    assert (s.todos.calendar, s.todos.reminder_minutes, s.sources.calendar) == ("me@gmail.com", 5, False)


def test_todo_events_stay_out_of_the_briefs_meetings(retra):
    from mcp_server import brief
    db = Database(os.environ["RETRA_DB_PATH"])
    now = retra.now
    start = now.replace(hour=23, minute=0)
    db.replace_calendar_events(now.replace(hour=0, minute=0), now.replace(hour=23, minute=59), [
        _event("t", "Read multi-hop paper", start, notes="Added from Retra todos (retra-todo:1)"),
        _event("m", "Pricing review", start, [("Pietro Rossi", "p@acme.com")])])
    text = brief.build("/work/retra", now=now)
    assert "Pricing review" in text and "Read multi-hop paper" not in text
