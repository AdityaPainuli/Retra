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


def _commit(db, repo_path, sha, subject, at, project=None, repo=None):
    db.save_commits([{"repo_path": repo_path, "sha": sha, "project": project or os.path.basename(repo_path),
                      "repo": repo, "committed_at": at.isoformat(), "authored_at": None, "author": "me",
                      "subject": subject, "body": ""}])


def test_brief_hides_a_blocked_project_and_its_commits(retra):
    db = _db()
    _commit(db, "/work/bank-app", "b" * 40, "Move ledger", retra.now)
    text = brief.build("/work/bank-app", now=retra.now + timedelta(minutes=1))
    assert "This project" not in text and "Move ledger" not in text


def test_brief_finds_the_project_from_a_subfolder(retra, tmp_path):
    import subprocess
    repo = tmp_path / "proj"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    root = os.path.realpath(repo)
    db = _db()
    _session(db, "s9", root, "proj", "Root session", retra.now, "Stopped at the parser")
    _commit(db, root, "c" * 40, "Parse headers", retra.now)
    text = brief.build(str(repo / "src"), now=retra.now + timedelta(minutes=1))
    assert "## This project: proj" in text
    assert '"Root session"' in text and "Parse headers" in text


def test_other_repos_dont_crowd_out_this_projects_commits(retra):
    db = _db()
    _commit(db, "/work/retra", "d" * 40, "Old but ours", retra.now - timedelta(days=2))
    for i in range(60):
        _commit(db, "/work/other", f"{i:040x}", f"Other {i}", retra.now - timedelta(minutes=i))
    assert "Old but ours" in brief.build("/work/retra", now=retra.now + timedelta(minutes=1))


def test_hook_survives_a_failing_logger(retra, monkeypatch):
    def broken(*a, **kw):
        raise ValueError("bad settings")
    monkeypatch.setattr(brief, "log_call", broken)
    assert "## This project: retra" in brief.run_hook(json.dumps({"cwd": "/work/retra"}))
