"""
Retra Obsidian Export
Generates the daily notes of the Obsidian vault.

The vault follows the graph (ontology/vault.py): a day links to the
projects, people and interests it involved, each of which is one note,
so Obsidian's graph view shows entities and the days around them.

Vault structure:
  Retra/
    2026-04-02.md                 ← daily notes, linked to the nearest days
    Projects/retra.md             ← one note per entity, written from the graph
    People/, Organizations/, Interests/, Topics/
"""

from datetime import date, datetime
from pathlib import Path
from typing import Optional

from storage.models import DailySummary, Session
from storage.database import Database
from export.summarizer import generate_summary, detect_projects
from config.settings import get_settings, DB_PATH
from export import pipeline_status
from ontology import vault


# Category emoji map
CATEGORY_EMOJI = {
    "coding": "🟡",
    "communication": "🔵",
    "browsing": "🟣",
    "entertainment": "🔴",
    "writing": "🟢",
    "learning": "🩵",
    "idle": "⚫",
    "other": "⚪",
}

CATEGORY_LABELS = {
    "coding": "Deep Work",
    "communication": "Communication",
    "browsing": "Browsing",
    "entertainment": "Entertainment",
    "writing": "Writing",
    "learning": "Learning",
    "idle": "Idle / Away",
    "other": "Other",
}


def generate_daily_note(
    target_date: Optional[date] = None,
    include_ai_summary: bool = True,
    prefer_cached_ai: bool = True,
    links: Optional["vault.Links"] = None,
    days: Optional[list[str]] = None,
) -> str:
    """
    Generate a full Obsidian daily note for the given date.
    Returns the markdown content as a string.

    prefer_cached_ai: if True, use the previously-saved AI summary from the DB
    instead of calling Claude API again. Set False to force regeneration.
    """
    if target_date is None:
        target_date = date.today()

    db = Database(DB_PATH)
    summary = db.compute_daily_summary(target_date)

    ai_text = None
    if include_ai_summary:
        # Prefer cached — compute_daily_summary already loaded it into
        # summary.ai_summary if one exists in the daily_summaries table.
        # Today is still being captured, so a reflection cached this morning
        # would be stale by the 23:00 export. Only reuse it for past days.
        if prefer_cached_ai and summary.ai_summary and target_date < date.today():
            ai_text = summary.ai_summary
        elif summary.total_tracked_minutes > 30:
            ai_text = generate_summary(summary)
            if ai_text:
                summary.set_reflection(ai_text)
            pipeline_status.record("ai_summary", ok=bool(ai_text))

    # Persist stats even when the AI call fails, so trends and rollups
    # don't lose the day. compute_daily_summary already loaded any cached
    # ai_summary, so this never wipes a previous reflection.
    db.save_daily_summary(summary)

    projects = detect_projects(summary)
    domains = _extract_domains(summary.sessions)

    return _render_markdown(summary, ai_text, projects, domains, links, days)


def _render_markdown(
    summary: DailySummary,
    ai_summary: Optional[str] = None,
    projects: Optional[dict[str, int]] = None,
    domains: Optional[dict[str, int]] = None,
    links: Optional["vault.Links"] = None,
    days: Optional[list[str]] = None,
) -> str:
    """Render the daily note. It links to what the graph knows (`links`): a
    project name to its project, a website to the interest it belongs to,
    the people of the day. Apps, categories and names nobody claimed stay
    plain text, so the vault's graph shows entities, not every app and site."""
    d = summary.date
    day_name = d.strftime("%A")
    date_display = d.strftime("%B %d, %Y")
    short_date = d.strftime("%Y-%m-%d")

    # One line per project entity: the names of one project add up.
    project_lines: dict[str, int] = {}
    for proj, mins in (projects or {}).items():
        shown = (links.link(links.project(proj)) if links else None) or proj
        project_lines[shown] = project_lines.get(shown, 0) + mins

    # Collect all unique apps used
    apps_used = []
    seen_apps = set()
    for s in summary.sessions:
        if s.app_name not in seen_apps and s.category != "idle":
            seen_apps.add(s.app_name)
            apps_used.append(s.app_name)

    # Build frontmatter tags from categories + projects
    fm_tags = ["retra", "daily-review"]
    active_categories = [cat["name"].lower().replace(" ", "-") for cat in summary.category_breakdown() if cat["minutes"] > 0]
    fm_tags.extend(active_categories)
    if projects:
        fm_tags.extend(p.lower().replace("/", "-") for p in projects)

    lines = []

    # ── Frontmatter ──
    lines.append("---")
    lines.append(f"date: {short_date}")
    lines.append(f"type: daily-review")
    lines.append(f"focus_score: {summary.focus_score}")
    lines.append(f"total_tracked: {summary.total_tracked_display()}")
    lines.append(f"deep_work: {_fmt_min(summary.focus_minutes)}")
    lines.append(f"apps: [{', '.join(apps_used)}]")
    if projects:
        lines.append(f"projects: [{', '.join(projects.keys())}]")
    lines.append(f"tags: [{', '.join(fm_tags)}]")
    lines.append("---")
    lines.append("")

    # ── Nav links ──
    if nav := vault.nav_line(short_date, days or []):
        lines.append(nav)
        lines.append("")

    # ── Header ──
    lines.append(f"# 📊 Retra — {day_name[:3]}, {date_display}")
    lines.append("")

    # ── Quick Stats ──
    lines.append("> [!info] Quick Stats")
    lines.append(f"> 🎯 **Focus Score:** {summary.focus_score}/100 · "
                 f"⏱️ **Tracked:** {summary.total_tracked_display()} · "
                 f"🔥 **Deep Work:** {_fmt_min(summary.focus_minutes)} · "
                 f"⚡ **Longest Streak:** {summary.longest_focus_streak_minutes}m · "
                 f"🔄 **Switches:** {summary.app_switches}")
    lines.append("")

    # ── Timeline (with [[App]] links) ──
    lines.append("## 🕐 Timeline")
    lines.append("")

    for session in summary.sessions:
        if session.duration_seconds < 30:
            continue
        emoji = CATEGORY_EMOJI.get(session.category, "⚪")
        start = session.start_time.strftime("%H:%M")
        end = session.end_time.strftime("%H:%M")
        title = session.window_titles[0] if session.window_titles else ""
        title_display = f" — {title}" if title else ""
        lines.append(f"{emoji} `{start}–{end}` **{session.app_name}**{title_display}")

    lines.append("")

    # ── Category Breakdown (with [[Category]] links) ──
    lines.append("## 📊 Focus Summary")
    lines.append("")
    lines.append("| Category | Time | % of Day |")
    lines.append("|----------|------|----------|")

    active = summary.active_minutes or 1
    for cat in summary.category_breakdown():
        if cat["minutes"] > 0:
            pct = round((cat["minutes"] / active) * 100)
            lines.append(f"| {cat['name']} | {_fmt_min(cat['minutes'])} | {pct}% |")

    lines.append("")

    # ── Projects (with [[Project]] links) ──
    if projects:
        lines.append("## 🗂️ Projects")
        lines.append("")
        for shown, mins in sorted(project_lines.items(), key=lambda x: -x[1]):
            lines.append(f"- {shown} — {_fmt_min(mins)}")
        lines.append("")

    # ── Top Domains (with [[Domain]] links) ──
    if domains:
        lines.append("## 🌐 Top Domains")
        lines.append("")
        for domain, mins in sorted(domains.items(), key=lambda x: -x[1])[:10]:
            if mins >= 1:
                shown = (links.link(links.interest(domain), domain) if links else None) or domain
                lines.append(f"- {shown} — {_fmt_min(mins)}")
        lines.append("")

    if links:
        lines.extend(vault.graph_sections(links, short_date))

    # ── AI Reflection ──
    if ai_summary:
        lines.append("## 🤖 AI Reflection")
        lines.append("")
        lines.append(ai_summary)
        lines.append("")

    # ── Top Sessions (with [[App]] links) ──
    lines.append("## 📋 Top Sessions")
    lines.append("")

    top_sessions = sorted(
        [s for s in summary.sessions if s.category != "idle"],
        key=lambda s: s.duration_seconds,
        reverse=True,
    )[:5]

    for s in top_sessions:
        emoji = CATEGORY_EMOJI.get(s.category, "⚪")
        titles = " → ".join(s.window_titles[:3]) if s.window_titles else ""
        lines.append(f"- {emoji} **{s.app_name}** ({s.duration_display}) · "
                     f"{CATEGORY_LABELS.get(s.category, 'Other')} — {titles}")

    lines.append("")

    # ── Apps Used ──
    lines.append("## 🖥️ Apps Used")
    lines.append("")
    lines.append(" · ".join(apps_used))
    lines.append("")

    # ── Footer ──
    lines.append("---")
    lines.append(f"*Generated by Retra at {datetime.now().strftime('%H:%M')}*")

    return "\n".join(lines)


def _fmt_min(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    if h > 0:
        return f"{h}h {m}m" if m > 0 else f"{h}h"
    return f"{m}m"


def _extract_domains(sessions: list[Session]) -> dict[str, int]:
    """Extract domains from sessions and estimate minutes per domain.

    Splits each session's seconds evenly across its observed domains, then
    converts to minutes once at the end. The prior code divided minutes
    per session, losing fractional minutes on every browse session.
    """
    domain_secs: dict[str, int] = {}
    for s in sessions:
        if not s.domains or s.duration_seconds <= 0:
            continue
        per_domain = s.duration_seconds // len(s.domains)
        for d in s.domains:
            domain_secs[d] = domain_secs.get(d, 0) + per_domain
    return {d: secs // 60 for d, secs in domain_secs.items()}


def export_to_obsidian(
    target_date: Optional[date] = None,
    compile_wiki: bool = True,
    prefer_cached_ai: bool = True,
):
    """Generate and write the daily note + linked notes to the Obsidian vault.

    compile_wiki: if False, skip the LLM wiki compile step. Use this for
    bulk historical re-exports so no Claude API calls happen.
    prefer_cached_ai: passed to generate_daily_note — when True, reuses the
    cached AI reflection from the DB instead of regenerating.
    """
    if target_date is None:
        target_date = date.today()
    try:
        filepath = _write_daily_notes(target_date, prefer_cached_ai)
    except Exception as e:
        pipeline_status.record("journal", ok=False, detail=str(e))
        raise
    pipeline_status.record("journal", ok=True)

    if compile_wiki:
        try:
            from export.wiki_compiler import compile_daily_note
            compile_daily_note(target_date)
        except Exception as e:
            print(f"[Retra] Wiki compile skipped: {e}")
            pipeline_status.record("wiki", ok=False, detail=str(e))

    try:
        write_entity_notes()  # after the compile, which rebuilds the graph
    except Exception as e:
        print(f"[Retra] Entity notes skipped: {e}")

    return filepath


def _graph_links(conn) -> Optional["vault.Links"]:
    """What the graph knows, for the notes to link to. None before the first
    build of the graph: the notes are then written without links."""
    from mcp_server.store import redact_text
    from ontology.schema import load
    try:
        if not conn.execute("SELECT 1 FROM entities LIMIT 1").fetchone():
            return None
        return vault.Links(conn, load(), is_private=lambda text: redact_text(text) != text)
    except Exception as e:
        print(f"[Retra] Notes written without entity links: {e}")
        return None


def write_entity_notes() -> Optional[dict]:
    """One note per entity of the graph, in the vault's folders."""
    with Database(DB_PATH)._conn() as conn:
        links = _graph_links(conn)
        return vault.write_entity_notes(links, get_settings().obsidian.output_dir) if links else None


def _write_daily_notes(target_date: date, prefer_cached_ai: bool) -> Path:
    """Write the daily note, linked to the graph's entities."""
    settings = get_settings()
    output_dir = settings.obsidian.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    short_date = target_date.strftime("%Y-%m-%d")
    days = sorted(set(vault.day_notes(output_dir)) | {short_date})
    with Database(DB_PATH)._conn() as conn:
        content = generate_daily_note(
            target_date,
            include_ai_summary=True,
            prefer_cached_ai=prefer_cached_ai,
            links=_graph_links(conn),
            days=days,
        )
    filepath = output_dir / f"{short_date}.md"
    is_new = not filepath.exists()
    filepath.write_text(content, encoding="utf-8")

    # A new day gives its neighbours a day to point at.
    if is_new:
        notes = vault.day_notes(output_dir)
        for other in (max((d for d in days if d < short_date), default=None),
                      min((d for d in days if d > short_date), default=None)):
            if other and (text := notes[other].read_text(encoding="utf-8")) and vault._NAV_RE.search(text):
                notes[other].write_text(vault._NAV_RE.sub(lambda m: vault.nav_line(other, days), text, count=1),
                                        encoding="utf-8")

    print(f"[Retra] Journal exported to: {filepath}")
    return filepath
