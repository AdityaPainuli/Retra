"""
Session-start brief: a short block of context a coding agent gets before the
first prompt, so it knows what you were doing without being asked to look.

Run as a Claude Code SessionStart hook (`python main.py brief --hook`): the
hook's JSON on stdin names the folder the session opened in, and whatever is
printed is added to the session's context. It must be fast and must never
fail the session, so every source is optional and errors print nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from typing import Optional

from mcp_server.status import status as retra_status
from mcp_server.store import (
    MAX_RESULTS, get_db, load_spans, project_breakdown, redact_text, session_is_private, short,
)
from mcp_server.usage import BRIEF_TOOL, log_call

SESSION_DAYS = 14
COMMIT_DAYS = 7
MAX_PROJECT_SESSIONS = 3
MAX_OTHER_SESSIONS = 5
MAX_COMMITS = 5
MAX_CHARS = 4000


def _start_of(d: date) -> datetime:
    return datetime.combine(d, datetime.min.time())


def _hm(stamp: Optional[str]) -> str:
    return (stamp or "")[5:16].replace("T", " ")


def _in_project(session: dict, cwd: str, repo: Optional[str]) -> bool:
    folder = session.get("cwd") or ""
    if folder == cwd or folder.startswith(cwd.rstrip("/") + "/"):
        return True
    return bool(repo) and (session.get("repo") or "").lower() == repo.lower()


def _where_it_stopped(session: dict, max_len: int) -> str:
    text = session.get("last_status") or session.get("last_reply") or ""
    return short(redact_text(" ".join(text.split())), max_len)


def _session_line(s: dict, max_len: int, with_project: bool = False) -> str:
    where = f" ({s['project']})" if with_project and s.get("project") else ""
    branch = f" [{s['branch']}]" if s.get("branch") and not with_project else ""
    stopped = _where_it_stopped(s, max_len)
    return f"- {_hm(s.get('ended_at'))} \"{s.get('title') or 'untitled'}\"{where}{branch}" + (
        f": {stopped}" if stopped else "")


def _last_active_day(before: date) -> Optional[date]:
    for back in range(1, 8):
        d = before - timedelta(days=back)
        if load_spans(_start_of(d), _start_of(d + timedelta(days=1))):
            return d
    return None


def _projects_line(d: date, end: datetime) -> Optional[str]:
    rows = [p for p in project_breakdown(load_spans(_start_of(d), end), 8)
            if p["project"] != "(unattributed)" and p["minutes"] >= 5]
    if not rows:
        return None
    return ", ".join(f"{p['project']} {p['minutes']:.0f}m" for p in rows)


def build(cwd: Optional[str] = None, exclude_session: Optional[str] = None,
          now: Optional[datetime] = None) -> str:
    """The brief as markdown. `cwd` is the folder the agent session opened in."""
    now = now or datetime.now()
    today = now.date()
    db = get_db()
    out = [f"# Retra brief ({now:%a %Y-%m-%d %H:%M})",
           "Context from Retra, the user's local work memory. Use it to pick up where they left off; "
           "ask the Retra MCP tools (coding_sessions, day_summary, commits, search_screen_text) for more."]

    st = retra_status()
    for w in st.get("warnings", []):
        out.append(f"Warning: {w}")

    try:
        sessions = db.get_agent_sessions(_start_of(today - timedelta(days=SESSION_DAYS)),
                                         now + timedelta(minutes=1), MAX_RESULTS)
    except sqlite3.OperationalError:
        sessions = []
    sessions = [s for s in sessions if not session_is_private(s) and s["session_id"] != exclude_session]

    here: list[dict] = []
    if cwd:
        cwd = os.path.realpath(cwd)
        repo = next((s.get("repo") for s in sessions if s.get("cwd") == cwd and s.get("repo")), None)
        here = [s for s in sessions if _in_project(s, cwd, repo)]
        name = (here[0]["project"] if here else None) or os.path.basename(cwd)
        if repo and repo.lower() != name.lower():
            name = f"{name} (repo {repo})"
        section = [f"\n## This project: {name}"]
        if here:
            section.append("Recent sessions here, newest first, with where each stopped:")
            section += [_session_line(s, 400) for s in here[:MAX_PROJECT_SESSIONS]]
        try:
            commits = db.get_commits(_start_of(today - timedelta(days=COMMIT_DAYS)),
                                     now + timedelta(minutes=1), 50)
        except sqlite3.OperationalError:
            commits = []
        seen: set[str] = set()
        commits = [c for c in commits
                   if (c.get("repo_path") == cwd or (repo and (c.get("repo") or "").lower() == repo.lower()))
                   and redact_text(c.get("subject") or "") == (c.get("subject") or "")
                   and not (c["sha"] in seen or seen.add(c["sha"]))]
        if commits:
            section.append(f"Commits, last {COMMIT_DAYS} days:")
            section += [f"- {_hm(c['committed_at'])} {c['sha'][:7]} {c['subject']}"
                        for c in commits[:MAX_COMMITS]]
        if len(section) > 1:
            out += section

    ids = {s["session_id"] for s in here}
    prev = _last_active_day(today)
    since = _start_of(prev or today)
    others = [s for s in sessions if s["session_id"] not in ids and (s.get("ended_at") or "") >= since.isoformat()]
    days = []
    if prev and (line := _projects_line(prev, _start_of(prev + timedelta(days=1)))):
        days.append(f"- {prev:%a %m-%d}: {line}")
    if line := _projects_line(today, now):
        days.append(f"- Today so far: {line}")
    if days or others:
        out.append(f"\n## Elsewhere since {since:%a %m-%d}")
        if days:
            out.append("Time by project:")
            out += days
        if others:
            out.append("Other coding sessions:")
            out += [_session_line(s, 160, with_project=True) for s in others[:MAX_OTHER_SESSIONS]]

    text = "\n".join(out)
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit("\n", 1)[0] + "\n(cut short)"
    return text


def run_hook(stdin_text: str) -> str:
    """Build the brief for a Claude Code SessionStart hook. Never raises."""
    started = time.monotonic()
    ok, text, args = False, "", {}
    try:
        try:
            payload = json.loads(stdin_text) if stdin_text.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        args = {"source": payload.get("source")}
        text = build(payload.get("cwd") or os.getcwd(), payload.get("session_id"))
        ok = True
    except Exception:
        text = ""
    finally:
        log_call(BRIEF_TOOL, "session-start-hook", args,
                 ms=int((time.monotonic() - started) * 1000), ok=ok, chars=len(text))
    return text
