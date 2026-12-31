"""The commitments ledger: promises found in transcripts, sessions, mail and
chat screen text and event notes, kept only with a quote the source backs,
and served to agents and the session brief."""

import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

import pytest

from mcp import Client

from export import commitments as cm
from mcp_server import brief
from storage.database import Database
from storage.models import Screenshot


def _db():
    return Database(os.environ["RETRA_DB_PATH"])


def _units(prompt: str) -> dict[str, str]:
    """Unit id -> its label line, from a prompt."""
    return dict(re.findall(r'<unit id="(U\d+)"[^>]*>\n([^\n]*)', prompt))


def _uid(prompt: str, label_part: str) -> str:
    return next(u for u, label in _units(prompt).items() if label_part in label)


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def __call__(self, prompt, should_stop=None):
        self.prompts.append(prompt)
        return self.answer(prompt) if callable(self.answer) else self.answer


def _promise(prompt, **kw):
    return {"unit": _uid(prompt, "standup"), "direction": "mine", "who": "Pietro",
            "what": "Ship the contract test", "due": None, "due_text": None,
            "quote": "We agreed to ship the contract test", "same_as": None, **kw}


def test_scan_keeps_quoted_promises_and_skips_unchanged_sources(retra):
    db = _db()
    llm = FakeLLM(lambda p: {"commitments": [
        _promise(p, due="2026-12-10", due_text="by next Thursday"),
        _promise(p, who="Anna", what="Send the deck", quote="I will send Anna the deck"),  # not in the text
    ], "completed": []})
    stats = cm.scan(db, llm=llm)
    assert stats["added"] == 1 and stats["batches"] == 1
    [c] = db.get_commitments()
    assert (c["who"], c["what"], c["due"], c["status"]) == ("Pietro", "Ship the contract test", "2026-12-10", "open")
    ev = db.get_commitment_evidence([c["id"]])[c["id"]]
    assert ev[0]["kind"] == "made" and ev[0]["source_ref"] == "retra://transcript/folder:/t#standup.txt"
    # The session's prompt went along too, as its own unit.
    assert "write the contract test" in llm.prompts[0]

    # Nothing changed: nothing is sent again.
    assert cm.scan(db, llm=llm)["units"] == 0 and len(llm.prompts) == 1


def test_same_promise_again_is_one_item_and_completion_closes_it(retra):
    db = _db()
    cm.scan(db, llm=FakeLLM(lambda p: {"commitments": [_promise(p)], "completed": []}))
    [c] = db.get_commitments()

    # Same words from another source: seen again, not a new item.
    assert db.record_commitment("mine", "pietro", "ship the  contract test!", None, None, None,
                                "retra://screen/9", "screen", "q", retra.now) == c["id"]
    # Different wording, but the model says it's the same one.
    assert db.record_commitment("mine", "Pietro", "Get the contract test out", "2026-12-20", "Dec 20", c["id"],
                                "retra://screen/10", "screen", "q2", retra.now) == c["id"]
    [c] = db.get_commitments()
    assert c["due"] == "2026-12-20"
    assert [e["kind"] for e in db.get_commitment_evidence([c["id"]])[c["id"]]] == ["made", "seen", "seen"]

    db.save_transcript({
        "id": "folder:/t#followup.txt", "source": "folder:/t", "file_id": "followup.txt", "title": "followup",
        "file_name": "followup.txt", "url": None, "started_at": retra.now.isoformat(),
        "created": retra.now.isoformat(), "modified": retra.now.isoformat(), "event_id": None,
        "text": "Pietro: thanks, the contract test shipped yesterday.", "synced_at": retra.now.isoformat(),
    })
    llm = FakeLLM(lambda p: {"commitments": [], "completed": [
        {"id": c["id"], "unit": _uid(p, "followup"), "quote": "the contract test shipped yesterday"}]})
    assert cm.scan(db, llm=llm)["completed"] == 1
    assert db.get_commitments() == [] and db.get_commitments("done")[0]["id"] == c["id"]
    # The open ledger went along so the model could match it.
    assert f"#{c['id']} [mine] Pietro" in llm.prompts[0]


def test_manual_close_and_reopen(retra):
    db = _db()
    cid = db.record_commitment("theirs", "Anna", "Share the data", None, None, None, "retra://event/e", "event",
                               "I'll share the data", retra.now)
    assert db.close_commitment(cid, "dropped")
    assert not db.close_commitment(cid, "done")  # already closed
    assert db.close_commitment(cid, "open")
    assert db.get_commitments()[0]["id"] == cid
    kinds = [e["kind"] for e in db.get_commitment_evidence([cid])[cid]]
    assert kinds == ["made", "dropped", "reopened"]


def test_only_mail_and_chat_screens_are_read(retra):
    db = _db()
    for app, title, text in (("Slack", "general", "Sure, I'll review your PR tomorrow"),
                             ("Code", "server.py", "def review(): pass  # I'll review this")):
        sid = db.insert_screenshot(Screenshot(timestamp=retra.now, filepath="/x.jpg", app_name=app, window_title=title))
        with db._conn() as conn:
            conn.execute("UPDATE screenshots SET ocr_text = ? WHERE id = ?", (text, sid))
    llm = FakeLLM({"commitments": [], "completed": []})
    cm.scan(db, sources=("screen",), llm=llm)
    assert "review your PR" in llm.prompts[0] and "def review" not in llm.prompts[0]


def test_login_failure_stops_the_scan_and_retries_later(retra, monkeypatch):
    db = _db()
    monkeypatch.setattr(cm, "BATCH_CHARS", 1)  # one unit per batch

    def fail(prompt, should_stop=None):
        raise RuntimeError("Failed to authenticate: OAuth session expired")
    llm = FakeLLM(fail)
    stats = cm.scan(db, llm=llm)
    assert stats["failed"] == 1 and len(llm.prompts) == 1
    # Nothing was marked read, so the next scan tries again.
    assert cm.scan(db, llm=FakeLLM({"commitments": [], "completed": []}))["units"] == 2


def _call(retra, tool, args):
    async def go():
        async with Client(retra.mcp) as client:
            return json.loads((await client.call_tool(tool, args)).content[0].text)
    return asyncio.run(go())


def test_agents_see_the_ledger_with_evidence(retra):
    db = _db()
    cm.scan(db, llm=FakeLLM(lambda p: {"commitments": [_promise(p, due="2020-01-01")], "completed": []}))
    db.record_commitment("theirs", "Anna", "Share the data", None, None, None, "retra://event/e", "event",
                         "I'll share the data", retra.now)

    out = _call(retra, "commitments", {"person": "pietro"})
    [c] = out["commitments"]
    assert c["direction"] == "mine" and c["evidence"][0]["quote"] == "We agreed to ship the contract test"
    assert out["overdue"] == 1 and "commitments_until" in out["freshness"]
    assert [c["who"] for c in _call(retra, "commitments", {"direction": "theirs"})["commitments"]] == ["Anna"]
    assert "error" in _call(retra, "commitments", {"status": "maybe"})


def test_brief_flags_promises_to_people_in_todays_meetings(retra):
    db = _db()
    now = retra.now
    start, end = now + timedelta(hours=1), now + timedelta(hours=2)
    db.replace_calendar_events(now.replace(hour=0, minute=0), now.replace(hour=23, minute=59), [{
        "event_id": f"m@{start.isoformat()}", "calendar": "Work", "title": "Pricing review",
        "start": start.isoformat(), "end": end.isoformat(), "all_day": 0, "location": None, "meet_code": None,
        "join_url": None, "organizer": None, "my_status": "accepted", "notes": None,
        "attendees": json.dumps([{"name": "Pietro Rossi", "email": "pietro@acme.com", "status": "accepted",
                                  "me": False}]), "synced_at": now.isoformat()}] if end.date() == now.date() else [])
    db.record_commitment("mine", "Pietro", "Send the pricing deck", None, None, None, "retra://event/e", "event",
                         "q", now)
    db.record_commitment("theirs", "Anna", "Share the data", "2020-01-01", None, None, "retra://event/e", "event",
                         "q", now)
    db.record_commitment("mine", "Bo", "Review the RFC", None, None, None, "retra://event/e", "event", "q", now)

    text = brief.build("/work/retra", now=now)
    assert "## Commitments (3 open" in text
    if end.date() == now.date():
        assert "I owe Pietro: Send the pricing deck (in Pricing review" in text
    assert "Anna owes me: Share the data, due 2020-01-01 OVERDUE" in text
    assert "Review the RFC" not in text  # no date, nobody in today's meetings


def test_hook_is_silent_for_retras_own_headless_runs(retra, monkeypatch):
    monkeypatch.setenv("RETRA_NO_BRIEF", "1")
    assert brief.run_hook("{}") == ""


# ── Review fixes ───────────────────────────────────────────────────

def test_promises_from_a_source_blocked_later_are_hidden(retra, monkeypatch):
    from config import settings as settings_mod
    db = _db()
    cm.scan(db, llm=FakeLLM(lambda p: {"commitments": [_promise(p)], "completed": []}))
    assert _call(retra, "commitments", {})["commitments"]
    monkeypatch.setattr(settings_mod.get_settings().privacy, "blocked_url_patterns", ["/t"])
    assert _call(retra, "commitments", {})["commitments"] == []
    assert "Ship the contract test" not in brief.build("/work/retra", now=retra.now)
    assert cm._visible_open(db) == []


def test_non_latin_promises_stay_apart(retra):
    db = _db()
    a = db.record_commitment("mine", "王伟", "发送报价", None, None, None, "retra://event/a", "event", "q", retra.now)
    b = db.record_commitment("mine", "李娜", "安排会议", None, None, None, "retra://event/b", "event", "q", retra.now)
    assert a != b


def test_concurrent_scans_dont_duplicate_or_double_close(retra):
    db = _db()

    def record():
        db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://event/a", "event", "q",
                             retra.now)
    threads = [threading.Thread(target=record) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    [c] = db.get_commitments()
    results = []
    threads = [threading.Thread(target=lambda s=s: results.append(db.close_commitment(c["id"], s)))
               for s in ("done", "dropped") * 4]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count(True) == 1


def test_a_closed_promise_read_again_isnt_reopened_as_new(retra):
    db = _db()
    cid = db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://transcript/x?part=1",
                               "transcript", "q", retra.now)
    db.close_commitment(cid, "done")
    # The same transcript, edited and read again.
    assert db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://transcript/x?part=1",
                                "transcript", "q", retra.now) == cid
    # The model names the closed item.
    assert db.record_commitment("mine", "Anna", "Deck to Anna", None, None, cid, "retra://screen/3", "screen", "q2",
                                retra.now) == cid
    assert db.get_commitments() == [] and db.get_commitments("done")[0]["id"] == cid
    # The same promise made again elsewhere is a new one.
    assert db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://event/new", "event",
                                "q3", retra.now) != cid


def test_a_closed_promise_read_in_another_session_of_the_same_work_isnt_new(retra):
    db = _db()
    cid = db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://session/a?day=2026-01-01",
                               "session", "q", retra.now)
    db.close_commitment(cid, "done", at=retra.now + timedelta(hours=2))
    assert db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://session/b?day=2026-01-01",
                                "session", "q", retra.now + timedelta(hours=1)) == cid
    assert db.record_commitment("mine", "Anna", "Send the deck", None, None, None, "retra://session/c?day=2026-01-02",
                                "session", "q", retra.now + timedelta(days=1)) != cid, "said after it was closed"


def test_a_forked_session_is_not_read_twice(retra):
    db = _db()
    now = retra.now
    old = [((now - timedelta(minutes=30 - i)).isoformat(), "prompt", f"shared message {i}") for i in range(3)]
    for sid, own in (("parent", []), ("fork", [((now - timedelta(minutes=5)).isoformat(), "prompt", "only in the fork")])):
        db.save_agent_session({
            "session_id": sid, "source": "claude-code", "cwd": "/work/x", "project": "x", "branch": "main",
            "title": sid, "started_at": (now - timedelta(hours=1)).isoformat(), "ended_at": now.isoformat(),
            "prompt_count": 3, "files": "[]", "prs": "[]", "last_status": None, "last_reply": None,
            "log_path": f"/{sid}.jsonl", "log_size": 1, "log_mtime": 1.0}, old + own)
    text = "".join(u.text for u in cm._session_units(db, now - timedelta(days=1)) if "parent" in u.ref or "fork" in u.ref)
    assert text.count("shared message 1") == 1 and "only in the fork" in text


def test_a_promise_and_its_completion_in_one_batch(retra):
    db = _db()
    cm.scan(db, llm=FakeLLM(lambda p: {"commitments": [_promise(
        p, done_unit=_uid(p, "Claude Code session"), done_quote="write the contract test")], "completed": []}))
    assert db.get_commitments() == [] and len(db.get_commitments("done")) == 1


def test_a_long_session_day_is_read_whole_in_parts(retra, monkeypatch):
    monkeypatch.setattr(cm, "UNIT_CHARS", 200)
    db = _db()
    now = retra.now
    msgs = [((now - timedelta(minutes=40 - i)).isoformat(), "prompt", f"message {i} " + "x" * 40) for i in range(10)]
    db.save_agent_session({
        "session_id": "s9", "source": "claude-code", "cwd": "/work/x", "project": "x", "branch": "main",
        "title": "Long day", "started_at": (now - timedelta(hours=1)).isoformat(), "ended_at": now.isoformat(),
        "prompt_count": 10, "files": "[]", "prs": "[]", "last_status": None, "last_reply": None,
        "log_path": "/s9.jsonl", "log_size": 1, "log_mtime": 1.0}, msgs)
    units = [u for u in cm._session_units(db, now - timedelta(days=1)) if "s9" in u.ref]
    assert len(units) > 1 and "message 9" in "".join(u.text for u in units)
    assert all("&part=" in u.ref for u in units)


def test_an_old_transcript_synced_late_is_still_read(retra):
    db = _db()
    cm.scan(db, llm=FakeLLM({"commitments": [], "completed": []}))
    old = retra.now - timedelta(days=40)
    db.save_transcript({
        "id": "folder:/t#old.txt", "source": "folder:/t", "file_id": "old.txt", "title": "old review",
        "file_name": "old.txt", "url": None, "started_at": old.isoformat(), "created": old.isoformat(),
        "modified": retra.now.isoformat(), "event_id": None, "text": "I will send Bo the notes",
        "synced_at": datetime.now().isoformat(timespec="seconds")})
    llm = FakeLLM({"commitments": [], "completed": []})
    cm.scan(db, llm=llm)
    assert "I will send Bo the notes" in llm.prompts[0]


def test_people_in_the_batch_come_first_in_a_long_ledger(retra):
    db = _db()
    for i in range(cm.MAX_OPEN_IN_PROMPT + 20):
        db.record_commitment("mine", f"Person{i}", f"Task {i}", "2026-01-01", None, None, f"retra://event/{i}",
                             "event", "q", retra.now)
    db.record_commitment("mine", "Pietro", "Ship the contract test", None, None, None, "retra://event/p", "event",
                         "q", retra.now)
    batch = [cm.Unit("retra://x", "event", retra.now, "call", "Pietro: where's the contract test?")]
    shown = cm.ledger_for(batch, cm._visible_open(db))
    assert len(shown) == cm.MAX_OPEN_IN_PROMPT and shown[0]["who"] == "Pietro"


def test_a_stop_kills_the_running_model(retra, tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(cm, "claude_bin", lambda: str(fake))
    monkeypatch.setattr(cm, "WORK_DIR", tmp_path / "work")
    started = time.monotonic()
    with pytest.raises(cm.Stopped):
        cm.run_claude("hi", should_stop=lambda: time.monotonic() - started > 0.5)
    assert time.monotonic() - started < 5


def test_a_model_slow_to_read_its_prompt_still_gets_all_of_it(retra, tmp_path, monkeypatch):
    """A prompt bigger than a pipe buffer, and a claude that takes over a
    second to start reading: it used to wait for the rest forever."""
    fake = tmp_path / "claude"
    fake.write_text('#!/bin/sh\nsleep 1.5\nn=$(wc -c | tr -d " ")\n'
                    'printf \'{"structured_output": {"chars": %s}}\' "$n"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(cm, "claude_bin", lambda: str(fake))
    monkeypatch.setattr(cm, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(cm, "RUN_TIMEOUT", 15)
    assert cm.run_claude("x" * 300_000) == {"chars": 300_000}
