"""
Retra SQLite Database
Schema, migrations, and query layer.
"""

import re
import sqlite3
import json
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional
from contextlib import contextmanager

from storage.models import WindowEvent, Session, Screenshot, DailySummary


# (fts table, content table, indexed columns)
_ACTIVITY_FTS = (
    ("window_events_fts", "window_events", ("window_title", "url")),
    ("url_events_fts", "url_events", ("page_title", "url")),
)


def _fts_ddl(fts: str, table: str, cols: tuple[str, ...]) -> str:
    names = ", ".join(cols)
    new = ", ".join(f"new.{c}" for c in cols)
    old = ", ".join(f"old.{c}" for c in cols)
    return f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5({names}, content='{table}', content_rowid='id');
        CREATE TRIGGER IF NOT EXISTS {table}_fts_ai AFTER INSERT ON {table} BEGIN
            INSERT INTO {fts}(rowid, {names}) VALUES (new.id, {new});
        END;
        CREATE TRIGGER IF NOT EXISTS {table}_fts_ad AFTER DELETE ON {table} BEGIN
            INSERT INTO {fts}({fts}, rowid, {names}) VALUES ('delete', old.id, {old});
        END;
        CREATE TRIGGER IF NOT EXISTS {table}_fts_au AFTER UPDATE OF {names} ON {table} BEGIN
            INSERT INTO {fts}({fts}, rowid, {names}) VALUES ('delete', old.id, {old});
            INSERT INTO {fts}(rowid, {names}) VALUES (new.id, {new});
        END;
    """


FTS_INDEXES = (("screen_text_fts", "screenshots"), *((f, t) for f, t, _ in _ACTIVITY_FTS))


def fts_in_sync(conn, fts: str, table: str) -> bool:
    """Whether the index holds one entry per row of its table. Cheap, so it
    runs on every open; verify_fts() also compares the content."""
    indexed = conn.execute(f"SELECT COUNT(*) FROM {fts}_docsize").fetchone()[0]
    return indexed == conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class Database:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._persistent_conn: Optional[sqlite3.Connection] = None
        self._init_db()

    def _get_persistent_conn(self) -> sqlite3.Connection:
        """Return a long-lived connection for the daemon's hot path (inserts)."""
        if self._persistent_conn is None:
            self._persistent_conn = sqlite3.connect(self.db_path)
            self._persistent_conn.row_factory = sqlite3.Row
            self._persistent_conn.execute("PRAGMA journal_mode=WAL")
            self._persistent_conn.execute("PRAGMA foreign_keys=ON")
            self._persistent_conn.execute("PRAGMA synchronous=NORMAL")
        return self._persistent_conn

    def verify_fts(self) -> list[str]:
        """Check each full-text index against its table's content, not just
        its row count, and rebuild any that disagree. About a second on a
        large database, so the daemon runs it once at start. Returns the
        indexes it rebuilt."""
        rebuilt = []
        with self._conn() as conn:
            for fts, _ in FTS_INDEXES:
                try:
                    conn.execute(f"INSERT INTO {fts}({fts}, rank) VALUES ('integrity-check', 1)")
                except sqlite3.DatabaseError:
                    conn.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")
                    rebuilt.append(fts)
        return rebuilt

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        """Create tables if they don't exist."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS window_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    window_title TEXT DEFAULT '',
                    category TEXT NOT NULL,
                    bundle_id TEXT,
                    url TEXT,
                    is_idle INTEGER DEFAULT 0,
                    project_hint TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    window_titles TEXT DEFAULT '[]',
                    duration_seconds INTEGER DEFAULT 0,
                    is_productive INTEGER,
                    tag TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS screenshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    filepath TEXT NOT NULL,
                    app_name TEXT DEFAULT '',
                    window_title TEXT DEFAULT '',
                    thumbnail_path TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS daily_summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT UNIQUE NOT NULL,
                    total_tracked_minutes INTEGER DEFAULT 0,
                    focus_minutes INTEGER DEFAULT 0,
                    communication_minutes INTEGER DEFAULT 0,
                    browsing_minutes INTEGER DEFAULT 0,
                    entertainment_minutes INTEGER DEFAULT 0,
                    writing_minutes INTEGER DEFAULT 0,
                    learning_minutes INTEGER DEFAULT 0,
                    other_minutes INTEGER DEFAULT 0,
                    idle_minutes INTEGER DEFAULT 0,
                    app_switches INTEGER DEFAULT 0,
                    longest_focus_streak_minutes INTEGER DEFAULT 0,
                    focus_score INTEGER DEFAULT 0,
                    ai_summary TEXT,
                    ai_summary_at TEXT,
                    ai_summary_stats TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS daily_goals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    category TEXT NOT NULL,
                    target_minutes INTEGER NOT NULL,
                    created_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(date, category)
                );

                CREATE TABLE IF NOT EXISTS url_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    url TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    page_title TEXT DEFAULT '',
                    app_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    duration_seconds INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );

                -- Indexes for fast queries
                CREATE INDEX IF NOT EXISTS idx_events_timestamp
                    ON window_events(timestamp);
                CREATE INDEX IF NOT EXISTS idx_events_date
                    ON window_events(date(timestamp));
                CREATE INDEX IF NOT EXISTS idx_sessions_start
                    ON sessions(start_time);
                CREATE INDEX IF NOT EXISTS idx_screenshots_timestamp
                    ON screenshots(timestamp);
                CREATE INDEX IF NOT EXISTS idx_url_events_timestamp
                    ON url_events(timestamp);
                CREATE INDEX IF NOT EXISTS idx_url_events_domain
                    ON url_events(domain);
            """)

            # Idempotent migration: add project_hint to old databases that
            # were created before the column was part of the CREATE statement.
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(window_events)")}
            if "project_hint" not in cols:
                conn.execute("ALTER TABLE window_events ADD COLUMN project_hint TEXT")
            # Index for fast project-hint lookups
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_project_hint "
                "ON window_events(project_hint)"
            )

            # When the AI reflection was written (local time) and the stats it
            # was written from (JSON). Older rows only have created_at (UTC) and
            # the saved stats columns, which a re-save also resets; they're the
            # best guess available for them.
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(daily_summaries)")}
            if "ai_summary_at" not in cols:
                conn.execute("ALTER TABLE daily_summaries ADD COLUMN ai_summary_at TEXT")
                conn.execute("UPDATE daily_summaries SET ai_summary_at = datetime(created_at, 'localtime') "
                             "WHERE ai_summary IS NOT NULL AND ai_summary != ''")
            if "ai_summary_stats" not in cols:
                conn.execute("ALTER TABLE daily_summaries ADD COLUMN ai_summary_stats TEXT")
                conn.execute("""UPDATE daily_summaries SET ai_summary_stats = json_object(
                    'focus_score', focus_score, 'tracked_minutes', total_tracked_minutes,
                    'focus_minutes', focus_minutes, 'longest_focus_streak_minutes', longest_focus_streak_minutes,
                    'app_switches', app_switches) WHERE ai_summary IS NOT NULL AND ai_summary != ''""")

            # Screen text: OCR'd (and redacted) text of each screenshot. NULL
            # means not processed yet; '' means processed, no text found. Kept
            # after the image itself is deleted (filepath set to '').
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(screenshots)")}
            if "ocr_text" not in cols:
                conn.execute("ALTER TABLE screenshots ADD COLUMN ocr_text TEXT")
            conn.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS screen_text_fts USING fts5(
                    ocr_text, app_name, window_title,
                    content='screenshots', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS screenshots_fts_ai AFTER INSERT ON screenshots BEGIN
                    INSERT INTO screen_text_fts(rowid, ocr_text, app_name, window_title)
                    VALUES (new.id, new.ocr_text, new.app_name, new.window_title);
                END;
                CREATE TRIGGER IF NOT EXISTS screenshots_fts_ad AFTER DELETE ON screenshots BEGIN
                    INSERT INTO screen_text_fts(screen_text_fts, rowid, ocr_text, app_name, window_title)
                    VALUES ('delete', old.id, old.ocr_text, old.app_name, old.window_title);
                END;
                CREATE TRIGGER IF NOT EXISTS screenshots_fts_au
                AFTER UPDATE OF ocr_text, app_name, window_title ON screenshots BEGIN
                    INSERT INTO screen_text_fts(screen_text_fts, rowid, ocr_text, app_name, window_title)
                    VALUES ('delete', old.id, old.ocr_text, old.app_name, old.window_title);
                    INSERT INTO screen_text_fts(rowid, ocr_text, app_name, window_title)
                    VALUES (new.id, new.ocr_text, new.app_name, new.window_title);
                END;
            """)

            # Full-text search over window titles and URLs, and over browser
            # page titles and URLs, fed by triggers like screen_text_fts.
            for fts, table, cols in _ACTIVITY_FTS:
                conn.executescript(_fts_ddl(fts, table, cols))

            # An index that disagrees with its table (created after the rows,
            # or rows written by an older version without the triggers) is
            # rebuilt here; read-only readers fall back to a plain scan.
            for fts, table in FTS_INDEXES:
                if not fts_in_sync(conn, fts, table):
                    conn.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")

            # Coding agent sessions (Claude Code logs). One row per session,
            # plus its prompts and turn recaps as searchable messages.
            # log_size/log_mtime tell the sync which log files changed.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS agent_sessions (
                    session_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    cwd TEXT,
                    project TEXT,
                    branch TEXT,
                    title TEXT,
                    started_at TEXT,
                    ended_at TEXT,
                    prompt_count INTEGER DEFAULT 0,
                    files TEXT,
                    prs TEXT,
                    last_status TEXT,
                    last_reply TEXT,
                    log_path TEXT,
                    log_size INTEGER,
                    log_mtime REAL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_sessions_ended ON agent_sessions(ended_at);
                CREATE TABLE IF NOT EXISTS agent_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    timestamp TEXT,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_messages_session ON agent_messages(session_id);
                CREATE VIRTUAL TABLE IF NOT EXISTS agent_messages_fts USING fts5(
                    text, content='agent_messages', content_rowid='id'
                );
                CREATE TRIGGER IF NOT EXISTS agent_messages_fts_ai AFTER INSERT ON agent_messages BEGIN
                    INSERT INTO agent_messages_fts(rowid, text) VALUES (new.id, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS agent_messages_fts_ad AFTER DELETE ON agent_messages BEGIN
                    INSERT INTO agent_messages_fts(agent_messages_fts, rowid, text)
                    VALUES ('delete', old.id, old.text);
                END;
            """)
            # The repo's code-host name when it differs from the folder the
            # project is named after (folder "daylens", repo "Retra").
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(agent_sessions)")}
            if "repo" not in cols:
                conn.execute("ALTER TABLE agent_sessions ADD COLUMN repo TEXT")
            # Which parser read the log (capture/claude_sessions.PARSE_VERSION),
            # so a parser that keeps more re-reads old logs once.
            if "parse_version" not in cols:
                conn.execute("ALTER TABLE agent_sessions ADD COLUMN parse_version INTEGER")

            # Git commits (capture/git_commits.py): what shipped and why. A
            # squash-merged PR's commit body is the PR description.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS git_commits (
                    repo_path TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    project TEXT,
                    repo TEXT,
                    committed_at TEXT NOT NULL,
                    authored_at TEXT,
                    author TEXT,
                    subject TEXT NOT NULL,
                    body TEXT,
                    PRIMARY KEY (repo_path, sha)
                );
                CREATE INDEX IF NOT EXISTS idx_git_commits_committed ON git_commits(committed_at);
                CREATE VIRTUAL TABLE IF NOT EXISTS git_commits_fts USING fts5(
                    subject, body, content='git_commits', content_rowid='rowid'
                );
                CREATE TRIGGER IF NOT EXISTS git_commits_fts_ai AFTER INSERT ON git_commits BEGIN
                    INSERT INTO git_commits_fts(rowid, subject, body) VALUES (new.rowid, new.subject, new.body);
                END;
                CREATE TRIGGER IF NOT EXISTS git_commits_fts_ad AFTER DELETE ON git_commits BEGIN
                    INSERT INTO git_commits_fts(git_commits_fts, rowid, subject, body)
                    VALUES ('delete', old.rowid, old.subject, old.body);
                END;
            """)

            # Calendar events (capture/calendar.py), read from macOS Calendar.
            # A sync replaces the rows of the window it read, so moved and
            # deleted events don't linger.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calendar_events (
                    event_id TEXT PRIMARY KEY,
                    calendar TEXT,
                    title TEXT NOT NULL,
                    start TEXT NOT NULL,
                    "end" TEXT NOT NULL,
                    all_day INTEGER NOT NULL DEFAULT 0,
                    location TEXT,
                    meet_code TEXT,
                    join_url TEXT,
                    organizer TEXT,
                    attendees TEXT,
                    my_status TEXT,
                    notes TEXT,
                    synced_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_calendar_events_start ON calendar_events(start);
            """)

            # Meeting transcripts (capture/transcripts.py) from Drive accounts
            # and folders, each matched to the calendar event it records.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS transcripts (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    url TEXT,
                    started_at TEXT NOT NULL,
                    created TEXT NOT NULL,
                    modified TEXT NOT NULL,
                    event_id TEXT,
                    text TEXT NOT NULL,
                    synced_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_transcripts_started ON transcripts(started_at);
                -- Per-source time of the newest file seen by the last complete scan.
                CREATE TABLE IF NOT EXISTS transcript_cursors (
                    source TEXT PRIMARY KEY,
                    synced_until TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_transcripts_event ON transcripts(event_id);
                CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
                    title, text, content='transcripts', content_rowid='rowid'
                );
                CREATE TRIGGER IF NOT EXISTS transcripts_fts_ai AFTER INSERT ON transcripts BEGIN
                    INSERT INTO transcripts_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS transcripts_fts_ad AFTER DELETE ON transcripts BEGIN
                    INSERT INTO transcripts_fts(transcripts_fts, rowid, title, text)
                    VALUES ('delete', old.rowid, old.title, old.text);
                END;
                CREATE TRIGGER IF NOT EXISTS transcripts_fts_au AFTER UPDATE ON transcripts BEGIN
                    INSERT INTO transcripts_fts(transcripts_fts, rowid, title, text)
                    VALUES ('delete', old.rowid, old.title, old.text);
                    INSERT INTO transcripts_fts(rowid, title, text) VALUES (new.rowid, new.title, new.text);
                END;
            """)

            # Todos (todos/): what I plan to do, by day, some at a time (then
            # also a calendar event), plus suggestions I can add with a click.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS todos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    day TEXT NOT NULL,                  -- YYYY-MM-DD it's planned for
                    due_at TEXT,                        -- start, if it has a time
                    minutes INTEGER,
                    status TEXT NOT NULL DEFAULT 'open', -- open | done | dropped
                    created_at TEXT NOT NULL,
                    done_at TEXT,
                    calendar_item TEXT,                 -- its event's EventKit id
                    calendar_error TEXT,
                    reminded_at TEXT,
                    source TEXT NOT NULL DEFAULT 'manual',
                    suggestion_ref TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_todos_day ON todos(status, day);
                CREATE TABLE IF NOT EXISTS todo_suggestions (
                    ref TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new'  -- new | added | dismissed
                );
            """)

            # Commitments ledger (export/commitments.py): promises between the
            # user and other people, each backed by quoted evidence. A status
            # change is a new evidence row, never a silent edit.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS commitments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    direction TEXT NOT NULL,            -- mine | theirs
                    who TEXT NOT NULL,
                    what TEXT NOT NULL,
                    due TEXT,
                    due_text TEXT,
                    status TEXT NOT NULL DEFAULT 'open', -- open | done | dropped
                    fingerprint TEXT NOT NULL,
                    made_at TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    closed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_commitments_status ON commitments(status, due);
                CREATE TABLE IF NOT EXISTS commitment_evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    commitment_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,                 -- made | seen | done | dropped | reopened
                    source_kind TEXT,
                    source_ref TEXT,
                    quote TEXT,
                    at TEXT NOT NULL,
                    UNIQUE (commitment_id, kind, source_ref, quote)
                );
                CREATE TABLE IF NOT EXISTS commitment_scans (
                    source_ref TEXT PRIMARY KEY,
                    digest TEXT NOT NULL,
                    scanned_at TEXT NOT NULL
                );
            """)

            # Wiki claims (export/claims.py): one row per statement a wiki page
            # makes, with the retra:// records it cites. Never edited in place:
            # a revision is a new row and the old one gets superseded_by, so the
            # history answers "what was true on day X". checked_on is the day
            # the claim was last created or confirmed against new records.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS wiki_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    page TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    statement TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    superseded_by INTEGER REFERENCES wiki_claims(id),
                    retracted_at TEXT,
                    retracted_reason TEXT,
                    checked_on TEXT,
                    run_id TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_claims_page ON wiki_claims(page);
                CREATE INDEX IF NOT EXISTS idx_wiki_claims_subject ON wiki_claims(subject);
                CREATE TABLE IF NOT EXISTS wiki_claim_evidence (
                    claim_id INTEGER NOT NULL REFERENCES wiki_claims(id),
                    resource TEXT NOT NULL,
                    version TEXT NOT NULL,
                    PRIMARY KEY (claim_id, resource)
                );
            """)

            # The graph ontology/retra.json describes (ontology/build.py):
            # people, organizations, projects and interests, each with one
            # identity, the names that resolve to it, and which records point
            # at it. A view over the tables above, replaced whole on every
            # build; what I decide about it lives in data/ontology_decisions.json.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS entities (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    fields TEXT NOT NULL DEFAULT '{}',
                    sources TEXT NOT NULL DEFAULT '[]',
                    first_seen TEXT,
                    last_seen TEXT,
                    ontology_version TEXT NOT NULL,
                    UNIQUE (type, key)
                );
                CREATE TABLE IF NOT EXISTS entity_aliases (
                    type TEXT NOT NULL,
                    alias_norm TEXT NOT NULL,
                    alias TEXT NOT NULL,
                    entity_id TEXT NOT NULL REFERENCES entities(id),
                    rule TEXT NOT NULL,
                    PRIMARY KEY (type, alias_norm)
                );
                CREATE TABLE IF NOT EXISTS entity_edges (
                    src TEXT NOT NULL REFERENCES entities(id),
                    edge TEXT NOT NULL,
                    dst TEXT NOT NULL REFERENCES entities(id),
                    rule TEXT NOT NULL,
                    PRIMARY KEY (src, edge, dst)
                );
                CREATE TABLE IF NOT EXISTS entity_refs (
                    entity_id TEXT NOT NULL REFERENCES entities(id),
                    edge TEXT NOT NULL,
                    record_kind TEXT NOT NULL,
                    record_ref TEXT NOT NULL,
                    at TEXT,
                    PRIMARY KEY (entity_id, edge, record_kind, record_ref)
                );
                CREATE INDEX IF NOT EXISTS idx_entity_refs_record ON entity_refs(record_kind, record_ref);
                CREATE TABLE IF NOT EXISTS entity_review (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    type TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    command TEXT
                );
            """)

    # ── Window Events ─────────────────────────────────────────────

    def insert_event(self, event: WindowEvent) -> int:
        conn = self._get_persistent_conn()
        cursor = conn.execute("""
            INSERT INTO window_events
                (timestamp, app_name, window_title, category, bundle_id, url, is_idle, project_hint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            event.timestamp.isoformat(),
            event.app_name,
            event.window_title,
            event.category,
            event.bundle_id,
            event.url,
            int(event.is_idle),
            event.project_hint,
        ))
        conn.commit()
        return cursor.lastrowid

    def get_events_for_date(self, target_date: date) -> list[WindowEvent]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM window_events
                WHERE date(timestamp) = ?
                ORDER BY timestamp ASC
            """, (target_date.isoformat(),)).fetchall()

        events = [
            WindowEvent(
                id=r["id"],
                timestamp=datetime.fromisoformat(r["timestamp"]),
                app_name=r["app_name"],
                window_title=r["window_title"],
                category=r["category"],
                bundle_id=r["bundle_id"],
                url=r["url"],
                is_idle=bool(r["is_idle"]),
                # Old rows may not have this column populated; row access by
                # name returns None if the column was added by migration.
                project_hint=(r["project_hint"] if "project_hint" in r.keys() else None),
            )
            for r in rows
        ]
        return self.credit_agent_time(events)

    # Claude's desktop app hosts both chat and Claude Code, and its window
    # title is only ever "Claude", so capture files it as "other". Time in
    # it while a Claude Code session was working is coding.
    AGENT_APPS = {"Claude"}
    AGENT_PAD = timedelta(minutes=5)      # reading a reply, typing the next prompt
    AGENT_MAX_RUN = timedelta(minutes=60)  # longest a prompt counts as "still working"

    def agent_intervals(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        """Merged stretches when a Claude Code session was working: each
        prompt until the session's next reply or recap (at most
        AGENT_MAX_RUN; a prompt with no answer yet runs until now), padded
        by AGENT_PAD on both sides."""
        # Reach back far enough for a capped, padded run to overlap `start`,
        # and forward far enough to see the reply to a prompt near `end`.
        reach = self.AGENT_MAX_RUN + self.AGENT_PAD
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT session_id, timestamp, kind FROM agent_messages "
                    "WHERE timestamp >= ? AND timestamp < ? ORDER BY session_id, timestamp",
                    ((start - reach).isoformat(), (end + reach).isoformat()),
                ).fetchall()
        except sqlite3.OperationalError:
            return []  # no Claude Code sessions table yet
        now = datetime.now()
        spans = []
        for i, r in enumerate(rows):
            t = datetime.fromisoformat(r["timestamp"])
            until = t
            if r["kind"] == "prompt":
                nxt = rows[i + 1] if i + 1 < len(rows) else None
                if nxt is not None and nxt["session_id"] == r["session_id"]:
                    until = datetime.fromisoformat(nxt["timestamp"])
                else:
                    until = max(t, now)  # still working, or the session's last word
                until = min(until, t + self.AGENT_MAX_RUN)
            spans.append((t - self.AGENT_PAD, until + self.AGENT_PAD))
        spans.sort()
        merged: list[tuple[datetime, datetime]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        return merged

    def credit_agent_time(self, events: list[WindowEvent]) -> list[WindowEvent]:
        """Recategorize Claude desktop events that fall inside a Claude Code
        working stretch as coding. Returns the same list."""
        candidates = [e for e in events if e.app_name in self.AGENT_APPS and not e.is_idle
                      and e.category == "other"]
        if not candidates:
            return events
        intervals = self.agent_intervals(candidates[0].timestamp, candidates[-1].timestamp)
        i = 0
        for e in candidates:  # both sorted by time
            while i < len(intervals) and intervals[i][1] < e.timestamp:
                i += 1
            if i < len(intervals) and intervals[i][0] <= e.timestamp:
                e.category = "coding"
        return events

    def get_dates_with_events(self, start_date: date, end_date: date) -> list[str]:
        """Return list of date strings that have window events in the range."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT DISTINCT date(timestamp) as d FROM window_events
                WHERE date(timestamp) BETWEEN ? AND ?
                ORDER BY d ASC
            """, (start_date.isoformat(), end_date.isoformat())).fetchall()
        return [r["d"] for r in rows]

    # ── Sessions ──────────────────────────────────────────────────

    # Daemon's same-window heartbeat interval. Sessions can attribute time
    # up to this much past the last captured event before requiring a fresh
    # confirmation. Keep in sync with capture/daemon.py:_capture_cycle.
    HEARTBEAT_INTERVAL = 60

    def aggregate_sessions(self, target_date: date, merge_threshold: int = 300) -> list[Session]:
        """
        Build sessions from raw window events.
        Events in the same app within `merge_threshold` seconds (default 5 min) get merged.
        For browsers, tracks unique domains visited within the session.

        Time accounting model:
          - Each event marks "the user was on this app at this timestamp."
          - When a session ends (different app appears, idle event, or end of
            day), its end_time is extended toward the next event boundary —
            capped at HEARTBEAT_INTERVAL beyond the last confirmed activity.
            This recovers the 0–60s leak between the last heartbeat in App A
            and the first event of App B without claiming attribution we
            never sampled.
        """
        events = self.get_events_for_date(target_date)
        if not events:
            return []

        import re

        def _extend_to(session: "Session", boundary: datetime) -> None:
            """Push session.end_time toward `boundary`, capped at HEARTBEAT_INTERVAL
            beyond the current end_time. Recovers the per-switch leak."""
            gap = (boundary - session.end_time).total_seconds()
            if gap <= 0:
                return
            extension = min(gap, self.HEARTBEAT_INTERVAL)
            session.end_time = session.end_time + timedelta(seconds=int(extension))

        def _extract_domain(title: str, url: str = "") -> Optional[str]:
            """Extract domain from URL field or [domain] tag in title."""
            if url:
                try:
                    d = url.split("://", 1)[1].split("/")[0].split(":")[0]
                    return d[4:] if d.startswith("www.") else d
                except (IndexError, AttributeError):
                    pass
            # Check for [domain.com] in enriched titles
            m = re.search(r'\[([a-zA-Z0-9][-a-zA-Z0-9.]+\.[a-zA-Z]{2,})\]', title)
            if m:
                return m.group(1)
            return None

        def _clean_title(title: str) -> str:
            """Strip the [domain] suffix we added for storage."""
            return re.sub(r'\s*\[[a-zA-Z0-9][-a-zA-Z0-9.]+\.[a-zA-Z]{2,}\]\s*$', '', title).strip()

        sessions: list[Session] = []
        current: Optional[Session] = None

        for event in events:
            if event.is_idle:
                if current:
                    _extend_to(current, event.timestamp)
                    current.duration_seconds = int(
                        (current.end_time - current.start_time).total_seconds()
                    )
                    sessions.append(current)
                    current = None
                sessions.append(Session(
                    start_time=event.timestamp,
                    end_time=event.timestamp,
                    app_name="Idle",
                    category="idle",
                    duration_seconds=0,
                ))
                continue

            # Extract domain for browser events
            domain = _extract_domain(event.window_title, event.url or "")
            clean_title = _clean_title(event.window_title) if event.window_title else ""

            if current is None:
                current = Session(
                    start_time=event.timestamp,
                    end_time=event.timestamp,
                    app_name=event.app_name,
                    category=event.category,
                    window_titles=[clean_title] if clean_title else [],
                    domains=[domain] if domain else [],
                )
            elif (
                event.app_name == current.app_name
                and (event.timestamp - current.end_time).total_seconds() <= merge_threshold
                # Claude's app switches between chat and Claude Code
                # (credit_agent_time), so keep the two apart.
                and not (event.app_name in self.AGENT_APPS and event.category != current.category)
            ):
                # Merge into current session
                current.end_time = event.timestamp
                if clean_title and clean_title not in current.window_titles:
                    current.window_titles.append(clean_title)
                if domain and domain not in current.domains:
                    current.domains.append(domain)
            else:
                # Finish current session, start new one.
                # Bug-1 fix: extend end_time toward this new event's
                # timestamp (capped at HEARTBEAT_INTERVAL) so the trailing
                # 0–60s before the switch get attributed to the prior app.
                _extend_to(current, event.timestamp)
                current.duration_seconds = int(
                    (current.end_time - current.start_time).total_seconds()
                )
                sessions.append(current)
                current = Session(
                    start_time=event.timestamp,
                    end_time=event.timestamp,
                    app_name=event.app_name,
                    category=event.category,
                    window_titles=[clean_title] if clean_title else [],
                    domains=[domain] if domain else [],
                )

        if current:
            # If viewing today and the last event is recent (< 5 min ago),
            # extend the session to "now" so the active app's time is accurate
            if target_date == date.today() and current.category != "idle":
                age = (datetime.now() - current.end_time).total_seconds()
                if age < 300:
                    current.end_time = datetime.now()
            else:
                # Historical day: attribute one heartbeat-interval past the
                # last event as the implicit tail (same rule as switches),
                # clipped at midnight so it stays on the selected date.
                day_end = datetime.combine(target_date + timedelta(days=1), datetime.min.time())
                _extend_to(current, min(
                    current.end_time + timedelta(seconds=self.HEARTBEAT_INTERVAL), day_end
                ))
            current.duration_seconds = int(
                (current.end_time - current.start_time).total_seconds()
            )
            sessions.append(current)

        # Merge idle sessions — but cap at idle_threshold to avoid counting sleep
        idle_cap = 600  # 10 minutes max for idle sessions
        for i, s in enumerate(sessions):
            if s.category == "idle" and i + 1 < len(sessions):
                gap = int((sessions[i + 1].start_time - s.start_time).total_seconds())
                s.end_time = sessions[i + 1].start_time
                s.duration_seconds = min(gap, idle_cap)

        # Second pass: merge consecutive sessions of the same app,
        # but ONLY if the gap between them is small (< 10 min).
        # Large gaps (sleep, away) should NOT be merged.
        max_merge_gap = 600  # 10 minutes
        merged: list[Session] = []
        for s in sessions:
            if (
                merged
                and s.app_name == merged[-1].app_name
                and s.category != "idle"
                and merged[-1].category != "idle"
                and not (s.app_name in self.AGENT_APPS and s.category != merged[-1].category)
                and (s.start_time - merged[-1].end_time).total_seconds() <= max_merge_gap
            ):
                prev = merged[-1]
                prev.end_time = s.end_time
                prev.duration_seconds = int(
                    (prev.end_time - prev.start_time).total_seconds()
                )
                for t in s.window_titles:
                    if t and t not in prev.window_titles:
                        prev.window_titles.append(t)
                for d in s.domains:
                    if d and d not in prev.domains:
                        prev.domains.append(d)
            else:
                merged.append(s)

        # Drop idle sessions; keep all real activity, however brief.
        # Bug-2 fix: the prior `>= 60` filter discarded thousands of valid
        # micro-sessions per day (~40 min total). Honest accounting wins;
        # the UI can choose to collapse small sessions for display.
        return [s for s in merged if s.duration_seconds > 0 and s.category != "idle"]

    def save_sessions(self, sessions: list[Session]):
        with self._conn() as conn:
            for s in sessions:
                conn.execute("""
                    INSERT INTO sessions (start_time, end_time, app_name, category,
                                          window_titles, duration_seconds, is_productive, tag)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    s.start_time.isoformat(),
                    s.end_time.isoformat(),
                    s.app_name,
                    s.category,
                    json.dumps(s.window_titles),
                    s.duration_seconds,
                    None if s.is_productive is None else int(s.is_productive),
                    s.tag,
                ))

    def get_sessions_for_date(self, target_date: date) -> list[Session]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM sessions
                WHERE date(start_time) = ?
                ORDER BY start_time ASC
            """, (target_date.isoformat(),)).fetchall()

        return [
            Session(
                id=r["id"],
                start_time=datetime.fromisoformat(r["start_time"]),
                end_time=datetime.fromisoformat(r["end_time"]),
                app_name=r["app_name"],
                category=r["category"],
                window_titles=json.loads(r["window_titles"]),
                duration_seconds=r["duration_seconds"],
                is_productive=None if r["is_productive"] is None else bool(r["is_productive"]),
                tag=r["tag"],
            )
            for r in rows
        ]

    # ── Screenshots ───────────────────────────────────────────────

    def insert_screenshot(self, screenshot: Screenshot) -> int:
        conn = self._get_persistent_conn()
        cursor = conn.execute("""
            INSERT INTO screenshots (timestamp, filepath, app_name, window_title, thumbnail_path)
            VALUES (?, ?, ?, ?, ?)
        """, (
            screenshot.timestamp.isoformat(),
            screenshot.filepath,
            screenshot.app_name,
            screenshot.window_title,
            screenshot.thumbnail_path,
        ))
        conn.commit()
        return cursor.lastrowid

    def get_screenshots_for_date(self, target_date: date) -> list[Screenshot]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM screenshots
                WHERE date(timestamp) = ?
                ORDER BY timestamp ASC
            """, (target_date.isoformat(),)).fetchall()

        return [
            Screenshot(
                id=r["id"],
                timestamp=datetime.fromisoformat(r["timestamp"]),
                filepath=r["filepath"],
                app_name=r["app_name"],
                window_title=r["window_title"],
                thumbnail_path=r["thumbnail_path"],
                ocr_text=r["ocr_text"],
            )
            for r in rows
        ]

    def get_screenshots_pending_text(self, after_id: int = 0, limit: int = 100) -> list[tuple[int, str]]:
        """(id, filepath) of screenshots not OCR'd yet, oldest first."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT id, filepath FROM screenshots
                WHERE ocr_text IS NULL AND id > ?
                ORDER BY id ASC LIMIT ?
            """, (after_id, limit)).fetchall()
        return [(r["id"], r["filepath"]) for r in rows]

    def get_screenshot_files(self) -> set[str]:
        """Every image path a row still points to."""
        with self._conn() as conn:
            rows = conn.execute("SELECT filepath FROM screenshots WHERE filepath != ''").fetchall()
        return {r["filepath"] for r in rows}

    def set_screen_text(self, screenshot_id: int, text: str):
        """Safe to call from a worker thread (opens its own connection)."""
        with self._conn() as conn:
            conn.execute(
                "UPDATE screenshots SET ocr_text = ? WHERE id = ?", (text, screenshot_id)
            )

    def get_images_to_purge(self, cutoff: datetime) -> list[tuple[int, str]]:
        """(id, filepath) of images older than cutoff whose text is already
        saved. Images still waiting for OCR are kept so no text is lost."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT id, filepath FROM screenshots
                WHERE filepath != '' AND ocr_text IS NOT NULL AND timestamp < ?
            """, (cutoff.isoformat(),)).fetchall()
        return [(r["id"], r["filepath"]) for r in rows]

    def mark_images_deleted(self, ids: list[int]):
        with self._conn() as conn:
            conn.executemany(
                "UPDATE screenshots SET filepath = '', thumbnail_path = NULL WHERE id = ?",
                [(i,) for i in ids],
            )

    # ── Agent Sessions ────────────────────────────────────────────

    def get_agent_log_state(self) -> dict[str, tuple[int, float, Optional[int]]]:
        """{log_path: (size, mtime, parse_version)} of every synced session log."""
        with self._conn() as conn:
            rows = conn.execute("SELECT log_path, log_size, log_mtime, parse_version FROM agent_sessions").fetchall()
        return {r["log_path"]: (r["log_size"], r["log_mtime"], r["parse_version"]) for r in rows}

    def get_agent_session_folders(self) -> list[tuple[str, Optional[str], Optional[str]]]:
        """Distinct (cwd, project, repo) of stored sessions."""
        with self._conn() as conn:
            return [tuple(r) for r in conn.execute("SELECT DISTINCT cwd, project, repo FROM agent_sessions "
                                                   "WHERE cwd IS NOT NULL")]

    def set_agent_session_names(self, cwd: str, project: Optional[str], repo: Optional[str]):
        with self._conn() as conn:
            conn.execute("UPDATE agent_sessions SET project = ?, repo = ? WHERE cwd = ?", (project, repo, cwd))

    def save_agent_session(self, session: dict, messages: list[tuple[str, str, str]]):
        """Replace one session and its (timestamp, kind, text) messages.
        Safe to call from a worker thread (opens its own connection)."""
        with self._conn() as conn:
            conn.execute("DELETE FROM agent_messages WHERE session_id = ?", (session["session_id"],))
            cols = ", ".join(session)
            marks = ", ".join("?" * len(session))
            conn.execute(f"INSERT OR REPLACE INTO agent_sessions ({cols}) VALUES ({marks})",
                         tuple(session.values()))
            conn.executemany(
                "INSERT INTO agent_messages (session_id, timestamp, kind, text) VALUES (?, ?, ?, ?)",
                [(session["session_id"], *m) for m in messages],
            )

    # ── Git commits ───────────────────────────────────────────────

    def save_commits(self, commits: list[dict]) -> int:
        """Insert commits not stored yet. Returns how many were new."""
        if not commits:
            return 0
        cols = list(commits[0])
        with self._conn() as conn:
            count = "SELECT COUNT(*) FROM git_commits"
            before = conn.execute(count).fetchone()[0]
            conn.executemany(
                f"INSERT OR IGNORE INTO git_commits ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [tuple(c[k] for k in cols) for c in commits],
            )
            return conn.execute(count).fetchone()[0] - before

    # ── Calendar ──────────────────────────────────────────────────

    def replace_calendar_events(self, start: datetime, end: datetime, events: list[dict]) -> int:
        """Make the stored events overlapping [start, end) exactly `events`
        (the calendar is asked for the same overlap). Returns how many."""
        with self._conn() as conn:
            conn.execute('DELETE FROM calendar_events WHERE start < ? AND "end" > ?',
                         (end.isoformat(), start.isoformat()))
            if events:
                cols = list(events[0])
                names = ", ".join(f'"{c}"' for c in cols)  # "end" is a keyword
                conn.executemany(
                    f"INSERT OR REPLACE INTO calendar_events ({names}) "
                    f"VALUES ({', '.join('?' * len(cols))})",
                    [tuple(e[c] for c in cols) for e in events],
                )
        return len(events)

    def get_calendar_events(self, start: datetime, end: datetime) -> list[dict]:
        """Events overlapping [start, end), by start time."""
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    'SELECT * FROM calendar_events WHERE start < ? AND "end" > ? ORDER BY start, title',
                    (end.isoformat(), start.isoformat()),
                ).fetchall()
        except sqlite3.OperationalError:
            return []  # read-only store on a database from before calendar sync
        return [dict(r) for r in rows]

    def get_calendar_events_by_id(self, event_ids: list[str]) -> dict[str, dict]:
        ids = list(dict.fromkeys(i for i in event_ids if i))
        out: dict[str, dict] = {}
        try:
            with self._conn() as conn:
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i + 500]
                    for r in conn.execute(f"SELECT * FROM calendar_events WHERE event_id IN "
                                          f"({', '.join('?' * len(chunk))})", chunk):
                        out[r["event_id"]] = dict(r)
        except sqlite3.OperationalError:
            pass
        return out

    # ── Transcripts ───────────────────────────────────────────────

    def save_transcript(self, t: dict):
        """Insert or update one transcript, keeping its rowid (and FTS row)."""
        cols = list(t)
        with self._conn() as conn:
            conn.execute(
                f"INSERT INTO transcripts ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                f"ON CONFLICT(id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols if c != 'id')}",
                tuple(t[c] for c in cols),
            )

    def transcript_cursor(self, source: str) -> Optional[datetime]:
        with self._conn() as conn:
            r = conn.execute("SELECT synced_until FROM transcript_cursors WHERE source = ?", (source,)).fetchone()
        return datetime.fromisoformat(r[0]) if r else None

    def set_transcript_cursor(self, source: str, until: datetime):
        with self._conn() as conn:
            conn.execute("INSERT INTO transcript_cursors (source, synced_until) VALUES (?, ?) "
                         "ON CONFLICT(source) DO UPDATE SET synced_until = excluded.synced_until",
                         (source, until.isoformat()))

    def transcript_modified(self, transcript_id: str) -> Optional[str]:
        with self._conn() as conn:
            r = conn.execute("SELECT modified FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
        return r[0] if r else None

    def unmatched_transcripts(self, since: datetime) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT t.id, t.title, t.file_name, t.created FROM transcripts t "
                "LEFT JOIN calendar_events e ON e.event_id = t.event_id "
                "WHERE (t.event_id IS NULL OR e.event_id IS NULL) AND t.started_at >= ?",
                (since.isoformat(),)).fetchall()
        return [dict(r) for r in rows]

    def set_transcript_event(self, transcript_id: str, event_id: str):
        with self._conn() as conn:
            conn.execute("UPDATE transcripts SET event_id = ? WHERE id = ?", (event_id, transcript_id))

    _TRANSCRIPT_COLS = ("t.id, t.source, t.title, t.file_name, t.url, t.started_at, t.event_id, "
                        "length(t.text) AS chars")

    def get_transcripts(self, start: datetime, end: datetime, limit: int,
                        match: Optional[str] = None, marks: tuple[str, str] = ("[", "]")) -> list[dict]:
        """Transcripts that started in [start, end), newest first, or best
        match first with `match` (an FTS5 query) and a snippet whose hits
        are wrapped in `marks`."""
        try:
            with self._conn() as conn:
                if match:
                    rows = conn.execute(
                        f"SELECT {self._TRANSCRIPT_COLS}, snippet(transcripts_fts, 1, ?, ?, ' … ', 24) AS snippet "
                        "FROM transcripts_fts f JOIN transcripts t ON t.rowid = f.rowid "
                        "WHERE transcripts_fts MATCH ? AND t.started_at >= ? AND t.started_at < ? "
                        "ORDER BY bm25(transcripts_fts) LIMIT ?",
                        (*marks, match, start.isoformat(), end.isoformat(), limit)).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT {self._TRANSCRIPT_COLS} FROM transcripts t "
                        "WHERE t.started_at >= ? AND t.started_at < ? ORDER BY t.started_at DESC LIMIT ?",
                        (start.isoformat(), end.isoformat(), limit)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def get_transcript(self, transcript_id: str) -> Optional[dict]:
        try:
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return dict(r) if r else None

    def transcripts_for_events(self, event_ids: list[str]) -> dict[str, dict]:
        """The latest transcript (id, source, title, file name) of each event."""
        if not event_ids:
            return {}
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT event_id, id, source, title, file_name FROM transcripts "
                    f"WHERE event_id IN ({', '.join('?' * len(event_ids))}) ORDER BY modified", event_ids).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r["event_id"]: dict(r) for r in rows}

    # ── Todos ─────────────────────────────────────────────────────

    def add_todo(self, text: str, day: date, due_at: Optional[datetime] = None, minutes: Optional[int] = None,
                 source: str = "manual", suggestion_ref: Optional[str] = None) -> int:
        with self._conn() as conn:
            return conn.execute(
                "INSERT INTO todos (text, day, due_at, minutes, created_at, source, suggestion_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (text, day.isoformat(), due_at.isoformat(timespec="minutes") if due_at else None, minutes,
                 datetime.now().isoformat(timespec="seconds"), source, suggestion_ref)).lastrowid

    def get_todo(self, todo_id: int) -> Optional[dict]:
        try:
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM todos WHERE id = ?", (todo_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return dict(r) if r else None

    def update_todo(self, todo_id: int, **fields):
        allowed = {"text", "day", "due_at", "minutes", "status", "done_at", "calendar_item", "calendar_error",
                   "reminded_at"}
        assert set(fields) <= allowed, set(fields) - allowed
        if fields:
            with self._conn() as conn:
                conn.execute(f"UPDATE todos SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                             (*fields.values(), todo_id))

    def todos_for_day(self, day: date) -> list[dict]:
        """Open todos planned for `day` or earlier (carried over), and the
        ones finished on `day`: timed ones by time, then the rest in order added."""
        d = day.isoformat()
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM todos WHERE (status = 'open' AND day <= ?) "
                    "OR (status != 'open' AND substr(done_at, 1, 10) = ?) "
                    "ORDER BY due_at IS NULL, due_at, day, id", (d, d)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def upcoming_todos(self, after: date, days: int = 7) -> list[dict]:
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM todos WHERE status = 'open' AND day > ? AND day <= ? ORDER BY day, due_at, id",
                    (after.isoformat(), (after + timedelta(days=days)).isoformat())).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def save_suggestions(self, items: list[dict]):
        """Add new suggestions ({ref, text, reason}); ones already added or
        dismissed keep their status."""
        stamp = datetime.now().isoformat(timespec="seconds")
        with self._conn() as conn:
            for s in items:
                conn.execute("INSERT INTO todo_suggestions (ref, text, reason, created_at) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT(ref) DO UPDATE SET text = excluded.text, reason = excluded.reason "
                             "WHERE todo_suggestions.status = 'new'", (s["ref"], s["text"], s.get("reason"), stamp))

    def get_suggestions(self, status: str = "new") -> list[dict]:
        try:
            with self._conn() as conn:
                rows = conn.execute("SELECT * FROM todo_suggestions WHERE status = ? ORDER BY created_at DESC, ref",
                                    (status,)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def set_suggestion_status(self, ref: str, status: str):
        with self._conn() as conn:
            conn.execute("UPDATE todo_suggestions SET status = ? WHERE ref = ?", (status, ref))

    def clear_new_suggestions(self, keep: set[str]):
        """Forget new suggestions that aren't in `keep` (no longer apply)."""
        with self._conn() as conn:
            refs = [r[0] for r in conn.execute("SELECT ref FROM todo_suggestions WHERE status = 'new'")]
            gone = [r for r in refs if r not in keep]
            if gone:
                conn.execute(f"DELETE FROM todo_suggestions WHERE ref IN ({', '.join('?' * len(gone))})", gone)

    # ── Commitments ───────────────────────────────────────────────

    @staticmethod
    def _fingerprint(direction: str, who: str, what: str) -> str:
        norm = lambda t: " ".join(re.findall(r"[^\W_]+", t.lower()))
        return f"{direction}|{norm(who)}|{norm(what)}"

    def record_commitment(self, direction: str, who: str, what: str, due: Optional[str], due_text: Optional[str],
                          same_as: Optional[int], source_ref: str, source_kind: str, quote: str,
                          at: datetime) -> int:
        """Add a commitment, or note it was seen again: the id the model
        named (open or closed), the same open promise in other words, or a
        closed one this source already backed (an edited transcript or a
        session's later messages read again). Returns its id."""
        fp = self._fingerprint(direction, who, what)
        stamp = at.isoformat(timespec="seconds")
        base_ref = source_ref.split("?part=")[0].split("&part=")[0]
        with self._conn() as conn:
            # Lock before looking, so two scans can't both miss and insert.
            conn.execute("BEGIN IMMEDIATE")
            row = None
            if same_as:
                row = conn.execute("SELECT id, due FROM commitments WHERE id = ?", (same_as,)).fetchone()
            row = row or conn.execute("SELECT id, due FROM commitments WHERE fingerprint = ? AND status = 'open'",
                                      (fp,)).fetchone()
            row = row or conn.execute(
                "SELECT c.id, c.due FROM commitments c JOIN commitment_evidence e ON e.commitment_id = c.id "
                "WHERE c.fingerprint = ? AND (e.source_ref = ? OR e.source_ref LIKE ? OR e.source_ref LIKE ?) "
                "ORDER BY c.id DESC LIMIT 1", (fp, base_ref, base_ref + "?part=%", base_ref + "&part=%")).fetchone()
            if source_kind == "session":
                # Said in a session before the promise was closed: the old promise read
                # again (another session of the same work), not a new one.
                row = row or conn.execute(
                    "SELECT id, due FROM commitments WHERE fingerprint = ? AND status != 'open' AND closed_at >= ? "
                    "ORDER BY id DESC LIMIT 1", (fp, stamp)).fetchone()
            if row is None:
                cid = conn.execute(
                    "INSERT INTO commitments (direction, who, what, due, due_text, fingerprint, made_at, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (direction, who, what, due, due_text, fp, stamp, stamp)).lastrowid
                kind = "made"
            else:
                cid, kind = row["id"], "seen"
                conn.execute("UPDATE commitments SET last_seen = max(last_seen, ?) WHERE id = ?", (stamp, cid))
                if due and due != row["due"]:
                    conn.execute("UPDATE commitments SET due = ?, due_text = ? WHERE id = ?", (due, due_text, cid))
            conn.execute("INSERT OR IGNORE INTO commitment_evidence (commitment_id, kind, source_kind, source_ref, "
                         "quote, at) VALUES (?, ?, ?, ?, ?, ?)", (cid, kind, source_kind, source_ref, quote, stamp))
        return cid

    def close_commitment(self, cid: int, status: str, source_ref: Optional[str] = None, quote: Optional[str] = None,
                         at: Optional[datetime] = None) -> bool:
        """Mark an open commitment done or dropped (or reopen it with status
        'open'). Returns whether anything changed."""
        stamp = (at or datetime.now()).isoformat(timespec="seconds")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")  # a concurrent close sees this one
            row = conn.execute("SELECT status FROM commitments WHERE id = ?", (cid,)).fetchone()
            if row is None or row["status"] == status or (status != "open" and row["status"] != "open"):
                return False
            conn.execute("UPDATE commitments SET status = ?, closed_at = ? WHERE id = ?",
                         (status, None if status == "open" else stamp, cid))
            conn.execute("INSERT OR IGNORE INTO commitment_evidence (commitment_id, kind, source_kind, source_ref, "
                         "quote, at) VALUES (?, ?, ?, ?, ?, ?)",
                         (cid, "reopened" if status == "open" else status,
                          source_ref.split("://", 1)[1].split("/", 1)[0] if source_ref else "manual",
                          source_ref, quote, stamp))
        return True

    def get_commitments(self, status: Optional[str] = "open", limit: int = 200, ids: Optional[list[int]] = None) -> list[dict]:
        """Commitments, overdue and soonest due first, then newest."""
        sql, params = "SELECT * FROM commitments WHERE 1 = 1", []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if ids is not None:
            sql += f" AND id IN ({', '.join('?' * len(ids)) or 'NULL'})"
            params += ids
        try:
            with self._conn() as conn:
                rows = conn.execute(sql + " ORDER BY due IS NULL, due, made_at DESC LIMIT ?", (*params, limit)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]

    def get_commitment_evidence(self, ids: list[int]) -> dict[int, list[dict]]:
        if not ids:
            return {}
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM commitment_evidence WHERE commitment_id IN ({', '.join('?' * len(ids))}) "
                                "ORDER BY at, id", ids).fetchall()
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(r["commitment_id"], []).append(dict(r))
        return out

    def last_commitment_scan(self) -> Optional[datetime]:
        try:
            with self._conn() as conn:
                r = conn.execute("SELECT MAX(scanned_at) FROM commitment_scans").fetchone()
        except sqlite3.OperationalError:
            return None
        return datetime.fromisoformat(r[0]) if r and r[0] else None

    def commitment_scan_digest(self, source_ref: str) -> Optional[str]:
        with self._conn() as conn:
            r = conn.execute("SELECT digest FROM commitment_scans WHERE source_ref = ?", (source_ref,)).fetchone()
        return r[0] if r else None

    def mark_commitment_scanned(self, source_ref: str, digest: str):
        with self._conn() as conn:
            conn.execute("INSERT INTO commitment_scans (source_ref, digest, scanned_at) VALUES (?, ?, ?) "
                         "ON CONFLICT(source_ref) DO UPDATE SET digest = excluded.digest, scanned_at = excluded.scanned_at",
                         (source_ref, digest, datetime.now().isoformat(timespec="seconds")))

    # ── Daily Summaries ───────────────────────────────────────────

    def compute_daily_summary(self, target_date: date) -> DailySummary:
        """Compute a full daily summary from raw events."""
        from config.settings import get_settings
        productive_cats = get_settings().categories.PRODUCTIVE_CATEGORIES

        events = self.get_events_for_date(target_date)
        sessions = self.aggregate_sessions(target_date)

        summary = DailySummary(date=target_date)

        # Count category minutes from sessions.
        # Bug-4 fix: sum seconds first, divide to minutes once at the end.
        # The prior code did `session.duration_seconds // 60` per session,
        # truncating fractional minutes on every one of N sessions. On busy
        # days (300+ sessions) this silently dropped ~2h of real activity.
        secs = {
            "focus": 0,
            "writing": 0,
            "learning": 0,
            "communication": 0,
            "browsing": 0,
            "entertainment": 0,
            "idle": 0,
            "other": 0,
            "total": 0,
        }
        category_to_bucket = {
            "communication": "communication",
            "browsing": "browsing",
            "entertainment": "entertainment",
            "idle": "idle",
        }

        for session in sessions:
            s = session.duration_seconds
            if session.category in productive_cats:
                secs["focus"] += s
                if session.category == "writing":
                    secs["writing"] += s
                elif session.category == "learning":
                    secs["learning"] += s
            else:
                bucket = category_to_bucket.get(session.category, "other")
                secs[bucket] += s
            secs["total"] += s

        summary.focus_minutes = secs["focus"] // 60
        summary.writing_minutes = secs["writing"] // 60
        summary.learning_minutes = secs["learning"] // 60
        summary.communication_minutes = secs["communication"] // 60
        summary.browsing_minutes = secs["browsing"] // 60
        summary.entertainment_minutes = secs["entertainment"] // 60
        summary.other_minutes = secs["other"] // 60
        summary.total_tracked_minutes = secs["total"] // 60

        # Fix B: populate idle_minutes from raw events.
        # aggregate_sessions filters idle out before returning, so the
        # per-session sum above can't see it. Walk the raw events instead:
        # each contiguous run of is_idle events represents one idle stretch,
        # capped at IDLE_CAP to avoid counting sleep / overnight.
        IDLE_CAP = 600  # match aggregate_sessions' idle_cap
        idle_seconds = 0
        idle_start: Optional[datetime] = None
        for e in events:
            if e.is_idle:
                if idle_start is None:
                    idle_start = e.timestamp
            elif idle_start is not None:
                gap = int((e.timestamp - idle_start).total_seconds())
                idle_seconds += min(gap, IDLE_CAP)
                idle_start = None
        if idle_start is not None:
            # Trailing idle (no closing active event): count up to now or the
            # end of the day, whichever comes first, capped like the rest.
            day_end = datetime.combine(target_date + timedelta(days=1), datetime.min.time())
            gap = int((min(datetime.now(), day_end) - idle_start).total_seconds())
            idle_seconds += max(0, min(gap, IDLE_CAP))
        summary.idle_minutes = idle_seconds // 60

        # Fix E: app_switches = count of distinct non-idle activity blocks.
        # The old "productive↔non-productive flip" definition hid heavy
        # within-category switching (e.g. flipping between three projects
        # all in iTerm2 registered as zero switches). Session count is a
        # better felt-context-switching proxy until project attribution
        # lands. `sessions` is already idle-filtered by aggregate_sessions.
        summary.app_switches = len(sessions)

        # Fix D: longest focus streak — break on long communication breaks
        # AND idle gaps between sessions. The prior code happily merged a
        # 30-min coding block, a 2-hour idle stretch, and another 30-min
        # coding block into a "60-min streak" because idle was invisible
        # at this layer.
        STREAK_IDLE_BREAK_SECONDS = 300        # 5 min idle gap breaks streak
        STREAK_COMM_BREAK_SECONDS = 300        # 5 min Slack breaks streak
        max_streak = 0
        current_streak = 0
        prev_end: Optional[datetime] = None
        for session in sessions:
            inter_gap = (
                int((session.start_time - prev_end).total_seconds())
                if prev_end is not None else 0
            )
            if inter_gap > STREAK_IDLE_BREAK_SECONDS:
                current_streak = 0
            if session.category in productive_cats:
                current_streak += session.duration_seconds
                max_streak = max(max_streak, current_streak)
            elif (
                session.category == "communication"
                and session.duration_seconds <= STREAK_COMM_BREAK_SECONDS
            ):
                # Brief Slack reply while coding — keep the streak alive,
                # but DON'T add the comm time to the focus measurement.
                pass
            else:
                current_streak = 0
            prev_end = session.end_time
        summary.longest_focus_streak_minutes = max_streak // 60

        # Fix C: focus score — widen the practical scale.
        #   - productive_ratio weight 75 → 80 (more reward for productive %)
        #   - streak_bonus saturates at 2h → +20 max (was 1h → +15 max)
        #   - switch_penalty divisor 50 → 100 (calibrated to new app_switches
        #     definition, which is session-count not category-flip-count)
        #   - entertainment_penalty unchanged
        # Practical max ~100 for a great day, vs ~80 before.
        if summary.active_minutes > 0:
            focus_ratio = summary.focus_minutes / summary.active_minutes
            comm_ratio = summary.communication_minutes / summary.active_minutes
            productive_ratio = focus_ratio + (comm_ratio * 0.5)

            streak_bonus = min(summary.longest_focus_streak_minutes / 120, 1.0) * 20
            switch_penalty = min(summary.app_switches / 100, 1.0) * 10
            entertainment_penalty = min(
                summary.entertainment_minutes / summary.active_minutes, 0.3
            ) * 15
            summary.focus_score = max(0, min(100, int(
                productive_ratio * 80 + streak_bonus - switch_penalty - entertainment_penalty
            )))

        summary.sessions = sessions

        # Load saved AI summary if one exists
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM daily_summaries WHERE date = ?",
                (target_date.isoformat(),)
            ).fetchone()
            if row and row["ai_summary"]:
                summary.ai_summary = row["ai_summary"]
                # Read-only readers (the MCP server) skip migrations, so the
                # column can be missing until the daemon next starts.
                if "ai_summary_at" in row.keys() and row["ai_summary_at"]:
                    summary.ai_summary_at = datetime.fromisoformat(row["ai_summary_at"])
                if "ai_summary_stats" in row.keys() and row["ai_summary_stats"]:
                    summary.ai_summary_stats = json.loads(row["ai_summary_stats"])

        return summary

    def save_daily_summary(self, summary: DailySummary):
        with self._conn() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO daily_summaries
                (date, total_tracked_minutes, focus_minutes, communication_minutes,
                 browsing_minutes, entertainment_minutes, writing_minutes, learning_minutes,
                 other_minutes, idle_minutes, app_switches, longest_focus_streak_minutes,
                 focus_score, ai_summary, ai_summary_at, ai_summary_stats)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                summary.date.isoformat(),
                summary.total_tracked_minutes,
                summary.focus_minutes,
                summary.communication_minutes,
                summary.browsing_minutes,
                summary.entertainment_minutes,
                summary.writing_minutes,
                summary.learning_minutes,
                summary.other_minutes,
                summary.idle_minutes,
                summary.app_switches,
                summary.longest_focus_streak_minutes,
                summary.focus_score,
                summary.ai_summary,
                summary.ai_summary_at.isoformat(sep=" ", timespec="seconds") if summary.ai_summary_at else None,
                json.dumps(summary.ai_summary_stats) if summary.ai_summary_stats else None,
            ))

    def get_weekly_summaries(self, end_date: date, days: int = 7) -> list[DailySummary]:
        """Get daily summaries for the past N days."""
        start = end_date - timedelta(days=days - 1)
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM daily_summaries
                WHERE date BETWEEN ? AND ?
                ORDER BY date ASC
            """, (start.isoformat(), end_date.isoformat())).fetchall()

        return [
            DailySummary(
                date=date.fromisoformat(r["date"]),
                total_tracked_minutes=r["total_tracked_minutes"],
                focus_minutes=r["focus_minutes"],
                communication_minutes=r["communication_minutes"],
                browsing_minutes=r["browsing_minutes"],
                entertainment_minutes=r["entertainment_minutes"],
                writing_minutes=r["writing_minutes"],
                learning_minutes=r["learning_minutes"],
                other_minutes=r["other_minutes"],
                idle_minutes=r["idle_minutes"],
                app_switches=r["app_switches"],
                longest_focus_streak_minutes=r["longest_focus_streak_minutes"],
                focus_score=r["focus_score"],
                ai_summary=r["ai_summary"],
            )
            for r in rows
        ]

    # ── Daily Goals ───────────────────────────────────────────────

    def set_goal(self, target_date: date, category: str, target_minutes: int):
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO daily_goals (date, category, target_minutes)
                VALUES (?, ?, ?)
                ON CONFLICT(date, category) DO UPDATE SET target_minutes = excluded.target_minutes
            """, (target_date.isoformat(), category, target_minutes))

    def get_goals(self, target_date: date) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT category, target_minutes FROM daily_goals WHERE date = ?",
                (target_date.isoformat(),)
            ).fetchall()
        return [{"category": r["category"], "target_minutes": r["target_minutes"]} for r in rows]

    def delete_goal(self, target_date: date, category: str):
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM daily_goals WHERE date = ? AND category = ?",
                (target_date.isoformat(), category),
            )

    # ── URL Events ───────────────────────────────────────────────

    def insert_url_event(self, timestamp: datetime, url: str, domain: str,
                         page_title: str, app_name: str, category: str,
                         duration_seconds: int = 0):
        conn = self._get_persistent_conn()
        conn.execute("""
            INSERT INTO url_events (timestamp, url, domain, page_title, app_name, category, duration_seconds)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (timestamp.isoformat(), url, domain, page_title, app_name, category, duration_seconds))
        conn.commit()

    def get_url_events_for_date(self, target_date: date) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT * FROM url_events
                WHERE date(timestamp) = ?
                ORDER BY timestamp ASC
            """, (target_date.isoformat(),)).fetchall()
        return [dict(r) for r in rows]

    def get_domain_stats(self, target_date: date) -> list[dict]:
        """Get aggregated time per domain for a date."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT domain, category,
                       COUNT(*) as visit_count,
                       SUM(duration_seconds) as total_seconds
                FROM url_events
                WHERE date(timestamp) = ?
                GROUP BY domain
                ORDER BY total_seconds DESC
            """, (target_date.isoformat(),)).fetchall()
        return [dict(r) for r in rows]

    def get_domain_stats_range(self, start_date: date, end_date: date) -> list[dict]:
        """Get aggregated domain stats for a date range."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT domain, category,
                       COUNT(*) as visit_count,
                       SUM(duration_seconds) as total_seconds
                FROM url_events
                WHERE date(timestamp) BETWEEN ? AND ?
                GROUP BY domain
                ORDER BY total_seconds DESC
            """, (start_date.isoformat(), end_date.isoformat())).fetchall()
        return [dict(r) for r in rows]

    # ── Heatmap ──────────────────────────────────────────────────

    def get_heatmap_data(self, days: int = 180) -> list[dict]:
        """Get focus_score per day for the heatmap."""
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT date, focus_score, total_tracked_minutes, focus_minutes
                FROM daily_summaries
                WHERE date >= ?
                ORDER BY date ASC
            """, (cutoff,)).fetchall()
        return [dict(r) for r in rows]

    # ── Comparison ───────────────────────────────────────────────

    def get_comparison(self, date_a: date, date_b: date) -> dict:
        """Return full summaries for two days for side-by-side comparison."""
        sum_a = self.compute_daily_summary(date_a)
        sum_b = self.compute_daily_summary(date_b)

        def summary_to_dict(s: DailySummary) -> dict:
            return {
                "date": s.date.isoformat(),
                "total_tracked_minutes": s.total_tracked_minutes,
                "focus_minutes": s.focus_minutes,
                "focus_percentage": s.focus_percentage,
                "focus_score": s.focus_score,
                "app_switches": s.app_switches,
                "longest_focus_streak_minutes": s.longest_focus_streak_minutes,
                "communication_minutes": s.communication_minutes,
                "browsing_minutes": s.browsing_minutes,
                "entertainment_minutes": s.entertainment_minutes,
                "writing_minutes": s.writing_minutes,
                "learning_minutes": s.learning_minutes,
                "categories": s.category_breakdown(),
            }

        return {
            "day_a": summary_to_dict(sum_a),
            "day_b": summary_to_dict(sum_b),
        }

    # ── Cleanup ───────────────────────────────────────────────────

    def cleanup_old_data(self, event_retention_days: int = 0) -> list[str]:
        """Delete activity older than its retention period. 0 means keep forever.
        Screenshot rows (screen text), agent sessions, git commits, calendar events and transcripts count as activity. Returns the image
        paths of deleted screenshot rows that still had one, for the caller
        to delete (usually none: images are purged much sooner)."""
        with self._conn() as conn:
            if event_retention_days <= 0:
                return []
            cutoff = (datetime.now() - timedelta(days=event_retention_days)).isoformat()
            images = [r["filepath"] for r in conn.execute(
                "SELECT filepath FROM screenshots WHERE timestamp < ? AND filepath != ''", (cutoff,)
            )]
            conn.execute("DELETE FROM screenshots WHERE timestamp < ?", (cutoff,))
            conn.execute("DELETE FROM window_events WHERE timestamp < ?", (cutoff,))
            conn.execute("DELETE FROM sessions WHERE start_time < ?", (cutoff,))
            conn.execute("DELETE FROM url_events WHERE timestamp < ?", (cutoff,))
            conn.execute("""DELETE FROM agent_messages WHERE session_id IN
                (SELECT session_id FROM agent_sessions WHERE ended_at < ?)""", (cutoff,))
            conn.execute("DELETE FROM agent_sessions WHERE ended_at < ?", (cutoff,))
            # Its delete trigger drops the commits' search entries too.
            conn.execute("DELETE FROM git_commits WHERE committed_at < ?", (cutoff,))
            conn.execute('DELETE FROM calendar_events WHERE "end" < ?', (cutoff,))
            conn.execute("DELETE FROM transcripts WHERE started_at < ?", (cutoff,))  # triggers clear search
        return images
