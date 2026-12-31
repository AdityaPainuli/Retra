"""The Obsidian vault follows the graph: one note per entity, and daily notes
that link to those notes instead of to every app and website they mention.

Entity notes are a projection like the graph itself: rewritten whole from the
entity tables, never edited by hand (they carry `retra_entity` in their
frontmatter, and only notes that do are ever replaced or removed)."""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from ontology.build import CONTACT_WINDOWS, norm, title_contacts
from ontology.schema import Ontology

MARK = "retra_entity"
# What the daily notes linked to before there was a graph: a note per app,
# category, website and raw project name.
OLD_FOLDERS = ("Apps", "Categories", "Domains", "Projects")
_DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_NAV_RE = re.compile(r"^⬅️ .*Previous Day.*$|^.*➡️ .*Next Day.*$", re.M)
_GRAPH_SECTIONS_RE = re.compile(r"^## (?:🧑‍💻 Coding|👥 People)\n\n.*?\n\n", re.M | re.S)
_OLD_LINK_RE = re.compile(r"\[\[(Apps|Categories|Projects|Domains|Interests)/([^\[\]|\\]+)\\?\|([^\[\]]+)\]\]")


def note_name(name: str) -> str:
    """A name as a file name Obsidian can link to."""
    return re.sub(r"\s+", " ", re.sub(r'[\[\]#^|\\/:*?"<>]', "-", name)).strip(" .") or "unnamed"


def _fmt_day(stamp: Optional[str]) -> str:
    return (stamp or "")[:10]


class Links:
    """Resolves what a daily note mentions (a project name, a website, the
    people of a day) to the entity's note, or to nothing."""

    def __init__(self, conn, onto: Ontology, is_private: Callable[[str], bool] = lambda text: False):
        self.conn, self.onto, self.is_private = conn, onto, is_private
        self.entities = {r["id"]: dict(r, fields=json.loads(r["fields"])) for r in conn.execute(
            "SELECT id, type, name, fields, first_seen, last_seen FROM entities ORDER BY type, name, id")}
        self.note: dict[str, str] = {}
        taken: set[str] = set()
        for e in self.entities.values():
            if not (folder := onto.vault_folder(e["type"])):
                continue
            path = f"{folder}/{note_name(e['name'])}"
            while path.lower() in taken:  # two entities one letter-case apart
                path += " (2)"
            taken.add(path.lower())
            self.note[e["id"]] = path
        self._alias = {(r["type"], r["alias_norm"]): r["entity_id"]
                       for r in conn.execute("SELECT type, alias_norm, entity_id FROM entity_aliases")}
        self._interest = {d: e["id"] for e in self.entities.values() if e["type"] == "Interest"
                          for d in e["fields"].get("domains") or []}
        firsts = defaultdict(list)
        for e in self.entities.values():
            if e["type"] == "Person" and e["fields"].get("name_norm"):
                firsts[e["fields"]["name_norm"].split()[0]].append(e["id"])
        self._first_name = {word: ids[0] for word, ids in firsts.items() if len(ids) == 1}
        self._contacts: Optional[dict[str, set[str]]] = None
        self._coding: Optional[dict[str, dict[str, list[int]]]] = None

    def link(self, entity_id: Optional[str], text: Optional[str] = None) -> Optional[str]:
        if entity_id not in self.note:
            return None
        return f"[[{self.note[entity_id]}|{text or self.entities[entity_id]['name']}]]"

    def project(self, name: str) -> Optional[str]:
        """The id of the project a raw name (folder, repo, owner/repo) belongs to."""
        for candidate in (name, name.rsplit("/", 1)[-1]):
            if eid := self._alias.get(("Project", norm(candidate))):
                return eid
        return None

    def interest(self, domain: str) -> Optional[str]:
        return self._interest.get(domain.lower())

    def person(self, name: str) -> Optional[str]:
        n = norm(re.sub(r"\([^)]*\)", "", name))
        eid = self._alias.get(("Person", n)) or (self._first_name.get(n.split()[0]) if n else None)
        return None if eid is None or self.entities[eid]["fields"].get("is_me") else eid

    def people_on(self, day: str) -> list[str]:
        """Who I met, called, chatted with or promised something on a day."""
        if self._contacts is None:
            found: dict[str, set[str]] = defaultdict(set)
            for r in self.conn.execute(
                    "SELECT r.entity_id, substr(r.at, 1, 10) AS day FROM entity_refs r JOIN entities e "
                    "ON e.id = r.entity_id WHERE e.type = 'Person' AND r.at IS NOT NULL "
                    "AND r.record_kind IN ('Meeting', 'Commitment')"):
                if not self.entities[r["entity_id"]]["fields"].get("is_me"):
                    found[r["day"]].add(r["entity_id"])
            for r in self.conn.execute(
                    f"SELECT substr(timestamp, 1, 10) AS day, app_name AS app, window_title AS t FROM window_events "
                    f"WHERE {CONTACT_WINDOWS} GROUP BY 1, 2, 3"):
                if self.is_private(r["t"]) or not (contact := title_contacts(r["app"], r["t"])):
                    continue
                found[r["day"]].update(eid for name in contact[1] if (eid := self.person(name)))
            self._contacts = found
        return sorted(self._contacts.get(day, ()), key=lambda eid: self.entities[eid]["name"].lower())


    def coding_on(self, day: str) -> list[tuple[str, int, int]]:
        """The projects I committed to or prompted an agent in on a day:
        (project, commits, prompts), the busiest first."""
        if self._coding is None:
            found: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
            for r in self.conn.execute(
                    "SELECT entity_id, substr(at, 1, 10) AS day, count(*) AS n FROM entity_refs "
                    "WHERE record_kind = 'Commit' AND edge = 'IN_PROJECT' AND at IS NOT NULL GROUP BY 1, 2"):
                found[r["day"]][r["entity_id"]][0] = r["n"]
            for r in self.conn.execute(
                    "SELECT r.entity_id, substr(m.timestamp, 1, 10) AS day, count(DISTINCT m.timestamp) AS n "
                    "FROM agent_messages m "
                    "JOIN entity_refs r ON r.record_ref = m.session_id AND r.record_kind = 'Session' "
                    "AND r.edge = 'IN_PROJECT' WHERE m.kind = 'prompt' GROUP BY 1, 2"):
                found[r["day"]][r["entity_id"]][1] = r["n"]
            self._coding = found
        return sorted(((eid, c, p) for eid, (c, p) in (self._coding.get(day) or {}).items() if eid in self.note),
                      key=lambda x: (-(x[1] + x[2]), self.entities[x[0]]["name"].lower()))


# ── entity notes ──────────────────────────────────────────────────

def _rows(pairs: list[tuple[str, object]]) -> list[str]:
    kept = [(k, v) for k, v in pairs if v not in (None, "", 0, [])]
    return ["| | |", "|---|---|", *(f"| {k} | {v} |" for k, v in kept), ""] if kept else []


def _section(title: str, items: list[str]) -> list[str]:
    return [f"## {title}", "", *(f"- {i}" for i in items), ""] if items else []


def render_entity(links: Links, entity_id: str) -> str:
    e = links.entities[entity_id]
    f, type_ = e["fields"], e["type"]
    conn = links.conn
    out_edges = defaultdict(list)
    in_edges = defaultdict(list)
    for r in conn.execute("SELECT src, edge, dst FROM entity_edges WHERE src = ? OR dst = ?", (entity_id, entity_id)):
        (out_edges if r["src"] == entity_id else in_edges)[r["edge"]].append(r["dst"] if r["src"] == entity_id else r["src"])

    def linked(ids: list[str]) -> list[str]:
        return sorted((link for i in ids if (link := links.link(i))), key=str.lower)

    aliases = sorted({r["alias"] for r in conn.execute(
        "SELECT alias FROM entity_aliases WHERE entity_id = ?", (entity_id,))
        if "@" not in r["alias"] and "/" not in r["alias"] and r["alias"] != e["name"]}, key=str.lower)
    lines = ["---", f"type: {type_.lower()}", f"{MARK}: {entity_id}"]
    aliases = sorted(sorted(aliases, key=len)[:10], key=str.lower)  # a project has a name per worktree
    if aliases:
        lines.append("aliases: [" + ", ".join(json.dumps(a, ensure_ascii=False) for a in aliases) + "]")
    if f.get("kind"):
        lines.append(f"kind: {f['kind']}")
    lines += [f"tags: [retra, {type_.lower()}]", "---", "", f"# {e['name']}", ""]

    if type_ == "Project":
        about = [f"{f['kind'].replace('_', ' ').capitalize()} project"] if f.get("kind") else []
        about += [f"owned by {x}" for x in linked(out_edges["OWNED_BY"])]
        about += [f"part of {x}" for x in linked(out_edges["PART_OF"])]
        lines += [" · ".join(about), ""] if about else []
        active = " to ".join(d for d in (_fmt_day(f.get("first_active")), _fmt_day(f.get("last_active"))) if d)
        lines += _rows([("Active", active), ("Commits", f.get("commits")), ("Coding sessions", f.get("sessions")),
                        ("Facts in the wiki", f.get("facts")),
                        ("Wiki page", ", ".join(f"`retra-wiki/{p}.md`" for p in f.get("wiki_pages") or []))])
        lines += _section("Parts", linked(in_edges["PART_OF"]))
    elif type_ == "Person":
        orgs = linked(out_edges["MEMBER_OF"])
        lines += ["Me.", ""] if f.get("is_me") else []
        lines += [f"Member of {', '.join(orgs)}", ""] if orgs else []
        promises = f.get("commitments")
        lines += _rows([("Last contact", _fmt_day(f.get("last_contact"))), ("Chat windows", f.get("chat_events")),
                        ("Call windows", f.get("call_events")), ("Meetings", f.get("meetings")),
                        ("Promises", f"{f.get('open_commitments', 0)} open of {promises}" if promises else None),
                        ("Facts in the wiki", f.get("facts")),
                        ("Wiki page", ", ".join(f"`retra-wiki/{p}.md`" for p in f.get("wiki_pages") or []))])
        open_ = conn.execute(
            "SELECT c.direction, c.what, c.due FROM commitments c JOIN entity_refs r ON r.record_ref = CAST(c.id AS TEXT) "
            "WHERE r.entity_id = ? AND r.record_kind = 'Commitment' AND r.edge IN ('OWED_TO', 'OWED_BY') "
            "AND c.status = 'open' ORDER BY c.due IS NULL, c.due, c.id", (entity_id,)).fetchall()
        lines += _section("Open promises", [
            f"{'I owe' if r['direction'] == 'mine' else 'Owes me'}: {r['what']}" + (f" (due {r['due']})" if r["due"] else "")
            for r in open_])
    elif type_ == "Organization":
        lines += _rows([("Domain", f.get("domain"))])
        lines += _section("People", linked(in_edges["MEMBER_OF"]))
        lines += _section("Projects", linked(in_edges["OWNED_BY"]))
    elif type_ == "Interest":
        lines += _rows([("Kind", f.get("kind")), ("Hours", f.get("hours")), ("Days", f.get("days")),
                        ("Seen", " to ".join(d for d in (_fmt_day(e["first_seen"]), _fmt_day(e["last_seen"])) if d))])
        lines += _section("Websites", [f"`{d}`" for d in sorted(f.get("domains") or [])])
    else:  # Topic
        lines += _rows([("Facts in the wiki", f.get("facts")),
                        ("Wiki page", ", ".join(f"`retra-wiki/{p}.md`" for p in f.get("wiki_pages") or []))])
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n"


def write_entity_notes(links: Links, out_dir: Path) -> dict:
    """Write every entity's note and drop the notes of entities that are gone."""
    wanted = {path: render_entity(links, eid) for eid, path in links.note.items()}
    written = removed = 0
    for path, text in wanted.items():
        file = out_dir / f"{path}.md"
        if not file.exists() or file.read_text(encoding="utf-8") != text:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
            written += 1
    for folder in {p.split("/")[0] for p in wanted} | {f for t in links.onto.entities if (f := links.onto.vault_folder(t))}:
        for file in sorted((out_dir / folder).glob("*.md")) if (out_dir / folder).is_dir() else []:
            if f"{folder}/{file.stem}" not in wanted and re.search(rf"^{MARK}: ", file.read_text(encoding="utf-8")[:400], re.M):
                file.unlink()
                removed += 1
    return {"notes": len(wanted), "written": written, "removed": removed}


# ── daily notes ───────────────────────────────────────────────────

def nav_line(day: str, days: list[str]) -> str:
    """Links to the nearest days that have a note, so none points at nothing."""
    before = max((d for d in days if d < day), default=None)
    after = min((d for d in days if d > day), default=None)
    return " · ".join(part for part in (f"⬅️ [[{before}|Previous Day]]" if before else None,
                                        f"➡️ [[{after}|Next Day]]" if after else None) if part)


def graph_sections(links: Links, day: str) -> list[str]:
    """What the graph adds to a day: the projects coded in and the people involved."""
    def count(n: int, word: str) -> Optional[str]:
        return f"{n} {word}{'' if n == 1 else 's'}" if n else None

    coding = [f"- {links.link(eid)} — " + ", ".join(x for x in (count(c, "commit"), count(p, "prompt")) if x)
              for eid, c, p in links.coding_on(day)]
    people = [links.link(eid) for eid in links.people_on(day)]
    return ([*(["## 🧑‍💻 Coding", "", *coding, ""] if coding else []),
             *(["## 👥 People", "", " · ".join(people), ""] if people else [])])


def relink(text: str, links: Links, day: str, days: list[str]) -> str:
    """A daily note with its links pointed at entity notes: a project name at
    its project, a website at the interest it belongs to, and plain text for
    what is no entity (apps, categories, websites and names nobody claimed)."""
    def swap(m: re.Match) -> str:
        folder, target, shown = m.group(1), m.group(2), m.group(3)
        if folder == "Projects":
            return links.link(links.project(target), shown) or links.link(links.project(shown), shown) or shown
        if folder in ("Domains", "Interests"):
            return links.link(links.interest(shown), shown) or shown
        return shown

    text = _OLD_LINK_RE.sub(swap, text)
    nav = nav_line(day, days)
    text = _NAV_RE.sub(lambda m: nav, text, count=1) if _NAV_RE.search(text) else text
    section = "\n".join(graph_sections(links, day))
    text = _GRAPH_SECTIONS_RE.sub("", text)
    if section:
        at = next((i for i in (text.find("## 🤖 AI Reflection"), text.find("## 📋 Top Sessions")) if i >= 0), None)
        text = text[:at] + section + "\n" + text[at:] if at is not None else text.rstrip("\n") + "\n\n" + section
    return text


def day_notes(out_dir: Path) -> dict[str, Path]:
    return {m.group(1): p for p in sorted(out_dir.glob("*.md")) if (m := _DAY_FILE_RE.match(p.name))}


def plan(links: Links, out_dir: Path) -> dict:
    """What bringing an older vault in line with the graph would do."""
    notes = day_notes(out_dir)
    days = sorted(notes)
    changed = {day: new for day, p in notes.items()
               if (new := relink(old := p.read_text(encoding="utf-8"), links, day, days)) != old}
    old = {name: sum(1 for f in (out_dir / name).glob("*.md")
                     if not re.search(rf"^{MARK}: ", f.read_text(encoding="utf-8")[:400], re.M))
           for name in OLD_FOLDERS if (out_dir / name).is_dir()}
    return {"daily": changed, "old": {k: v for k, v in old.items() if v}, "entities": len(links.note)}


def apply(links: Links, out_dir: Path, todo: dict, today: Optional[date] = None) -> Optional[Path]:
    """Move the old per-app, per-website and per-name notes out of the vault
    (kept beside it, not deleted), point the daily notes at entities, and
    write the entity notes. Returns where the old notes went."""
    archive = None
    if todo["old"]:
        archive = out_dir.parent / f"{out_dir.name}.archive-pre-ontology-{(today or date.today()):%Y%m%d}"
        archive.mkdir(parents=True, exist_ok=True)
        for name in todo["old"]:
            (archive / name).mkdir(exist_ok=True)
            for f in sorted((out_dir / name).glob("*.md")):
                if not re.search(rf"^{MARK}: ", f.read_text(encoding="utf-8")[:400], re.M):
                    shutil.move(str(f), str(archive / name / f.name))
            if not any((out_dir / name).iterdir()):
                (out_dir / name).rmdir()
    notes = day_notes(out_dir)
    for day, text in todo["daily"].items():
        notes[day].write_text(text, encoding="utf-8")
    write_entity_notes(links, out_dir)
    return archive
