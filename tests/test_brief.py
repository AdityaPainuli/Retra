"""The session-start brief: what a new coding session is told before the
first prompt, split into this folder's work and everything else."""

import json
import os
from datetime import timedelta

from mcp_server import brief
from storage.database import Database


def _session(db, sid, cwd, project, title, ended, status, repo=None):
    db.save_agent_session({
        "session_id": sid, "source": "claude-code", "cwd": cwd, "project": project, "repo": repo,
        "branch": "main", "title": title, "started_at": (ended - timedelta(hours=1)).isoformat(),
        "ended_at": ended.isoformat(), "prompt_count": 1, "files": "[]", "prs": "[]",
        "last_status": status, "last_reply": None, "log_path": f"/{sid}.jsonl",
        "log_size": 1, "log_mtime": 1.0,
    }, [((ended - timedelta(minutes=5)).isoformat(), "prompt", "go")])


def _db():
    return Database(os.environ["RETRA_DB_PATH"])


def test_brief_splits_this_project_from_the_rest(retra):
    db = _db()
    _session(db, "s2", "/work/retra/.claude/worktrees/x", "x", "Worktree fix", retra.now, "Fixed the hook")
    _session(db, "s3", "/work/shop", "shop", "Checkout bug", retra.now, "Waiting on review")
    db.save_commits([{"repo_path": "/work/retra", "sha": "a" * 40, "project": "retra", "repo": None,
                      "committed_at": retra.now.isoformat(), "authored_at": None, "author": "me",
                      "subject": "Add the brief", "body": ""}])

    text = brief.build("/work/retra", now=retra.now + timedelta(minutes=1))
    mine, elsewhere = text.split("## Elsewhere")

    assert "## This project: retra" in mine
    assert '"Add contract test" [main]: Snapshot written' in mine
    assert '"Worktree fix"' in mine
    assert "aaaaaaa Add the brief" in mine
    assert '"Checkout bug" (shop): Waiting on review' in elsewhere
    assert "Add contract test" not in elsewhere


def test_brief_leaves_out_the_session_it_starts(retra):
    text = brief.build("/work/retra", exclude_session="s1", now=retra.now + timedelta(minutes=1))
    assert "Add contract test" not in text


def test_brief_skips_blocked_sessions(retra, monkeypatch):
    from config import settings as settings_mod
    monkeypatch.setattr(settings_mod.get_settings().privacy, "blocked_apps", ["shop"])
    monkeypatch.setattr(settings_mod.get_settings().privacy, "blocked_url_patterns", ["shop"])
    _session(_db(), "s3", "/work/shop", "shop", "Checkout bug", retra.now, "Waiting on review")
    assert "Checkout bug" not in brief.build("/elsewhere", now=retra.now + timedelta(minutes=1))


def test_hook_reads_cwd_from_stdin_and_logs_apart(retra, monkeypatch):
    calls = []
    monkeypatch.setattr(brief, "log_call", lambda tool, client, args, **kw: calls.append((tool, client, kw["ok"])))
    text = brief.run_hook(json.dumps({"cwd": "/work/retra", "session_id": "new", "source": "startup"}))
    assert "## This project: retra" in text
    assert calls == [("session_brief", "session-start-hook", True)]


def test_hook_never_fails_the_session(retra, monkeypatch):
    monkeypatch.setattr(brief, "log_call", lambda *a, **kw: None)
    monkeypatch.setattr(brief, "build", lambda *a, **kw: 1 / 0)
    assert brief.run_hook("not json") == ""
