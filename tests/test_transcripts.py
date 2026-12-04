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
    f = folder / "Hiring sync.txt"
    f.write_text("Tino: we hire two engineers. api_key=sk-ant-abcdefghijklmnopqrstuvwxyz0123")
    _touch(f, at(15, 40))
    work = FakeDrive([drive_file("w1", "Pricing review - 2026/11/05 10:00 GMT+05:30 - Transcript", at(11, 5),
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
