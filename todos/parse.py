"""
Reading a todo typed in one line: what it is, which day, and maybe a time
and how long.

    Read multi-hop research paper @2pm            today at 14:00
    Call Pietro tomorrow at 10:30 for 15m          tomorrow 10:30-10:45
    Review RFC friday                              Friday, no time
    Stretch in 20m                                 20 minutes from now
    Ship the release @9am mon                      Monday at 09:00

A time without a day is today, unless it's over an hour gone (then it's
tomorrow). A bare number is never a time ("read 3 papers"): it needs am/pm,
a colon, or "@"/"at" in front.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

WEEKDAYS = {name: i for i, names in enumerate((
    ("monday", "mon"), ("tuesday", "tue", "tues"), ("wednesday", "wed"), ("thursday", "thu", "thur", "thurs"),
    ("friday", "fri"), ("saturday", "sat"), ("sunday", "sun"))) for name in names}

_UNIT = r"(m|min|mins|minutes?|h|hr|hrs|hours?)"
_DURATION_RE = re.compile(rf"\bfor\s+(\d+(?:\.\d+)?)\s*{_UNIT}\b", re.I)
_IN_RE = re.compile(rf"\bin\s+(\d+(?:\.\d+)?)\s*{_UNIT}\b", re.I)
_TIME_RE = re.compile(
    r"(?:(?P<mark>@|\bat\s+)\s*(?P<h1>\d{1,2})(?::(?P<m1>\d{2}))?\s*(?P<ap1>am|pm)?"
    r"|\b(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<ap2>am|pm)"
    r"|\b(?P<h3>\d{1,2}):(?P<m3>\d{2}))\b", re.I)
_DAY_RE = re.compile(r"\b(?:on\s+)?(?P<word>today|tonight|tomorrow|tmrw|tmr|tom|(?:next\s+)?(?:"
                     + "|".join(sorted(WEEKDAYS, key=len, reverse=True)) + r")|\d{4}-\d{2}-\d{2})\b", re.I)


@dataclass
class Parsed:
    text: str
    day: date
    due: Optional[datetime] = None
    minutes: Optional[int] = None


def _minutes(value: str, unit: str) -> int:
    n = float(value)
    return round(n * 60) if unit.lower().startswith("h") else round(n)


def _day(word: str, today: date) -> Optional[date]:
    w = word.lower()
    if w in ("today", "tonight"):
        return today
    if w in ("tomorrow", "tmrw", "tmr", "tom"):
        return today + timedelta(days=1)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", w):
        try:
            return date.fromisoformat(w)
        except ValueError:
            return None
    nxt = w.startswith("next")
    target = WEEKDAYS[w.split()[-1]]
    ahead = (target - today.weekday()) % 7
    if nxt and ahead == 0:
        ahead = 7  # "next tue" on a Tuesday; otherwise the coming one
    return today + timedelta(days=ahead)


def _cut(text: str, m: re.Match) -> str:
    return text[:m.start()] + " " + text[m.end():]


def parse(line: str, now: Optional[datetime] = None) -> Parsed:
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    text, day, due, minutes = line, None, None, None

    if m := _DURATION_RE.search(text):
        minutes = _minutes(m.group(1), m.group(2))
        text = _cut(text, m)
    if m := _IN_RE.search(text):
        due = now + timedelta(minutes=_minutes(m.group(1), m.group(2)))
        day = due.date()
        text = _cut(text, m)
    if m := _DAY_RE.search(text):
        if (d := _day(re.sub(r"^on\s+", "", m.group("word"), flags=re.I), now.date())) is not None:
            day = d
            text = _cut(text, m)
    if due is None and (m := _TIME_RE.search(text)):
        h = int(m.group("h1") or m.group("h2") or m.group("h3"))
        mi = int(m.group("m1") or m.group("m2") or m.group("m3") or 0)
        ap = (m.group("ap1") or m.group("ap2") or "").lower()
        if ap == "pm" and h < 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
        elif not ap and m.group("mark") and 1 <= h <= 7:
            h += 12  # "@3" means 3pm: nobody plans a todo for 3am
        if h < 24 and mi < 60:
            explicit_day = day is not None
            day = day or now.date()
            due = datetime.combine(day, datetime.min.time()).replace(hour=h, minute=mi)
            if not explicit_day and due < now - timedelta(hours=1):
                due += timedelta(days=1)
                day = due.date()
            text = _cut(text, m)

    text = re.sub(r"\s+", " ", text).strip(" -–,;:")
    return Parsed(text=text or line.strip(), day=day or now.date(), due=due, minutes=minutes)
