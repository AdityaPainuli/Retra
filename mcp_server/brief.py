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
import subprocess
import time
from datetime import date, datetime, timedelta
from typing import Optional

from mcp_server.status import status as retra_status
from mcp_server.store import (
    MAX_RESULTS, commitment_is_private, commit_is_private, get_db, load_spans, meeting_view, project_breakdown, redact_text,
    visible_transcript_id,
    session_is_private, short,
)
from mcp_server.usage import BRIEF_TOOL, log_call
from todos.core import is_todo_event

SESSION_DAYS = 14
COMMIT_DAYS = 7
MAX_PROJECT_SESSIONS = 3
MAX_OTHER_SESSIONS = 5
MAX_COMMITS = 5
MAX_CHARS = 4000
MAX_MEETINGS = 8
MAX_NAMES = 4
MAX_COMMITMENTS = 6
DUE_SOON_DAYS = 3


def _start_of(d: date) -> datetime:
    return datetime.combine(d, datetime.min.time())


def _hm(stamp: Optional[str]) -> str:
    return (stamp or "")[5:16].replace("T", " ")


def _project_root(cwd: str) -> str:
    """The git checkout `cwd` is in, so a session opened in a subfolder
    still finds the project's history. Falls back to `cwd` itself."""
    try:
        top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    return os.path.realpath(top or cwd)


def _in_project(session: dict, root: str, repo: Optional[str]) -> bool:
    folder = session.get("cwd") or ""
    if folder == root or folder.startswith(root.rstrip("/") + "/"):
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


def _meetings_section(today: date, now: datetime) -> list[str]:
    """Today's meetings that aren't all-day or declined, marked done, now or next."""
    rows = [r for r in get_db().get_calendar_events(_start_of(today), _start_of(today + timedelta(days=1)))
            if not is_todo_event(r)]
    found = get_db().transcripts_for_events([r["event_id"] for r in rows])
    events = [{**meeting_view(r, with_notes=False), "transcript_id": visible_transcript_id(r, found.get(r["event_id"]))}
              for r in rows]
    events = [e for e in events if not e.get("all_day") and e.get("my_status") != "declined"]
    if not events:
        return []
    lines = ["\n## Meetings today"]
    stamp = now.strftime("%Y-%m-%d %H:%M")
    for e in events[:MAX_MEETINGS]:
        when = "done" if e["end"] <= stamp else ("now" if e["start"] <= stamp else "next")
        names = [a.get("name") or a.get("email") for a in e.get("attendees", [])]
        people = ", ".join(n for n in names[:MAX_NAMES] if n) + (f" +{len(names) - MAX_NAMES}" if len(names) > MAX_NAMES else "")
        lines.append(f"- {e['start'][11:]}-{e['end'][11:]} ({when}) {e['title']}" + (f" with {people}" if people else "")
                     + (f" [transcript: {e['transcript_id']}]" if e.get("transcript_id") else ""))
    return lines


def _attends(c: dict, people: list[dict]) -> Optional[str]:
    """The meeting attendee a commitment's `who` names, if any."""
    who = c["who"].lower()
    for p in people:
        name, email = (p.get("name") or "").lower(), (p.get("email") or "").lower()
        first = name.split()[0] if name.split() else ""
        if (name and (name in who or who in name)) or (email and (email in who or who == email.split("@")[0])) \
                or (len(first) > 2 and first in who.split()):
            return p.get("name") or p.get("email")
    return None


def _commitments_section(today: date, now: datetime) -> list[str]:
    """Open commitments with people in today's upcoming meetings, then
    overdue and soon-due ones."""
    open_items = get_db().get_commitments(status="open", limit=500)
    evidence = get_db().get_commitment_evidence([c["id"] for c in open_items])
    open_items = [c for c in open_items if not commitment_is_private(get_db(), c, evidence.get(c["id"], []))]
    if not open_items:
        return []
    stamp = now.strftime("%Y-%m-%d %H:%M")
    upcoming = [meeting_view(r, with_notes=False)
                for r in get_db().get_calendar_events(_start_of(today), _start_of(today + timedelta(days=1)))]
    upcoming = [e for e in upcoming if not e.get("all_day") and e.get("my_status") != "declined" and e["end"] > stamp]

    def line(c: dict, note: str = "") -> str:
        owes = f"I owe {c['who']}" if c["direction"] == "mine" else f"{c['who']} owes me"
        due = f", due {c['due']}" if c["due"] else ""
        return f"- #{c['id']} {owes}: {c['what']}{due}{note}"

    lines, shown = [], set()
    for e in upcoming:
        for c in open_items:
            if c["id"] not in shown and _attends(c, e.get("attendees", [])):
                shown.add(c["id"])
                lines.append(line(c, f" (in {e['title']} at {e['start'][11:]})"))
    soon = (today + timedelta(days=DUE_SOON_DAYS)).isoformat()
    for c in open_items:
        if c["id"] not in shown and c["due"] and c["due"] <= soon:
            shown.add(c["id"])
            lines.append(line(c, " OVERDUE" if c["due"] < today.isoformat() else ""))
    if not lines:
        return []
    total = len(open_items)
    return ([f"\n## Commitments ({total} open; `commitments` tool for all)"] + lines[:MAX_COMMITMENTS]
            + ([f"- ... {len(lines) - MAX_COMMITMENTS} more"] if len(lines) > MAX_COMMITMENTS else []))


def build(cwd: Optional[str] = None, exclude_session: Optional[str] = None,
          now: Optional[datetime] = None) -> str:
    """The brief as markdown. `cwd` is the folder the agent session opened in."""
    now = now or datetime.now()
    today = now.date()
    db = get_db()
    out = [f"# Retra brief ({now:%a %Y-%m-%d %H:%M})",
           "Context from Retra, the user's local work memory. Use it to pick up where they left off; "
           "ask the Retra MCP tools (coding_sessions, day_summary, meetings, commitments, commits, search_screen_text) for more."]

    st = retra_status()
    for w in st.get("warnings", []):
        out.append(f"Warning: {w}")
    out += _meetings_section(today, now)
    out += _commitments_section(today, now)

    try:
        sessions = db.get_agent_sessions(_start_of(today - timedelta(days=SESSION_DAYS)),
                                         now + timedelta(minutes=1), MAX_RESULTS)
    except sqlite3.OperationalError:
        sessions = []
    sessions = [s for s in sessions if not session_is_private(s) and s["session_id"] != exclude_session]

    here: list[dict] = []
    root = _project_root(cwd) if cwd else None
    if root and redact_text(root) == root:
        here = [s for s in sessions if _in_project(s, root, None)]
        repo = next((s.get("repo") for s in here if s.get("repo")), None)
        commit_start = _start_of(today - timedelta(days=COMMIT_DAYS))
        try:
            commits = db.get_repo_commits(commit_start, now + timedelta(minutes=1), 50, root)
            repo = repo or next((c.get("repo") for c in commits if c.get("repo")), None)
            if repo:
                commits = db.get_repo_commits(commit_start, now + timedelta(minutes=1), 50, root, repo)
        except sqlite3.OperationalError:
            commits = []
        if repo:
            here = [s for s in sessions if _in_project(s, root, repo)]
        name = (here[0]["project"] if here else None) or os.path.basename(root)
        if repo and repo.lower() != name.lower():
            name = f"{name} (repo {repo})"
        section = [f"\n## This project: {name}"]
        if here:
            section.append("Recent sessions here, newest first, with where each stopped:")
            section += [_session_line(s, 400) for s in here[:MAX_PROJECT_SESSIONS]]
        seen: set[str] = set()
        commits = [c for c in commits
                   if not commit_is_private(c)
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
    if os.environ.get("RETRA_NO_BRIEF"):
        return ""  # Retra's own headless runs (e.g. the commitments scan)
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
    try:
        log_call(BRIEF_TOOL, "session-start-hook", args,
                 ms=int((time.monotonic() - started) * 1000), ok=ok, chars=len(text))
    except Exception:
        pass  # e.g. unreadable settings: the brief (or nothing) still goes out
    return text
