"""
Todos: add one in a line, see today's, tick them off.

A todo with a time also becomes an event in the calendar set in
[todos] calendar (config/settings.local.toml), with an alert
`reminder_minutes` before, so Calendar reminds you on every device. Without
a calendar, or if the event couldn't be made, the menubar reminds you.
Dropping a todo or moving its time moves its event too; finishing it keeps
the event (it happened).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Optional, Protocol

from config.settings import get_settings
from todos.parse import parse

log = logging.getLogger("retra")

EVENT_MARK = "retra-todo:"


class Calendar(Protocol):
    def add(self, title: str, start: datetime, end: datetime, todo_id: int) -> str: ...
    def move(self, item_id: str, start: datetime, end: datetime): ...
    def remove(self, item_id: str): ...


class MacCalendar:
    """Events in macOS Calendar (Google and iCloud accounts sync from there)."""

    def __init__(self, name: str, reminder_minutes: int):
        self.name, self.reminder_minutes = name, reminder_minutes

    def add(self, title, start, end, todo_id):
        from capture.calendar import add_event
        return add_event(self.name, title, start, end, self.reminder_minutes,
                         notes=f"Added from Retra todos ({EVENT_MARK}{todo_id})")

    def move(self, item_id, start, end):
        from capture.calendar import move_event
        move_event(item_id, start, end)

    def remove(self, item_id):
        from capture.calendar import remove_event
        remove_event(item_id)


def default_calendar() -> Optional[Calendar]:
    cfg = get_settings().todos
    return MacCalendar(cfg.calendar, cfg.reminder_minutes) if cfg.calendar else None


def is_todo_event(event: dict) -> bool:
    return EVENT_MARK in (event.get("notes") or "")


def _span(todo: dict) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(todo["due_at"])
    return start, start + timedelta(minutes=todo["minutes"] or get_settings().todos.default_minutes)


def _make_event(db, todo: dict, calendar: Optional[Calendar]):
    if not calendar or not todo.get("due_at"):
        return
    try:
        item = calendar.add(todo["text"], *_span(todo), todo_id=todo["id"])
        db.update_todo(todo["id"], calendar_item=item, calendar_error=None)
    except Exception as e:
        log.warning(f"Couldn't add todo #{todo['id']} to the calendar: {e}")
        db.update_todo(todo["id"], calendar_error=str(e)[:300])


def add(db, line: str, now: Optional[datetime] = None, calendar: Optional[Calendar] = None,
        source: str = "manual", suggestion_ref: Optional[str] = None) -> dict:
    """Add a todo from one typed line. Returns the stored todo."""
    p = parse(line, now)
    tid = db.add_todo(p.text, p.day, p.due, p.minutes, source=source, suggestion_ref=suggestion_ref)
    _make_event(db, db.get_todo(tid), calendar)
    return db.get_todo(tid)


def set_done(db, todo_id: int, done: bool = True) -> Optional[dict]:
    """Tick a todo off, or back on."""
    todo = db.get_todo(todo_id)
    if not todo:
        return None
    db.update_todo(todo_id, status="done" if done else "open",
                   done_at=datetime.now().isoformat(timespec="seconds") if done else None)
    return db.get_todo(todo_id)


def drop(db, todo_id: int, calendar: Optional[Calendar] = None) -> Optional[dict]:
    """Not doing it: gone from the list, and its event from the calendar."""
    todo = db.get_todo(todo_id)
    if not todo:
        return None
    if todo.get("calendar_item") and calendar:
        try:
            calendar.remove(todo["calendar_item"])
        except Exception as e:
            log.warning(f"Couldn't remove todo #{todo_id}'s event: {e}")
    db.update_todo(todo_id, status="dropped", done_at=datetime.now().isoformat(timespec="seconds"),
                   calendar_item=None)
    return db.get_todo(todo_id)


def move_to(db, todo_id: int, day: date, calendar: Optional[Calendar] = None) -> Optional[dict]:
    """Plan it for another day (keeping its time of day, if it has one)."""
    todo = db.get_todo(todo_id)
    if not todo:
        return None
    due = None
    if todo.get("due_at"):
        due = datetime.combine(day, datetime.fromisoformat(todo["due_at"]).time())
    db.update_todo(todo_id, day=day.isoformat(), due_at=due.isoformat(timespec="minutes") if due else None,
                   reminded_at=None)
    todo = db.get_todo(todo_id)
    if due and calendar:
        if todo.get("calendar_item"):
            try:
                calendar.move(todo["calendar_item"], *_span(todo))
            except Exception as e:
                log.warning(f"Couldn't move todo #{todo_id}'s event: {e}")
        else:
            _make_event(db, todo, calendar)
    return db.get_todo(todo_id)


def due_reminders(db, now: Optional[datetime] = None) -> list[dict]:
    """Open timed todos with no calendar event whose reminder time has come
    (the menubar shows these itself), each returned once."""
    now = now or datetime.now()
    lead = timedelta(minutes=get_settings().todos.reminder_minutes)
    out = []
    for t in db.todos_for_day(now.date()):
        if t["status"] != "open" or not t["due_at"] or t["calendar_item"] or t["reminded_at"]:
            continue
        due = datetime.fromisoformat(t["due_at"])
        if due - lead <= now <= due + timedelta(minutes=30):
            db.update_todo(t["id"], reminded_at=now.isoformat(timespec="seconds"))
            out.append(t)
    return out


def today(db, now: Optional[datetime] = None) -> list[dict]:
    return db.todos_for_day((now or datetime.now()).date())
