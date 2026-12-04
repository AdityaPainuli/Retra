"""Calendar events: stored per sync window, served by `meetings` and
`day_summary`, and listed in the session-start brief."""

import asyncio
import json
import os
from datetime import date, datetime, timedelta

from mcp import Client

from capture import calendar
from mcp_server import brief
from storage.database import Database

DAY = date(2026, 11, 5)


def at(h, m=0, d=DAY):
    return datetime(d.year, d.month, d.day, h, m)


def event(eid, title, start, end, attendees=(), my_status="accepted", **kw):
    return {"event_id": eid, "calendar": "Work", "title": title, "start": start.isoformat(),
            "end": end.isoformat(), "all_day": 0, "location": None, "meet_code": None, "join_url": None,
            "organizer": None, "my_status": my_status, "notes": kw.get("notes"),
            "attendees": json.dumps([{"name": n, "email": e, "status": "accepted", "me": False}
                                     for n, e in attendees]),
            "synced_at": at(9).isoformat()}


def _db():
    return Database(os.environ["RETRA_DB_PATH"])


def _call(retra, tool, args):
    async def go():
        async with Client(retra.mcp) as client:
            return json.loads((await client.call_tool(tool, args)).content[0].text)
    return asyncio.run(go())


def test_a_sync_replaces_its_window(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.replace_calendar_events(at(0), at(0, d=DAY + timedelta(days=1)),
                               [event("a", "Standup", at(10), at(10, 15)), event("b", "Moved", at(11), at(12))])
    db.replace_calendar_events(at(0), at(0, d=DAY + timedelta(days=1)),
                               [event("a", "Standup", at(10), at(10, 15))])
    assert [e["title"] for e in db.get_calendar_events(at(0), at(23))] == ["Standup"]


def test_meetings_filters_by_person_and_hides_blocked_events(retra):
    _db().replace_calendar_events(at(0), at(23), [
        event("a", "Pricing review", at(10), at(11), [("Pietro Rossi", "pietro@acme.com")], notes="deck v2"),
        event("b", "1:1", at(14), at(14, 30), [("Tino", "tino@acme.com")]),
        event("c", "chase.com account call", at(16), at(16, 30)),
    ])
    day = DAY.isoformat()
    got = _call(retra, "meetings", {"since": day, "until": day, "person": "pietro"})
    assert [m["title"] for m in got["meetings"]] == ["Pricing review"]
    assert got["meetings"][0]["attendees"][0]["email"] == "pietro@acme.com"
    assert got["meetings"][0]["notes"] == "deck v2"

    titles = [m["title"] for m in _call(retra, "meetings", {"since": day, "until": day})["meetings"]]
    assert titles == ["Pricing review", "1:1", "[private]"]


def test_day_summary_lists_meetings_without_notes(retra):
    _db().replace_calendar_events(at(0), at(23), [event("a", "Pricing review", at(10), at(11), notes="deck")])
    got = _call(retra, "day_summary", {"day": DAY.isoformat()})
    assert [m["title"] for m in got["meetings"]] == ["Pricing review"] and "notes" not in got["meetings"][0]


def test_brief_lists_todays_meetings_with_where_they_stand(retra):
    today = date.today()
    _db().replace_calendar_events(at(0, d=today), at(0, d=today + timedelta(days=1)), [
        event("a", "Standup", at(9, d=today), at(9, 15, d=today), [("Pietro", "p@x.com")]),
        event("b", "Pricing review", at(15, d=today), at(16, d=today)),
        event("c", "Skipped", at(11, d=today), at(12, d=today), my_status="declined"),
    ])
    text = brief.build("/elsewhere", now=at(12, d=today))
    assert "- 09:00-09:15 (done) Standup with Pietro" in text
    assert "- 15:00-16:00 (next) Pricing review" in text
    assert "Skipped" not in text


def test_meeting_links_are_found_in_any_field():
    assert calendar._link(None, None, "Join: https://meet.google.com/abc-defg-hij?authuser=0") == (
        "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    assert calendar._link("https://us02web.zoom.us/j/123456?pwd=x", None, None) == (
        None, "https://us02web.zoom.us/j/123456")
    assert calendar._link("Room 4", None, None) == (None, None)


def test_sync_without_access_stores_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(calendar, "access", lambda: "denied")
    assert calendar.sync_calendar(Database(tmp_path / "retra.db")) == 0


def test_helper_json_becomes_a_row():
    row = calendar.event_row({
        "id": "X1", "calendar": "Work", "title": "Pricing review", "start": at(10).timestamp(),
        "end": at(11).timestamp(), "all_day": False, "location": None,
        "url": None, "notes": "https://meet.google.com/abc-defg-hij",
        "organizer": {"name": "Pietro", "email": "p@x.com", "status": "accepted", "me": False},
        "attendees": [{"name": "Me", "email": "me@x.com", "status": "tentative", "me": True}],
    }, "now")
    assert row["event_id"] == "X1@2026-11-05T10:00:00" and row["start"] == "2026-11-05T10:00:00"
    assert row["meet_code"] == "abc-defg-hij" and row["my_status"] == "tentative"


def test_a_blocked_attendee_or_note_makes_the_event_time_only(retra):
    _db().replace_calendar_events(at(0), at(23), [
        event("a", "Weekly", at(10), at(11), [("Banker", "rm@chase.com")]),
        event("b", "Sync", at(12), at(13), notes="see chase.com statement"),
    ])
    day = DAY.isoformat()
    got = _call(retra, "meetings", {"since": day, "until": day})["meetings"]
    assert [m["title"] for m in got] == ["[private]", "[private]"] and "attendees" not in got[0]
    assert _call(retra, "meetings", {"since": day, "until": day, "person": "banker"})["meetings"] == []


def test_links_lose_their_passwords_everywhere(retra):
    e = event("a", "Client call", at(10), at(11), notes="Join https://zoom.us/j/123?pwd=secret#x now")
    e["location"] = "https://us02web.zoom.us/j/123?pwd=secret"
    _db().replace_calendar_events(at(0), at(23), [e])
    day = DAY.isoformat()
    m = _call(retra, "meetings", {"since": day, "until": day})["meetings"][0]
    assert m["location"] == "https://us02web.zoom.us/j/123" and "pwd" not in m["notes"]
    assert "pwd" not in json.dumps(_call(retra, "day_summary", {"day": day})["meetings"])


def test_filters_see_organizer_email_and_all_of_the_notes(retra):
    e = event("a", "Review", at(10), at(11), notes="x" * 900 + " budget")
    e["organizer"] = json.dumps({"name": "Pietro", "email": "pietro@acme.com", "status": "accepted", "me": False})
    _db().replace_calendar_events(at(0), at(23), [e])
    day = DAY.isoformat()
    assert _call(retra, "meetings", {"since": day, "until": day, "person": "acme.com"})["meetings"]
    assert _call(retra, "meetings", {"since": day, "until": day, "query": "budget"})["meetings"]


def test_paging_stops_at_the_result_cap(retra):
    from mcp_server.store import MAX_RESULTS
    _db().replace_calendar_events(at(0), at(23), [
        event(f"e{i}", f"M{i}", at(0) + timedelta(seconds=i), at(0) + timedelta(seconds=i + 1))
        for i in range(MAX_RESULTS + 50)])
    day = DAY.isoformat()
    got = _call(retra, "meetings", {"since": day, "until": day, "limit": 50, "offset": MAX_RESULTS - 50})
    assert got["has_more"] is False and len(got["meetings"]) == 50


def test_a_deleted_event_that_started_before_the_window_is_removed(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.replace_calendar_events(at(0), at(23), [event("trip", "Offsite", at(9) - timedelta(days=2), at(18))])
    db.replace_calendar_events(at(0), at(23), [])
    assert db.get_calendar_events(at(0) - timedelta(days=5), at(23)) == []


def test_retention_limits_sync_and_cleanup(tmp_path, monkeypatch):
    db = Database(tmp_path / "retra.db")
    now = datetime.now()
    asked = []
    monkeypatch.setattr(calendar, "access", lambda: "granted")
    monkeypatch.setattr(calendar, "read_events", lambda s, e: asked.append(s) or [])
    calendar.sync_calendar(db, retention_days=3, now=now)
    assert asked[0] >= now - timedelta(days=3)

    db.replace_calendar_events(now - timedelta(days=30), now, [
        event("old", "Old", now - timedelta(days=20), now - timedelta(days=20) + timedelta(hours=1))])
    db.cleanup_old_data(event_retention_days=7)
    assert db.get_calendar_events(now - timedelta(days=30), now) == []
