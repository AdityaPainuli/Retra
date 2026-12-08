"""
Calendar events as a source, read on-device from macOS Calendar.

Every account synced into Calendar.app (Google, iCloud, Exchange) comes
through with no keys. macOS only lets a program read calendars if it carries
a usage description, and Python's app bundle has none (the permission prompt
never shows), so a small Swift helper (capture/calendar_helper) does the
reading and prints JSON. It's compiled on first use into data/bin. macOS
ties the permission to the exact binary, so a change to the helper's source
(which rebuilds it) asks for access again.

Each sync reads a window around today and replaces what's stored for that
window, so moved, renamed and deleted events follow. Notes are masked for
secrets and shortened before they're stored.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from capture.screen_text import redact
from config.settings import DATA_DIR, PROJECT_ROOT

log = logging.getLogger("retra")

DAYS_BACK = 14
DAYS_AHEAD = 14
MAX_NOTES_CHARS = 1500
MAX_ATTENDEES = 50
HELPER_SRC = PROJECT_ROOT / "capture" / "calendar_helper"
HELPER = DATA_DIR / "bin" / "retra-calendar"
HELPER_ID = "com.retra.calendar"
_MEET_RE = re.compile(r"meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})", re.I)
_ZOOM_RE = re.compile(r"https://[\w.-]*zoom\.us/j/\d+", re.I)


class CalendarError(Exception):
    pass


def build_helper(force: bool = False) -> Path:
    """Compile the helper with its Info.plist embedded, if it's missing or
    older than its source, and sign it so macOS keeps its permission."""
    src, plist = HELPER_SRC / "main.swift", HELPER_SRC / "Info.plist"
    newest = max(src.stat().st_mtime, plist.stat().st_mtime)
    if not force and HELPER.exists() and HELPER.stat().st_mtime >= newest:
        return HELPER
    HELPER.parent.mkdir(parents=True, exist_ok=True)
    steps = [
        ["swiftc", "-O", str(src), "-o", str(HELPER),
         "-Xlinker", "-sectcreate", "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", str(plist)],
        ["codesign", "--force", "--sign", "-", "--identifier", HELPER_ID, str(HELPER)],
    ]
    for cmd in steps:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CalendarError(f"couldn't build the calendar helper ({cmd[0]}): {e}") from e
        if out.returncode != 0:
            raise CalendarError(f"couldn't build the calendar helper ({cmd[0]}): {out.stderr.strip()[:500]}")
    return HELPER


def _run(*args: str, timeout: int = 60, stdin: Optional[str] = None) -> str:
    out = subprocess.run([str(build_helper()), *args], capture_output=True, text=True, timeout=timeout, input=stdin)
    if out.returncode != 0:
        raise CalendarError(out.stderr.strip() or f"retra-calendar exited {out.returncode}")
    return out.stdout.strip()


def access() -> str:
    """'granted', 'denied' or 'not_asked'."""
    return _run("status")


def request_access() -> str:
    """Show the macOS permission prompt if it was never answered. Returns
    the resulting access()."""
    return _run("access", timeout=150)


def _local(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _link(*texts: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(meet_code, join_url) found in the event's location, URL or notes."""
    blob = " ".join(t for t in texts if t)
    if m := _MEET_RE.search(blob):
        code = m.group(1).lower()
        return code, f"https://meet.google.com/{code}"
    if m := _ZOOM_RE.search(blob):
        return None, m.group(0)
    return None, None


def event_row(ev: dict, synced_at: str) -> dict:
    """The helper's JSON for one event, as a calendar_events row."""
    attendees = (ev.get("attendees") or [])[:MAX_ATTENDEES]
    notes = ev.get("notes")
    meet_code, join_url = _link(ev.get("location"), ev.get("url"), notes)
    me = next((a for a in attendees if a.get("me")), None)
    start = _local(ev["start"])
    return {
        # Every occurrence of a repeating event shares its identifier; the
        # start time tells them apart.
        "event_id": f"{ev['id']}@{start}",
        "calendar": ev.get("calendar"),
        "title": ev.get("title") or "(no title)",
        "start": start,
        "end": _local(ev["end"]),
        "all_day": int(bool(ev.get("all_day"))),
        "location": ev.get("location"),
        "meet_code": meet_code,
        "join_url": join_url,
        "organizer": json.dumps(ev["organizer"]) if ev.get("organizer") else None,
        "attendees": json.dumps(attendees),
        "my_status": me.get("status") if me else None,
        "notes": redact(notes)[:MAX_NOTES_CHARS] if notes else None,
        "synced_at": synced_at,
    }


def read_events(start: datetime, end: datetime) -> list[dict]:
    raw = json.loads(_run("events", str(start.timestamp()), str(end.timestamp())) or "[]")
    synced_at = datetime.now().isoformat(timespec="seconds")
    return [event_row(ev, synced_at) for ev in raw]


# ── Writing (todos with a time become events) ────────────────────

def add_event(calendar: str, title: str, start: datetime, end: datetime, alarm_minutes: Optional[int] = None,
              notes: Optional[str] = None) -> str:
    """Add an event to the calendar with that title; returns its id."""
    req = {"calendar": calendar, "title": title, "start": start.timestamp(), "end": end.timestamp(),
           "alarm_minutes": float(alarm_minutes) if alarm_minutes is not None else -1.0, "notes": notes}
    return json.loads(_run("add", stdin=json.dumps(req)))["id"]


def move_event(item_id: str, start: datetime, end: datetime):
    _run("move", stdin=json.dumps({"id": item_id, "start": start.timestamp(), "end": end.timestamp()}))


def remove_event(item_id: str):
    _run("remove", item_id)


_warned = False


def sync_calendar(db, retention_days: int = 0, now: Optional[datetime] = None) -> int:
    """Replace the stored events of the window around today, starting no
    earlier than `retention_days` ago (0 = no limit). Returns how many are
    stored for it, or 0 without calendar access."""
    global _warned
    if access() != "granted":
        if not _warned:
            log.warning("Calendar access not granted: run `python main.py calendar-access` "
                        "(or allow retra-calendar in System Settings > Privacy & Security > Calendars)")
            _warned = True
        return 0
    now = now or datetime.now()
    start = datetime.combine((now - timedelta(days=DAYS_BACK)).date(), datetime.min.time())
    if retention_days > 0:
        start = max(start, now - timedelta(days=retention_days))
    end = datetime.combine((now + timedelta(days=DAYS_AHEAD + 1)).date(), datetime.min.time())
    return db.replace_calendar_events(start, end, read_events(start, end))
