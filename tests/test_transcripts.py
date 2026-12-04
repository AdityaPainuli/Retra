"""Meeting transcripts from several places at once (Drive accounts and
folders), matched to the calendar meeting they record, and served to agents."""

import asyncio
import json
import os
import zipfile
from datetime import date, datetime, timedelta

import pytest
from mcp import Client

from capture import google_drive, transcripts
from storage.database import Database

DAY = date(2026, 11, 5)


def at(h, m=0):
    return datetime(DAY.year, DAY.month, DAY.day, h, m)


def event(eid, title, start, end, attendees=()):
    return {"event_id": f"{eid}@{start.isoformat()}", "calendar": "Work", "title": title,
            "start": start.isoformat(), "end": end.isoformat(), "all_day": 0, "location": None,
            "meet_code": None, "join_url": None, "organizer": None, "my_status": "accepted", "notes": None,
            "attendees": json.dumps([{"name": n, "email": e, "status": "accepted", "me": False}
                                     for n, e in attendees]),
            "synced_at": at(9).isoformat()}


def _touch(path, when):
    os.utime(path, (when.timestamp(), when.timestamp()))


class FakeDrive:
    def __init__(self, files):
        self.files_ = files
        self.asked_after = []

    def files(self, q, modified_after=None):
        self.asked_after.append(modified_after)
        return [f for f in self.files_ if not modified_after or f["modifiedTime"] > modified_after]

    def text(self, f):
        return f["body"]


def drive_file(fid, name, created, body):
    stamp = created.astimezone().isoformat()
    return {"id": fid, "name": name, "mimeType": "application/vnd.google-apps.document",
            "createdTime": stamp, "modifiedTime": stamp, "webViewLink": f"https://docs/{fid}", "body": body}


@pytest.fixture
def db(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.replace_calendar_events(at(0), at(23, 59), [
        event("a", "Pricing review", at(10), at(11), [("Pietro Rossi", "pietro@acme.com")]),
        event("b", "Hiring sync", at(15), at(15, 30), [("Tino", "tino@acme.com")]),
    ])
    return db


def test_folder_formats_are_read_as_plain_text(tmp_path):
    vtt = tmp_path / "call.vtt"
    vtt.write_text("WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\nPietro: ship it Friday\n")
    srt = tmp_path / "call.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nTino: hire two\n")
    docx = tmp_path / "call.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                   'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello </w:t></w:r><w:r><w:t>there'
                   '</w:t></w:r></w:p></w:body></w:document>')
    assert transcripts.file_text(vtt) == "Pietro: ship it Friday"
    assert transcripts.file_text(srt) == "Tino: hire two"
    assert transcripts.file_text(docx) == "Hello there"


def test_many_sources_sync_and_match_their_meetings(db, tmp_path):
    folder = tmp_path / "zoom"
    folder.mkdir()
    # The time in the name, not the file's creation date (which a test can't set).
    f = folder / "Hiring sync 2026-11-05 15:00.txt"
    f.write_text("Tino: we hire two engineers. api_key=sk-ant-abcdefghijklmnopqrstuvwxyz0123")
    _touch(f, at(15, 40))
    work = FakeDrive([drive_file("w1", "Pricing review - 2026/11/05 10:00 - Transcript", at(11, 5),
                                 "Pietro: deck by Friday")])
    personal = FakeDrive([drive_file("p1", "Notes by Gemini", at(20), "Weekend plans")])
    drives = {"me@work.com": work, "me@gmail.com": personal}
    sources = [{"kind": "google_drive", "account": "me@work.com"},
               {"kind": "google_drive", "account": "me@gmail.com"},
               {"kind": "folder", "path": str(folder)}]

    assert transcripts.sync_transcripts(db, sources, drive_factory=drives.__getitem__) == 3

    rows = {t["source"]: db.get_transcript(t["id"])
            for t in db.get_transcripts(at(0), at(23, 59) + timedelta(hours=1), 10)}
    assert rows["drive:me@work.com"]["title"] == "Pricing review"
    assert rows["drive:me@work.com"]["event_id"] == f"a@{at(10).isoformat()}"
    assert rows[f"folder:{folder}"]["event_id"] == f"b@{at(15).isoformat()}"
    assert "sk-ant-" not in rows[f"folder:{folder}"]["text"]
    assert rows["drive:me@gmail.com"]["event_id"] is None


def test_unchanged_files_are_skipped_and_drive_asks_only_for_newer(db, tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / "a.md").write_text("first")
    work = FakeDrive([drive_file("w1", "Pricing review - Transcript", at(11), "x")])
    sources = [{"kind": "folder", "path": str(folder)}, {"kind": "google_drive", "account": "me@work.com"}]
    factory = {"me@work.com": work}.__getitem__
    assert transcripts.sync_transcripts(db, sources, drive_factory=factory) == 2
    assert transcripts.sync_transcripts(db, sources, drive_factory=factory) == 0
    assert work.asked_after[-1] is not None

    (folder / "a.md").write_text("second, longer")
    _touch(folder / "a.md", datetime.now() + timedelta(minutes=1))
    assert transcripts.sync_transcripts(db, sources, drive_factory=factory) == 1


def test_a_broken_source_doesnt_stop_the_others(db, tmp_path):
    folder = tmp_path / "ok"
    folder.mkdir()
    (folder / "a.txt").write_text("hello")

    def no_account(account):
        raise google_drive.DriveError("not connected")
    sources = [{"kind": "google_drive", "account": "gone@x.com"}, {"kind": "folder", "path": str(tmp_path / "missing")},
               {"kind": "folder", "path": str(folder)}]
    assert transcripts.sync_transcripts(db, sources, drive_factory=no_account) == 1


def test_a_transcript_stored_before_its_meeting_is_matched_later(tmp_path):
    db = Database(tmp_path / "retra.db")
    work = FakeDrive([drive_file("w1", "Pricing review - 2026/11/05 10:00 - Transcript", at(11), "x")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    db.replace_calendar_events(at(0), at(23, 59), [event("a", "Pricing review", at(10), at(11))])
    transcripts.rematch(db, days=10_000)
    assert db.get_transcript("drive:w#w1")["event_id"] == f"a@{at(10).isoformat()}"


def test_title_breaks_a_tie_between_meetings_at_the_same_time(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.replace_calendar_events(at(0), at(23, 59), [event("x", "Standup", at(10), at(10, 15)),
                                                   event("y", "Pricing review", at(10), at(11))])
    assert transcripts.match_event(db, "Pricing review", at(10), at(11)) == f"y@{at(10).isoformat()}"


def test_a_meeting_is_found_from_when_the_file_was_created(db):
    assert transcripts.match_event(db, "notes", None, at(15, 40)) == f"b@{at(15).isoformat()}"


def test_a_zoned_name_time_becomes_local_time():
    from datetime import timezone
    expected = datetime(2026, 11, 5, 10, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))) \
        .astimezone().replace(tzinfo=None)
    assert transcripts.name_time("Standup - 2026/11/05 10:00 GMT+05:30 - Transcript") == expected
    assert transcripts.name_time("Standup - 2026/11/05 10:00 - Transcript") == at(10)
    assert transcripts._title("Standup - 2026/11/05 10:00 GMT+05:30 - Transcript") == "Standup"


def test_a_relative_folder_path_works(db, tmp_path, monkeypatch):
    (tmp_path / "rel").mkdir()
    (tmp_path / "rel" / "a.txt").write_text("hello")
    monkeypatch.chdir(tmp_path)
    assert transcripts.sync_transcripts(db, [{"kind": "folder", "path": "rel"}]) == 1


def test_an_interrupted_drive_scan_keeps_the_old_cursor(db):
    files = [drive_file("new", "A - Transcript", at(12), "new"), drive_file("old", "B - Transcript", at(9), "old")]
    work = FakeDrive(files)
    seen = []

    def stop():
        return len(seen) >= 1
    orig = work.text
    work.text = lambda f: seen.append(f["id"]) or orig(f)
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], should_stop=stop,
                                 drive_factory=lambda a: work)
    assert db.transcript_cursor("drive:w") is None
    assert transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}],
                                        drive_factory=lambda a: work) == 1
    assert db.get_transcript("drive:w#old") and db.transcript_cursor("drive:w") is not None


def test_an_edit_within_the_same_second_is_picked_up(db, tmp_path):
    folder = tmp_path / "n"
    folder.mkdir()
    f = folder / "a.txt"
    f.write_text("one")
    os.utime(f, (1_700_000_000.1, 1_700_000_000.1))
    transcripts.sync_transcripts(db, [{"kind": "folder", "path": str(folder)}])
    f.write_text("two")
    os.utime(f, (1_700_000_000.6, 1_700_000_000.6))
    assert transcripts.sync_transcripts(db, [{"kind": "folder", "path": str(folder)}]) == 1


def test_a_moved_meeting_is_matched_again(db):
    work = FakeDrive([drive_file("w1", "Pricing review - 2026/11/05 10:00 - Transcript", at(11), "x")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    db.replace_calendar_events(at(0), at(23, 59), [event("a", "Pricing review", at(10, 15), at(11))])
    transcripts.rematch(db, days=10_000)
    assert db.get_transcript("drive:w#w1")["event_id"] == f"a@{at(10, 15).isoformat()}"


def test_unknown_kind_is_reported():
    with pytest.raises(ValueError):
        transcripts.source_key({"kind": "dropbox"})


def test_tokens_are_per_account_and_private(tmp_path, monkeypatch):
    path = tmp_path / "tokens.json"
    monkeypatch.setattr(google_drive, "TOKENS_PATH", path)
    google_drive._save_tokens({"a@x.com": {"refresh_token": "r1"}, "b@y.com": {"refresh_token": "r2"}}, path)
    assert google_drive.accounts(path) == ["a@x.com", "b@y.com"]
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert google_drive.disconnect("A@x.com") and google_drive.accounts(path) == ["b@y.com"]
    with pytest.raises(google_drive.DriveError):
        google_drive.Drive("a@x.com", tokens_path=path)


# ── Through the MCP server ─────────────────────────────────────────

def _call(retra, tool, args):
    async def go():
        async with Client(retra.mcp) as client:
            return json.loads((await client.call_tool(tool, args)).content[0].text)
    return asyncio.run(go())


def test_agents_find_read_and_link_transcripts(retra, tmp_path):
    db = Database(os.environ["RETRA_DB_PATH"])
    db.replace_calendar_events(at(0), at(23, 59), [
        event("a", "Pricing review", at(10), at(11), [("Pietro Rossi", "pietro@acme.com")])])
    work = FakeDrive([drive_file("w1", "Pricing review - 2026/11/05 10:00 - Transcript", at(11),
                                 "Pietro: send the deck by Friday. " + "filler " * 3000)])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    day = DAY.isoformat()

    hits = _call(retra, "transcripts", {"query": "deck friday", "since": day, "until": day})["transcripts"]
    assert [h["id"] for h in hits] == ["drive:w#w1"]
    assert "[deck]" in hits[0]["snippet"] and hits[0]["meeting"]["attendees"] == ["Pietro Rossi"]
    assert _call(retra, "transcripts", {"person": "pietro", "since": day, "until": day})["transcripts"]
    assert not _call(retra, "transcripts", {"person": "tino", "since": day, "until": day})["transcripts"]

    page1 = _call(retra, "transcript", {"transcript_id": "drive:w#w1"})
    assert page1["content"].startswith("Pietro: send the deck") and page1["next_offset"] == 12000
    assert page1["meeting"]["title"] == "Pricing review"

    meeting = _call(retra, "meetings", {"since": day, "until": day})["meetings"][0]
    assert meeting["transcript_id"] == "drive:w#w1"


def test_unmatched_transcripts_dont_break_the_person_filter(retra):
    db = Database(os.environ["RETRA_DB_PATH"])
    work = FakeDrive([drive_file("w1", "Loose notes - Transcript", at(11), "hello")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    day = DAY.isoformat()
    assert _call(retra, "transcripts", {"person": "pietro", "since": day, "until": day})["transcripts"] == []


def test_private_meetings_and_sources_hide_their_transcripts(retra):
    db = Database(os.environ["RETRA_DB_PATH"])
    db.replace_calendar_events(at(0), at(23, 59), [event("a", "chase.com review", at(10), at(11)),
                                                   event("b", "Pricing review", at(14), at(15))])
    blocked_meeting = FakeDrive([drive_file("w1", "Weekly - 2026/11/05 10:00 - Transcript", at(11), "balance talk")])
    blocked_source = FakeDrive([drive_file("w2", "Pricing review - 2026/11/05 14:00 - Transcript", at(15), "deck")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}],
                                 drive_factory=lambda a: blocked_meeting)
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "me@chase.com"}],
                                 drive_factory=lambda a: blocked_source)
    day = DAY.isoformat()

    assert _call(retra, "transcripts", {"since": day, "until": day})["transcripts"] == []
    assert "error" in _call(retra, "transcript", {"transcript_id": "drive:w#w1"})
    meetings = _call(retra, "meetings", {"since": day, "until": day})["meetings"]
    assert all(m.get("transcript_id") is None for m in meetings)


def test_a_search_hit_on_a_blocked_word_stays_hidden(retra):
    db = Database(os.environ["RETRA_DB_PATH"])
    work = FakeDrive([drive_file("w1", "Notes - Transcript", at(11), "open chase.com to pay\nship the deck")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    day = DAY.isoformat()
    hits = _call(retra, "transcripts", {"query": "chase", "since": day, "until": day})["transcripts"]
    assert all("chase" not in h.get("snippet", "") for h in hits)


def test_retention_skips_and_purges_old_transcripts(tmp_path):
    db = Database(tmp_path / "retra.db")
    now = datetime.now().replace(microsecond=0)
    old, new = now - timedelta(days=40), now - timedelta(days=1)
    work = FakeDrive([drive_file("old", "Old - Transcript", old, "old talk"),
                      drive_file("new", "New - Transcript", new, "new talk")])
    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / f"Standup {old:%Y-%m-%d %H:%M}.txt").write_text("old standup")
    sources = [{"kind": "google_drive", "account": "w"}, {"kind": "folder", "path": str(folder)}]
    assert transcripts.sync_transcripts(db, sources, drive_factory=lambda a: work, retention_days=30) == 1
    assert work.asked_after[0] >= (now - timedelta(days=30, minutes=1)).astimezone().isoformat()
    assert [t["id"] for t in db.get_transcripts(now - timedelta(days=400), now, 10)] == ["drive:w#new"]

    # Stored before retention was set: purged with the rest of the old activity.
    sources[0]["account"] = "w2"
    transcripts.sync_transcripts(db, sources, drive_factory=lambda a: work)
    assert len(db.get_transcripts(now - timedelta(days=400), now, 10)) == 4
    db.cleanup_old_data(event_retention_days=30)
    assert {t["id"] for t in db.get_transcripts(now - timedelta(days=400), now, 10)} == {"drive:w#new", "drive:w2#new"}
    assert db.get_transcripts(now - timedelta(days=400), now, 10, match='"standup"*') == []


def test_an_unreadable_file_doesnt_stop_the_rest_and_is_retried(db):
    class Flaky(FakeDrive):
        broken = True

        def text(self, f):
            if f["id"] == "bad" and self.broken:
                raise google_drive.DriveError("export failed")
            return f["body"]
    work = Flaky([drive_file("new", "A - Transcript", at(12), "a"), drive_file("bad", "B - Transcript", at(11), "b"),
                  drive_file("old", "C - Transcript", at(10), "c")])
    assert transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}],
                                        drive_factory=lambda a: work) == 2
    assert db.transcript_cursor("drive:w") < at(11)
    work.broken = False
    assert transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}],
                                        drive_factory=lambda a: work) == 1
    assert db.transcript_cursor("drive:w") == at(12)


def test_a_midnight_name_time_is_a_time(db):
    db.replace_calendar_events(at(0), at(23, 59), [event("m", "Late call", at(0), at(0, 30))])
    named = transcripts.name_time("Late call - 2026/11/05 00:00 - Transcript")
    assert transcripts.name_has_time("Late call - 2026/11/05 00:00 - Transcript")
    assert not transcripts.name_has_time("Late call - 2026/11/05 - Transcript")
    assert transcripts.match_event(db, "Late call", named, at(5), timed=True) == f"m@{at(0).isoformat()}"


def test_a_long_blocked_line_hides_its_snippet(retra):
    db = Database(os.environ["RETRA_DB_PATH"])
    line = "open chase.com and " + "talk " * 60 + "about the deck"
    work = FakeDrive([drive_file("w1", "Notes - Transcript", at(11), line + "\nother things")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    day = DAY.isoformat()
    [hit] = _call(retra, "transcripts", {"query": "deck", "since": day, "until": day})["transcripts"]
    assert "snippet" not in hit


def test_a_blocked_subfolder_or_file_name_hides_the_transcript(retra, tmp_path, monkeypatch):
    from config import settings as settings_mod
    monkeypatch.setattr(settings_mod.get_settings().privacy, "blocked_apps", ["Gemini"])
    db = Database(os.environ["RETRA_DB_PATH"])
    root = tmp_path / "T"
    (root / "chase.com").mkdir(parents=True)
    (root / "chase.com" / f"Weekly {DAY} 10:00.txt").write_text("balance talk")
    transcripts.sync_transcripts(db, [{"kind": "folder", "path": str(root)}])
    work = FakeDrive([drive_file("g1", "Standup - Notes by Gemini", at(11), "standup talk")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    day = DAY.isoformat()
    assert _call(retra, "transcripts", {"since": day, "until": day})["transcripts"] == []
    assert _call(retra, "transcripts", {"query": "talk", "since": day, "until": day})["transcripts"] == []


def test_a_transcript_of_a_deleted_blocked_meeting_stays_hidden(retra):
    db = Database(os.environ["RETRA_DB_PATH"])
    db.replace_calendar_events(at(0), at(23, 59), [event("a", "chase.com review", at(10), at(11))])
    work = FakeDrive([drive_file("w1", "Weekly - 2026/11/05 10:00 - Transcript", at(11), "balance talk")])
    transcripts.sync_transcripts(db, [{"kind": "google_drive", "account": "w"}], drive_factory=lambda a: work)
    db.replace_calendar_events(at(0), at(23, 59), [])
    day = DAY.isoformat()
    assert _call(retra, "transcripts", {"since": day, "until": day})["transcripts"] == []
    assert "error" in _call(retra, "transcript", {"transcript_id": "drive:w#w1"})
