"""
Meeting transcripts as a source, from any number of places.

Configured in settings.toml as a list, one entry per place:

    [[sources.transcripts]]
    kind = "google_drive"            # Google Meet transcripts and Gemini notes
    account = "you@work.com"         # connected with `python main.py drive-connect`

    [[sources.transcripts]]
    kind = "folder"                  # any synced folder: iCloud, Dropbox, OneDrive,
    path = "~/Dropbox/Transcripts"   # Drive for Desktop, a Zoom export folder

Folders are read for .txt, .md, .vtt, .srt and .docx files. Each file is
stored once and again only when it changes, with secrets masked, and is
matched to the calendar meeting it records (by the date in its name or when
it was created, then by title).
"""

from __future__ import annotations

import logging
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional
from xml.etree import ElementTree

from capture.screen_text import redact

log = logging.getLogger("retra")

MAX_TEXT_CHARS = 1_000_000
FOLDER_SUFFIXES = {".txt", ".md", ".vtt", ".srt", ".docx"}
MAX_FOLDER_FILES = 2000
DRIVE_QUERY = ("(name contains 'Transcript' or name contains 'transcript' or name contains 'Notes by Gemini')"
               " and (mimeType = 'application/vnd.google-apps.document' or mimeType = 'text/plain'"
               " or mimeType = 'text/vtt')")
FIRST_SYNC_DAYS = 90
# How far a transcript's time can be from its meeting's start.
NAMED_TIME_SLACK = timedelta(minutes=30)
CREATED_AFTER_START = timedelta(hours=4)

_NAME_TIME_RE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:[ T_]+(\d{1,2})[:.h](\d{2}))?"
                           r"(?:\s*(?:GMT|UTC)\s*([+-])(\d{1,2}):?(\d{2})?|\s*(?:GMT|UTC)\b)?")
_CUE_TIME_RE = re.compile(r"^\s*(\d+\s*$|[\d:.,]+\s*-->\s*[\d:.,]+.*$|WEBVTT.*$|NOTE\b.*$)")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")


# ── Reading files ────────────────────────────────────────────────

def _cues_to_text(raw: str) -> str:
    """Drop WEBVTT/SRT cue numbers and timings, keep the spoken lines."""
    return "\n".join(line for line in raw.splitlines() if line.strip() and not _CUE_TIME_RE.match(line))


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    return "\n".join("".join(t.text or "" for t in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p"))


def file_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        return _docx_text(path)
    raw = path.read_text(errors="replace")
    return _cues_to_text(raw) if path.suffix.lower() in (".vtt", ".srt") else raw


def name_time(name: str) -> Optional[datetime]:
    """A date (and time) written in a file name, e.g. Meet's
    'Standup - 2026/12/04 10:00 GMT+05:30 - Transcript', in local time. A
    time with a GMT/UTC offset is converted; one without is taken as local."""
    m = _NAME_TIME_RE.search(name)
    if not m:
        return None
    y, mo, d, h, mi, sign, oh, om = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0))
    except ValueError:
        return None
    if h is not None and (sign or re.search(r"\b(GMT|UTC)\b", m.group(0))):
        offset = timedelta(hours=int(oh or 0), minutes=int(om or 0)) * (-1 if sign == "-" else 1)
        dt = dt.replace(tzinfo=timezone(offset)).astimezone().replace(tzinfo=None)
    return dt


def name_has_time(name: str) -> bool:
    """Whether a file name gives a time of day, not just a date (00:00 counts)."""
    m = _NAME_TIME_RE.search(name)
    return bool(m and m.group(4) is not None)


def _title(name: str) -> str:
    stem = re.sub(r"\.(txt|md|vtt|srt|docx)$", "", name, flags=re.I)
    stem = re.sub(r"\s*-\s*(Transcript|Notes by Gemini)\s*$", "", stem, flags=re.I)
    stem = re.sub(r"\b(GMT|UTC)\s*[+-]\d{1,2}(:?\d{2})?\b|\b(GMT|UTC)\b", "", _NAME_TIME_RE.sub("", stem))
    return re.sub(r"\s+", " ", stem).strip(" -_()") or name


# ── Sources ──────────────────────────────────────────────────────

def source_key(cfg: dict) -> str:
    if cfg.get("kind") == "google_drive":
        return f"drive:{str(cfg.get('account', '')).lower()}"
    if cfg.get("kind") == "folder":
        return f"folder:{Path(str(cfg.get('path', ''))).expanduser().resolve()}"
    raise ValueError(f"unknown transcript source kind: {cfg.get('kind')!r} (use 'google_drive' or 'folder')")


def _folder_files(cfg: dict, since: Optional[datetime]) -> Iterator[dict]:
    root = Path(str(cfg["path"])).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"transcript folder not found: {root}")
    seen = 0
    for p in sorted(root.rglob("*")):
        if p.suffix.lower() not in FOLDER_SUFFIXES or not p.is_file() or p.name.startswith("."):
            continue
        seen += 1
        if seen > MAX_FOLDER_FILES:
            log.warning(f"Transcript folder {root} has over {MAX_FOLDER_FILES} files; reading the first ones")
            return
        st = p.stat()
        modified = datetime.fromtimestamp(st.st_mtime)
        if since and modified <= since:
            continue
        created = datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime))
        yield {"file_id": str(p.relative_to(root)), "name": p.name, "url": p.as_uri(),
               "created": created, "modified": modified, "read": lambda p=p: file_text(p)}


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _drive_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def _drive_files(cfg: dict, since: Optional[datetime], drive_factory) -> Iterator[dict]:
    drive = drive_factory(cfg["account"])
    after = _rfc3339(since or datetime.now() - timedelta(days=FIRST_SYNC_DAYS))
    for f in drive.files(cfg.get("query") or DRIVE_QUERY, modified_after=after):
        yield {"file_id": f["id"], "name": f["name"], "url": f.get("webViewLink"),
               "created": _drive_time(f["createdTime"]), "modified": _drive_time(f["modifiedTime"]),
               "read": lambda f=f: drive.text(f)}


def _default_drive(account: str):
    from capture.google_drive import Drive
    return Drive(account)


# ── Matching to meetings ─────────────────────────────────────────

def _words(text: str) -> set[str]:
    return set(_WORD_RE.findall(text.lower()))


def match_event(db, title: str, named: Optional[datetime], created: datetime,
                timed: Optional[bool] = None) -> Optional[str]:
    """The calendar event a transcript records: near the time in its name,
    else one that started up to CREATED_AFTER_START before the file was
    created. Ties go to the closest title, then the closest time. `timed`
    says the name gave a time of day (default: a time other than 00:00)."""
    if timed is None:
        timed = bool(named and (named.hour or named.minute))
    if named and timed:
        lo, hi, anchor = named - NAMED_TIME_SLACK, named + NAMED_TIME_SLACK, named
    else:
        lo, hi, anchor = created - CREATED_AFTER_START, created + timedelta(minutes=5), created
    words = _words(title)
    best, best_key = None, None
    for e in db.get_calendar_events(lo - timedelta(hours=8), hi):
        start = datetime.fromisoformat(e["start"])
        if e.get("all_day") or not (lo <= start <= hi):
            continue
        if named and not timed and start.date() != named.date():
            continue
        overlap = len(words & _words(e["title"]))
        key = (-overlap, abs((start - anchor).total_seconds()))
        if best_key is None or key < best_key:
            best, best_key = e["event_id"], key
    return best


# ── Sync ─────────────────────────────────────────────────────────

def sync_transcripts(db, sources: list[dict], should_stop: Callable[[], bool] = lambda: False,
                     drive_factory=_default_drive, retention_days: int = 0) -> int:
    """Store new and changed transcripts from every source, skipping any
    older than `retention_days` (0 keeps all). Returns how many."""
    saved = 0
    cutoff = datetime.now() - timedelta(days=retention_days) if retention_days > 0 else None
    for cfg in sources:
        if should_stop():
            break
        try:
            key = source_key(cfg)
            drive = cfg.get("kind") == "google_drive"
            # Drive is asked only for files changed since its last complete
            # scan; a folder is listed whole (a file copied in keeps its old date).
            if drive:
                after = db.transcript_cursor(key)
                if cutoff and (after is None or after < cutoff):
                    after = cutoff
                files = _drive_files(cfg, after, drive_factory)
            else:
                files = _folder_files(cfg, None)
            newest, complete, first_failed = None, True, None
            for f in files:
                if should_stop():
                    complete = False
                    break
                newest = max(newest or f["modified"], f["modified"])
                if db.transcript_modified(f"{key}#{f['file_id']}") == f["modified"].isoformat():
                    continue
                title, named = _title(f["name"]), name_time(f["name"])
                if cutoff and (named or f["created"]) < cutoff:
                    continue
                try:
                    text = redact(f["read"]() or "")[:MAX_TEXT_CHARS]
                except Exception as e:
                    # One unreadable file mustn't hold up the rest; it's tried again next sync.
                    log.warning(f"Couldn't read transcript {f['name']} from {key}: {e}")
                    first_failed = min(first_failed or f["modified"], f["modified"])
                    continue
                if not text.strip():
                    continue
                db.save_transcript({
                    "id": f"{key}#{f['file_id']}", "source": key, "file_id": f["file_id"],
                    "title": title, "file_name": f["name"], "url": f["url"],
                    "started_at": (named or f["created"]).isoformat(timespec="seconds"),
                    "created": f["created"].isoformat(timespec="seconds"),
                    "modified": f["modified"].isoformat(),
                    "event_id": match_event(db, title, named, f["created"], name_has_time(f["name"])),
                    "text": text, "synced_at": datetime.now().isoformat(timespec="seconds"),
                })
                saved += 1
            # Move the cursor only after a whole scan: Drive lists newest
            # first, so a cursor from a partial scan would skip older files.
            # A file that failed to read keeps the cursor just before it.
            if drive and complete and newest:
                cursor = newest if first_failed is None else first_failed - timedelta(microseconds=1)
                old = db.transcript_cursor(key)
                if old is None or cursor > old:
                    db.set_transcript_cursor(key, cursor)
        except Exception as e:
            log.warning(f"Transcript sync failed for {cfg.get('kind')} {cfg.get('account') or cfg.get('path')}: {e}")
    rematch(db)
    return saved


def rematch(db, days: int = 30):
    """Match transcripts stored before their meeting was synced, or whose
    meeting moved (a moved event gets a new id)."""
    for t in db.unmatched_transcripts(datetime.now() - timedelta(days=days)):
        named = name_time(t["file_name"])
        if event_id := match_event(db, t["title"], named, datetime.fromisoformat(t["created"]),
                                   name_has_time(t["file_name"])):
            db.set_transcript_event(t["id"], event_id)
