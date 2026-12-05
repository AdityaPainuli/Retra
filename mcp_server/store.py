"""
Read-only data access for the MCP server.

The capture daemon writes to the DB continuously, so everything here opens
SQLite with mode=ro and never runs the schema/migration step. Durations come
from gaps between consecutive window_events rows, using the same rules as the
attribution pass, so numbers line up with the dashboard's project view.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

from config.settings import DB_PATH, get_settings
from export.attribution import attribute_projects, event_seconds
from storage.database import Database
from storage.models import WindowEvent

PRIVATE = "[private]"

# Paging: list tools take `offset` and return `has_more` / `next_offset`. A
# search ranks at most MAX_RESULTS matches; past that, narrow since/until.
MAX_RESULTS = 1000


def page(items: list, offset: int, limit: int) -> tuple[list, dict]:
    """One page of `items` plus the paging fields every list tool returns."""
    offset = max(0, min(offset, MAX_RESULTS))
    more = len(items) > offset + limit
    return items[offset:offset + limit], {"offset": offset, "has_more": more,
                                          "next_offset": offset + limit if more else None}


class ReadOnlyDatabase(Database):
    """Database that opens SQLite read-only and skips schema creation."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._persistent_conn = None
        self._has_project_hint: Optional[bool] = None
        if not Path(self.db_path).exists():
            raise FileNotFoundError(f"Retra database not found at {self.db_path}")
        # as_uri() percent-encodes '#' and '?', which would otherwise end the
        # filename early and drop mode=ro.
        self._uri = Path(self.db_path).resolve().as_uri() + "?mode=ro"

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self._uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        try:
            yield conn
        finally:
            conn.close()

    def _get_persistent_conn(self):
        raise PermissionError("Retra MCP server is read-only")

    def get_events_between(self, start: datetime, end: datetime) -> list[WindowEvent]:
        with self._conn() as conn:
            # Migrations never run here, so pre-upgrade DBs may lack this column.
            if self._has_project_hint is None:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(window_events)")}
                self._has_project_hint = "project_hint" in cols
            hint_col = "project_hint" if self._has_project_hint else "NULL AS project_hint"
            rows = conn.execute(f"""
                SELECT id, timestamp, app_name, window_title, category,
                       bundle_id, url, is_idle, {hint_col}
                FROM window_events
                WHERE timestamp >= ? AND timestamp < ?
                ORDER BY timestamp ASC
            """, (start.isoformat(), end.isoformat())).fetchall()
        return self.credit_agent_time([
            WindowEvent(
                id=r["id"],
                timestamp=datetime.fromisoformat(r["timestamp"]),
                app_name=r["app_name"],
                window_title=r["window_title"] or "",
                category=r["category"],
                bundle_id=r["bundle_id"],
                url=r["url"],
                is_idle=bool(r["is_idle"]),
                project_hint=r["project_hint"],
            )
            for r in rows
        ])

    def get_latest_event(self) -> Optional[WindowEvent]:
        with self._conn() as conn:
            r = conn.execute(
                "SELECT timestamp, app_name, is_idle FROM window_events "
                "ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
        if r is None:
            return None
        return WindowEvent(
            timestamp=datetime.fromisoformat(r["timestamp"]),
            app_name=r["app_name"], window_title="", category="",
            is_idle=bool(r["is_idle"]),
        )

    def fts_ready(self, fts: str, table: str) -> bool:
        """Whether a full-text index exists and matches its table. The daemon
        builds and repairs indexes; this reader only checks."""
        from storage.database import fts_in_sync
        try:
            with self._conn() as conn:
                return fts_in_sync(conn, fts, table)
        except sqlite3.Error:
            return False

    def search_window_events(self, match: str, start: datetime, end: datetime) -> dict[int, float]:
        """Event ids whose window title or URL match, with their bm25 score
        (lower is better)."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT e.id, bm25(window_events_fts) AS score
                FROM window_events_fts
                JOIN window_events e ON e.id = window_events_fts.rowid
                WHERE window_events_fts MATCH ? AND e.timestamp >= ? AND e.timestamp < ?
            """, (match, start.isoformat(), end.isoformat())).fetchall()
        return {r["id"]: r["score"] for r in rows}

    def search_url_events(self, pattern: str, start: datetime, end: datetime,
                          limit: int, match: Optional[str] = None) -> list[dict]:
        """Matching pages grouped by domain + title, with private rows dropped
        before they are merged (grouping also by app so blocked apps can be
        filtered per row). With `match`, uses the full-text index and ranks
        by bm25; otherwise a LIKE `pattern`, newest first."""
        if match:
            # MATERIALIZED: bm25() can't run once SQLite folds this into the GROUP BY.
            cte = """WITH hits AS MATERIALIZED (
                         SELECT u.*, bm25(url_events_fts) AS score FROM url_events_fts
                         JOIN url_events u ON u.id = url_events_fts.rowid
                         WHERE url_events_fts MATCH ? AND u.timestamp >= ? AND u.timestamp < ?)"""
            source, where, order = "hits", "", "MIN(score), last_seen DESC"
            params = [match, start.isoformat(), end.isoformat()]
        else:
            cte, source = "", "url_events"
            where = " AND (url LIKE ? ESCAPE '\\' OR page_title LIKE ? ESCAPE '\\')"
            params, order = [], "last_seen DESC"
        with self._conn() as conn:
            rows = conn.execute(f"""{cte}
                SELECT domain, page_title, app_name, MAX(url) AS url,
                       SUM(duration_seconds) AS seconds,
                       MAX(timestamp) AS last_seen
                FROM {source}
                WHERE timestamp >= ? AND timestamp < ?{where}
                GROUP BY domain, page_title, app_name
                ORDER BY {order}
                LIMIT ?
            """, (*params, start.isoformat(), end.isoformat(),
                  *([] if match else [pattern, pattern]), limit * 5)).fetchall()

        merged: dict[tuple, dict] = {}
        for r in rows:
            if is_private(r["app_name"], r["page_title"] or "", r["url"] or ""):
                continue
            m = merged.setdefault((r["domain"], r["page_title"]), {
                "domain": r["domain"], "page_title": r["page_title"], "url": r["url"],
                "seconds": 0, "last_seen": r["last_seen"],
            })
            m["seconds"] += r["seconds"] or 0
            m["last_seen"] = max(m["last_seen"], r["last_seen"])
        # Dict order follows the query's ranking.
        return list(merged.values())[:limit]

    def search_screen_text(self, match: str, start: datetime, end: datetime,
                           limit: int) -> list[dict]:
        """Full-text search over the (already redacted) text read from
        screenshots, best matches first."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT s.timestamp, s.app_name, s.window_title,
                       snippet(screen_text_fts, 0, ?, ?, '…', 24) AS snippet
                FROM screen_text_fts
                JOIN screenshots s ON s.id = screen_text_fts.rowid
                WHERE screen_text_fts MATCH ? AND s.timestamp >= ? AND s.timestamp < ?
                ORDER BY bm25(screen_text_fts), s.id DESC
                LIMIT ?
            """, (HL_START, HL_END, match, start.isoformat(), end.isoformat(), limit * 3)).fetchall()
        return [dict(r) for r in rows if not is_private(r["app_name"], r["window_title"] or "")][:limit]

    def _has_column(self, table: str, column: str) -> bool:
        """Whether the daemon has added a column yet (this reader skips migrations)."""
        with self._conn() as conn:
            return any(r["name"] == column for r in conn.execute(f"PRAGMA table_info({table})"))

    def get_agent_sessions(self, start: datetime, end: datetime, limit: int,
                           project: Optional[str] = None) -> list[dict]:
        """Coding agent sessions active in [start, end), most recent first.
        `project` matches a case-insensitive substring of the project, the
        folder, or the repo's code-host name (folder "daylens", repo "Retra")."""
        sql = "SELECT * FROM agent_sessions WHERE ended_at >= ? AND started_at < ?"
        params: list = [start.isoformat(), end.isoformat()]
        if project:
            like = "%" + project.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            fields = ["project", "cwd"] + (["repo"] if self._has_column("agent_sessions", "repo") else [])
            sql += " AND (" + " OR ".join(f"lower(coalesce({f}, '')) LIKE ? ESCAPE '\\'" for f in fields) + ")"
            params += [like] * len(fields)
        with self._conn() as conn:
            rows = conn.execute(sql + " ORDER BY ended_at DESC, session_id LIMIT ?", (*params, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_agent_prompts(self, session_id: str, limit: int) -> list[dict]:
        """The session's last `limit` prompts, oldest first."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT timestamp, text FROM agent_messages
                WHERE session_id = ? AND kind = 'prompt'
                ORDER BY id DESC LIMIT ?
            """, (session_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_agent_turns(self, session_id: str, start: Optional[datetime], end: datetime) -> list[dict]:
        """The session's prompts and recaps in [start, end), oldest first."""
        sql = "SELECT timestamp, kind, text FROM agent_messages WHERE session_id = ? AND timestamp < ?"
        params: list = [session_id, end.isoformat()]
        if start is not None:
            sql += " AND timestamp >= ?"
            params.append(start.isoformat())
        with self._conn() as conn:
            rows = conn.execute(sql + " ORDER BY timestamp, id", params).fetchall()
        return [dict(r) for r in rows]

    def get_commits(self, start: datetime, end: datetime, limit: int, project: Optional[str] = None,
                    match: Optional[str] = None) -> list[dict]:
        """Commits in [start, end), newest first, or best match first when
        `match` (an FTS5 query) is given. `project` matches a substring of the
        project, the repo's code-host name or the repo's folder."""
        sql = "SELECT c.* FROM git_commits c"
        params: list = []
        if match:
            sql += " JOIN git_commits_fts f ON f.rowid = c.rowid AND git_commits_fts MATCH ?"
            params.append(match)
        sql += " WHERE c.committed_at >= ? AND c.committed_at < ?"
        params += [start.isoformat(), end.isoformat()]
        if project:
            like = "%" + project.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql += " AND (" + " OR ".join(f"lower(coalesce(c.{f}, '')) LIKE ? ESCAPE '\\'"
                                          for f in ("project", "repo", "repo_path")) + ")"
            params += [like] * 3
        sql += " ORDER BY " + ("bm25(git_commits_fts), " if match else "") + "c.committed_at DESC LIMIT ?"
        with self._conn() as conn:
            rows = conn.execute(sql, (*params, limit)).fetchall()
        return [dict(r) for r in rows]

    def get_repo_commits(self, start: datetime, end: datetime, limit: int, repo_path: str,
                         repo: Optional[str] = None) -> list[dict]:
        """Commits in [start, end) from one repository, newest first: the
        checkout at `repo_path`, or any clone or worktree with code-host name
        `repo`. Filtered in SQL so other repos can't crowd out the limit."""
        sql = "SELECT * FROM git_commits WHERE committed_at >= ? AND committed_at < ? AND (repo_path = ?"
        params: list = [start.isoformat(), end.isoformat(), repo_path]
        if repo:
            sql += " OR lower(coalesce(repo, '')) = ?"
            params.append(repo.lower())
        with self._conn() as conn:
            rows = conn.execute(sql + ") ORDER BY committed_at DESC LIMIT ?", (*params, limit)).fetchall()
        return [dict(r) for r in rows]

    def search_agent_messages(self, match: str, start: datetime, end: datetime,
                              limit: int) -> list[dict]:
        """Full-text search over session prompts and recaps, best first."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT m.timestamp, m.kind, s.session_id, s.title, s.project, s.cwd, s.branch,
                       snippet(agent_messages_fts, 0, ?, ?, '…', 24) AS snippet
                FROM agent_messages_fts
                JOIN agent_messages m ON m.id = agent_messages_fts.rowid
                JOIN agent_sessions s ON s.session_id = m.session_id
                WHERE agent_messages_fts MATCH ? AND m.timestamp >= ? AND m.timestamp < ?
                ORDER BY bm25(agent_messages_fts), m.id DESC
                LIMIT ?
            """, (HL_START, HL_END, match, start.isoformat(), end.isoformat(), limit * 3)).fetchall()
        return [dict(r) for r in rows if not session_is_private(r)][:limit]


def session_is_private(session) -> bool:
    """A session whose folder, project, repo or title matches the blocklist."""
    keys = set(session.keys())
    hay = " ".join(str(session[k] or "") for k in ("cwd", "project", "repo", "title") if k in keys)
    return redact_text(hay) != hay


def commit_is_private(c: dict) -> bool:
    """A commit whose repository folder, project or repo name matches the blocklist."""
    hay = " ".join(str(c.get(k) or "") for k in ("repo_path", "project", "repo"))
    return redact_text(hay) != hay


_URL_RE = re.compile(r"\bhttps?://[^\s<>\"')\]]+", re.I)


def strip_url_params(text: Optional[str]) -> Optional[str]:
    """Every URL in `text` without its query and fragment (meeting links
    carry passwords there, e.g. Zoom's ?pwd=)."""
    if not text:
        return text
    return _URL_RE.sub(lambda m: m.group(0).split("?", 1)[0].split("#", 1)[0], text)


def event_is_private(e: Optional[dict]) -> bool:
    """An event whose title, calendar, place, link, notes, organizer or any
    attendee matches the blocklist."""
    if not e:
        return False
    hay = " ".join(str(e.get(k) or "") for k in
                   ("title", "calendar", "location", "join_url", "notes", "organizer", "attendees"))
    return redact_text(hay) != hay


def event_notes(e: dict) -> Optional[str]:
    """The event's full notes as agents may see them (links without
    parameters, blocked lines removed)."""
    return redact_text(strip_url_params(e.get("notes"))) if e.get("notes") else None


def event_matches(e: dict, person: Optional[str] = None, query: Optional[str] = None) -> bool:
    """`person` in the organizer's or an attendee's name or email; `query` in
    the title or the full notes. A private event never matches a filter."""
    if (person or query) and event_is_private(e):
        return False
    if person:
        p = person.lower()
        people = json.loads(e.get("attendees") or "[]") + ([json.loads(e["organizer"])] if e.get("organizer") else [])
        if not any(p in (x.get("name") or "").lower() or p in (x.get("email") or "").lower() for x in people):
            return False
    if query:
        q = query.lower()
        if q not in e["title"].lower() and q not in (event_notes(e) or "").lower():
            return False
    return True


def meeting_view(e: dict, with_notes: bool = True) -> dict:
    """A calendar event as agents see it. A private event (event_is_private)
    keeps only its time."""
    base = {"start": e["start"][:16].replace("T", " "), "end": e["end"][:16].replace("T", " ")}
    if event_is_private(e):
        return {**base, "title": PRIVATE}
    people = json.loads(e.get("attendees") or "[]")
    organizer = json.loads(e["organizer"]) if e.get("organizer") else None
    out = {
        **base,
        "title": e["title"],
        "calendar": e.get("calendar"),
        "all_day": bool(e.get("all_day")),
        "my_status": e.get("my_status"),
        "organizer": (organizer.get("name") or organizer.get("email")) if organizer else None,
        "attendees": [{"name": p.get("name"), "email": p.get("email"), "status": p.get("status")}
                      for p in people if not p.get("me")],
        "join_url": strip_url_params(e.get("join_url")),
        "location": strip_url_params(e.get("location")),
    }
    if with_notes and (notes := event_notes(e)):
        out["notes"] = short(notes, 600)
    return out


def transcript_is_private(t: dict, event: Optional[dict] = None) -> bool:
    """A transcript whose source, id (a folder file's path under its root),
    title, file name or link matches the blocklist, or whose matched meeting
    is private. A matched meeting that's gone (deleted, or purged) counts as
    private until the transcript is matched again: it may have been blocked."""
    hay = " ".join(str(t.get(k) or "") for k in ("source", "id", "title", "file_name", "url"))
    if redact_text(hay) != hay:
        return True
    return event_is_private(event) if event else bool(t.get("event_id"))


_PART_RE = re.compile(r"[?&]part=\d+$")


def source_is_private(db, ref: Optional[str]) -> bool:
    """Whether a retra:// source a commitment cites is blocked now. A
    source that's gone (deleted, or past retention) doesn't hide it."""
    if not ref or not ref.startswith("retra://"):
        return False
    kind, _, rest = ref[len("retra://"):].partition("/")
    rest = _PART_RE.sub("", rest)
    if kind == "transcript":
        t = db.get_transcript(rest)
        if not t:
            return False
        event = db.get_calendar_events_by_id([t["event_id"]]).get(t["event_id"]) if t.get("event_id") else None
        return transcript_is_private(t, event)
    if kind == "event":
        e = db.get_calendar_events_by_id([rest]).get(rest)
        return bool(e) and event_is_private(e)
    with db._conn() as conn:
        if kind == "session":
            r = conn.execute("SELECT cwd, project, repo, title FROM agent_sessions WHERE session_id = ?",
                             (rest.split("?", 1)[0],)).fetchone()
            return bool(r) and session_is_private(dict(r))
        if kind == "screen" and rest.isdigit():
            r = conn.execute("SELECT app_name, window_title FROM screenshots WHERE id = ?", (int(rest),)).fetchone()
            return bool(r) and is_private(r["app_name"], r["window_title"] or "")
    return False


def commitment_is_private(db, c: dict, evidence: list[dict]) -> bool:
    """A commitment naming a blocked app or URL, or backed by any source
    that's blocked now (the blocklist may be newer than the ledger)."""
    if any((redact_text(c.get(k)) or "") != (c.get(k) or "") for k in ("who", "what", "due_text")):
        return True
    return any(source_is_private(db, e.get("source_ref")) for e in evidence)


def visible_transcript_id(event: dict, t: Optional[dict]) -> Optional[str]:
    """The transcript id to show on a meeting, if both are visible."""
    return t["id"] if t and not transcript_is_private(t, event) else None


def db_path() -> Path:
    return Path(os.environ.get("RETRA_DB_PATH") or DB_PATH)


_db: Optional[ReadOnlyDatabase] = None


def get_db() -> ReadOnlyDatabase:
    global _db
    if _db is None:
        _db = ReadOnlyDatabase(db_path())
    return _db


# ── Privacy ──────────────────────────────────────────────────────

def is_private(app: str, title: str = "", url: str = "") -> bool:
    privacy = get_settings().privacy
    if title == "[blocked]":
        return True
    app_l = (app or "").lower()
    if any(b.lower() in app_l for b in privacy.blocked_apps):
        return True
    hay = f"{title or ''} {url or ''}".lower()
    return any(p.lower() in hay for p in privacy.blocked_url_patterns)


# Snippet highlight markers. Control characters, so privacy patterns can be
# matched on the plain text before they become visible [brackets].
HL_START, HL_END = "\x02", "\x03"


def redact_highlighted(text: str) -> str:
    """redact_text for a highlighted snippet: lines are judged without the
    markers (so "[chase].com" can't slip past "chase.com"), then the markers
    are shown as [brackets]."""
    kept, removed = [], 0
    for line in text.splitlines():
        plain = line.replace(HL_START, "").replace(HL_END, "")
        if redact_text(plain) != plain:
            removed += 1
        else:
            kept.append(line.replace(HL_START, "[").replace(HL_END, "]"))
    if removed:
        kept.append(f"[{removed} line(s) hidden by privacy settings]")
    return "\n".join(kept)


def redact_text(text: Optional[str]) -> Optional[str]:
    """Drop lines of saved prose (AI reflections, notes, wiki pages) that
    mention a blocked app or URL pattern. These were written before the
    current blocklist may have existed, so they can't be filtered per event."""
    if not text:
        return text
    privacy = get_settings().privacy
    terms = [t.lower() for t in privacy.blocked_apps + privacy.blocked_url_patterns if t]
    terms.append("[blocked]")
    kept = []
    removed = 0
    for line in text.splitlines():
        if any(t in line.lower() for t in terms):
            removed += 1
        else:
            kept.append(line)
    if removed:
        kept.append(f"[{removed} line(s) hidden by privacy settings]")
    return "\n".join(kept)


# ── Formatting helpers ───────────────────────────────────────────

def compact_url(url: Optional[str], max_len: int = 100) -> Optional[str]:
    """Drop scheme, query and fragment (often carry tokens), truncate."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        # Never fall back to the raw string: query/fragment may hold tokens.
        stripped = url.split("?", 1)[0].split("#", 1)[0].split("://", 1)[-1]
        return stripped[:max_len] or None
    host = parts.netloc.removeprefix("www.")
    out = f"{host}{parts.path}".rstrip("/")
    return out[:max_len] if out else None


def short(text: Optional[str], max_len: int = 120) -> str:
    text = (text or "").strip()
    return text if len(text) <= max_len else text[: max_len - 1] + "…"


def minutes(seconds: float) -> float:
    return round(seconds / 60, 1)


def parse_day(value: Optional[str]) -> date:
    if not value or value == "today":
        return date.today()
    if value == "yesterday":
        return date.today() - timedelta(days=1)
    return date.fromisoformat(value)


def parse_when(value: Optional[str], default: datetime) -> datetime:
    """Accept YYYY-MM-DD, full ISO datetimes, 'today', 'yesterday', or 'Nd'."""
    if not value:
        return default
    v = value.strip().lower()
    if v.endswith("d") and v[:-1].isdigit():
        return datetime.combine(date.today() - timedelta(days=int(v[:-1])), datetime.min.time())
    if v in ("today", "yesterday"):
        return datetime.combine(parse_day(v), datetime.min.time())
    if len(v) == 10:
        return datetime.combine(date.fromisoformat(v), datetime.min.time())
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is not None:
        # Captured timestamps are naive local time.
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


# ── Event spans ──────────────────────────────────────────────────

@dataclass
class Span:
    """One window_events row with the time it represents and its project."""
    ts: datetime
    seconds: int
    app: str
    title: str
    url: Optional[str]
    category: str
    project: Optional[str]
    private: bool
    id: Optional[int] = None


def build_spans(events: list[WindowEvent], end_cap: Optional[datetime] = None) -> list[Span]:
    """Turn raw events into duration-weighted spans (idle rows dropped).

    Each row's duration follows attribution.event_seconds. The final row's
    tail is clipped to `end_cap` (e.g. now).
    """
    private_ids = {e.id for e in events if is_private(e.app_name, e.window_title, e.url or "")}
    # Private events must not anchor attribution, or their project leaks onto
    # neighbouring public events. They still count for gap/duration accounting.
    attribution = attribute_projects(e for e in events if e.id not in private_ids)
    spans: list[Span] = []
    for i, e in enumerate(events):
        if e.is_idle:
            continue
        nxt = events[i + 1] if i + 1 < len(events) else None
        secs = event_seconds(e, nxt)
        if nxt is None and end_cap is not None:
            secs = int(max(0, min(secs, (end_cap - e.timestamp).total_seconds())))
        private = e.id in private_ids
        spans.append(Span(
            ts=e.timestamp,
            seconds=secs,
            app=PRIVATE if private else e.app_name,
            title="" if private else e.window_title,
            url=None if private else e.url,
            category=e.category,
            project=None if private else attribution.get(e.id),
            private=private,
            id=e.id,
        ))
    return spans


def load_spans(start: datetime, end: datetime) -> list[Span]:
    now = datetime.now()
    return build_spans(get_db().get_events_between(start, end), end_cap=min(end, now))


def filter_project(spans: Iterable[Span], project: Optional[str]) -> list[Span]:
    if not project:
        return list(spans)
    from capture.window_tracker import project_aliases
    p = project.lower()
    # A repo can show up under its folder name and its code-host name. The
    # query matches as a substring; resolved aliases only as whole names.
    aliases = {a.lower() for name, alts in project_aliases().items() if p in name for a in alts}
    return [s for s in spans if s.project and (p in s.project.lower() or s.project.lower() in aliases)]


# ── Aggregations ─────────────────────────────────────────────────

def top_by(spans: Iterable[Span], key, limit: int) -> list[tuple]:
    totals: dict = defaultdict(int)
    for s in spans:
        k = key(s)
        if k:
            totals[k] += s.seconds
    return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]


def project_breakdown(spans: list[Span], limit: int = 15) -> list[dict]:
    rows = top_by(spans, lambda s: s.project or "(unattributed)", limit)
    return [{"project": p, "minutes": minutes(secs)} for p, secs in rows]


def app_breakdown(spans: list[Span], limit: int = 10) -> list[dict]:
    return [{"app": a, "minutes": minutes(secs)} for a, secs in top_by(spans, lambda s: s.app, limit)]


def category_breakdown(spans: list[Span]) -> dict[str, float]:
    return {c: minutes(secs) for c, secs in top_by(spans, lambda s: s.category, 20)}


def label(s: Span) -> str:
    """Window title, or the page URL when the browser only gave '[domain]'."""
    title = s.title.strip()
    if s.url and (not title or (title.startswith("[") and title.endswith("]"))):
        return compact_url(s.url) or title
    return short(title)


def title_breakdown(spans: list[Span], limit: int = 15) -> list[dict]:
    rows = top_by(
        (s for s in spans if not s.private and (s.title or s.url)),
        lambda s: (s.app, label(s)),
        limit,
    )
    return [{"app": app, "title": title, "minutes": minutes(secs)} for (app, title), secs in rows]


def url_breakdown(spans: list[Span], limit: int = 10) -> list[dict]:
    rows = top_by((s for s in spans if s.url), lambda s: compact_url(s.url), limit)
    return [{"url": u, "minutes": minutes(secs)} for u, secs in rows]


def timeline(spans: list[Span], min_minutes: int = 5, limit: int = 40, merge_gap_sec: int = 120) -> list[dict]:
    """The day in order: runs of the same app and window, merged across short
    gaps. Only runs of at least `min_minutes` count; past `limit`, the longest
    are kept."""
    blocks: list[dict] = []
    for s in spans:
        # Merge on the full title and URL: label() shortens both, so distinct
        # windows can share one.
        key = (s.app, s.title, s.url, s.project)
        end = s.ts + timedelta(seconds=s.seconds)
        last = blocks[-1] if blocks else None
        if last and last["key"] == key and (s.ts - last["end"]).total_seconds() <= merge_gap_sec:
            last["end"], last["secs"] = end, last["secs"] + s.seconds
        else:
            blocks.append({"key": key, "label": label(s), "start": s.ts, "end": end, "secs": s.seconds})
    blocks = [b for b in blocks if b["secs"] >= min_minutes * 60]
    if len(blocks) > limit:
        keep = {id(b) for b in sorted(blocks, key=lambda b: b["secs"], reverse=True)[:limit]}
        blocks = [b for b in blocks if id(b) in keep]
    return [{"start": b["start"].strftime("%H:%M"), "end": b["end"].strftime("%H:%M"),
             "app": b["key"][0], "title": b["label"], "project": b["key"][3],
             "minutes": minutes(b["secs"])} for b in blocks]


def active_hours(spans: list[Span]) -> list[dict]:
    by_day: dict[date, list[Span]] = defaultdict(list)
    for s in spans:
        by_day[s.ts.date()].append(s)
    out = []
    for d in sorted(by_day, reverse=True):
        day = by_day[d]
        out.append({
            "date": d.isoformat(),
            "first": day[0].ts.strftime("%H:%M"),
            "last": day[-1].ts.strftime("%H:%M"),
            "active_minutes": minutes(sum(s.seconds for s in day)),
        })
    return out
