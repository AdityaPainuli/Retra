"""Time in Claude's desktop app counts as coding while a Claude Code session
is working, and stays "other" (chat) the rest of the time."""

from datetime import date, datetime, timedelta

from mcp_server.store import ReadOnlyDatabase
from storage.database import Database
from storage.models import WindowEvent

DAY = date(2026, 11, 20)


def at(h, m):
    return datetime(DAY.year, DAY.month, DAY.day, h, m)


def _db(tmp_path):
    db = Database(tmp_path / "retra.db")
    # One Claude window sampled every minute, 10:00 to 11:59.
    for i in range(120):
        db.insert_event(WindowEvent(timestamp=at(10, 0) + timedelta(minutes=i), app_name="Claude",
                                    window_title="Claude", category="other"))
    # A session works 10:30 to 10:50 (prompt, then a long run until the reply).
    db.save_agent_session({
        "session_id": "s1", "source": "claude-code", "cwd": "/work/app", "project": "app",
        "branch": "main", "title": "Fix it", "started_at": at(10, 30).isoformat(),
        "ended_at": at(10, 50).isoformat(), "prompt_count": 1, "files": "[]", "prs": "[]",
        "last_status": None, "last_reply": "done", "log_path": "/s1.jsonl", "log_size": 1, "log_mtime": 1.0,
    }, [(at(10, 30).isoformat(), "prompt", "fix it"), (at(10, 50).isoformat(), "reply", "done")])
    return db


def test_claude_app_counts_as_coding_only_while_a_session_works(tmp_path):
    events = _db(tmp_path).get_events_for_date(DAY)
    coding = [e.timestamp for e in events if e.category == "coding"]
    # 10:25 to 10:55: the 20-minute run plus 5 minutes either side.
    assert coding[0] == at(10, 25) and coding[-1] == at(10, 55) and len(coding) == 31
    assert all(e.category == "other" for e in events if e.timestamp < at(10, 25) or e.timestamp > at(10, 55))


def test_daily_focus_includes_the_credited_time(tmp_path):
    summary = _db(tmp_path).compute_daily_summary(DAY)
    assert 29 <= summary.focus_minutes <= 32
    assert summary.total_tracked_minutes >= 119


def test_read_only_store_credits_the_same_way(tmp_path):
    _db(tmp_path)
    events = ReadOnlyDatabase(tmp_path / "retra.db").get_events_between(at(10, 0), at(12, 0))
    assert sum(e.category == "coding" for e in events) == 31


def test_a_long_run_is_capped(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.insert_event(WindowEvent(timestamp=at(13, 0), app_name="Claude", window_title="Claude", category="other"))
    db.save_agent_session({
        "session_id": "s2", "source": "claude-code", "cwd": "/w", "project": "w", "branch": None,
        "title": "t", "started_at": at(9, 0).isoformat(), "ended_at": at(14, 0).isoformat(),
        "prompt_count": 1, "files": "[]", "prs": "[]", "last_status": None, "last_reply": None,
        "log_path": "/s2.jsonl", "log_size": 1, "log_mtime": 1.0,
    }, [(at(9, 0).isoformat(), "prompt", "go"), (at(14, 0).isoformat(), "reply", "done")])
    assert db.get_events_for_date(DAY)[0].category == "other"


def test_a_narrow_read_keeps_the_credit(tmp_path):
    _db(tmp_path)
    events = ReadOnlyDatabase(tmp_path / "retra.db").get_events_between(at(10, 40), at(10, 41))
    assert [e.category for e in events] == ["coding"]


def test_a_capped_runs_padding_reaches_a_late_read(tmp_path):
    db = Database(tmp_path / "retra.db")
    db.insert_event(WindowEvent(timestamp=at(10, 33), app_name="Claude", window_title="Claude", category="other"))
    db.save_agent_session({
        "session_id": "s3", "source": "claude-code", "cwd": "/w", "project": "w", "branch": None,
        "title": "t", "started_at": at(9, 30).isoformat(), "ended_at": at(12, 0).isoformat(),
        "prompt_count": 1, "files": "[]", "prs": "[]", "last_status": None, "last_reply": None,
        "log_path": "/s3.jsonl", "log_size": 1, "log_mtime": 1.0,
    }, [(at(9, 30).isoformat(), "prompt", "go"), (at(12, 0).isoformat(), "reply", "done")])
    assert db.get_events_for_date(DAY)[0].category == "coding"


def test_a_prompt_still_running_counts_until_now(tmp_path):
    db = Database(tmp_path / "retra.db")
    now = datetime.now().replace(microsecond=0)
    db.save_agent_session({
        "session_id": "s4", "source": "claude-code", "cwd": "/w", "project": "w", "branch": None,
        "title": "t", "started_at": (now - timedelta(minutes=20)).isoformat(), "ended_at": now.isoformat(),
        "prompt_count": 1, "files": "[]", "prs": "[]", "last_status": None, "last_reply": None,
        "log_path": "/s4.jsonl", "log_size": 1, "log_mtime": 1.0,
    }, [((now - timedelta(minutes=20)).isoformat(), "prompt", "go")])
    event = WindowEvent(timestamp=now - timedelta(minutes=1), app_name="Claude",
                        window_title="Claude", category="other")
    assert db.credit_agent_time([event])[0].category == "coding"
