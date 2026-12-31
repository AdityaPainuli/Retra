"""
Keep the wiki's pages where the graph says they belong: one page per entity,
in the folder its type calls for (`wiki.folder` in the ontology). Pages are
moved as they are; no model is called and no page text is rewritten beyond
its `type:` line and the links that pointed at the old path.
"""

import json
import re
import sqlite3
from datetime import date
from pathlib import Path

from ontology.build import Graph
from ontology.schema import Ontology


def plan(graph: Graph, onto: Ontology, wiki_dir: Path) -> dict:
    """What `apply` would do: `moves` as (from, to) page paths without the
    extension, and `blocked` moves whose target already exists."""
    moves, blocked = [], []
    for e in sorted(graph.entities.values(), key=lambda e: (e.type, e.name.lower())):
        folder = onto.wiki_folder(e.type)
        for page in e.fields.get("wiki_pages", []):
            if not folder or page.split("/", 1)[0] == folder:
                continue
            target = f"{folder}/{page.split('/', 1)[1]}"
            (blocked if (wiki_dir / f"{target}.md").exists() else moves).append((page, target))
    return {"moves": moves, "blocked": blocked}


def _retype(text: str, type_: str) -> str:
    if not text.startswith("---\n") or (end := text.find("\n---", 4)) < 0:
        return text
    front, n = re.subn(r"^type:.*$", f"type: {type_}", text[:end], count=1, flags=re.M)
    return (front if n else text[:end] + f"\ntype: {type_}") + text[end:]


def apply(conn: sqlite3.Connection, onto: Ontology, wiki_dir: Path, moves: list[tuple[str, str]],
          manifest_path: Path, history=None) -> list[str]:
    """Move the pages, then repoint everything that named the old paths:
    links in every page, stored facts, the compile manifest and the index.
    One commit in the wiki's history. Returns the new paths."""
    from export import wiki_compiler, wiki_history

    history = history or wiki_history
    types = {onto.wiki_folder(t): onto.entities[t]["wiki"]["type"] for t in onto.identity_types() if onto.wiki_folder(t)}
    if not moves:
        return []
    with history.lock():
        for old, new in moves:
            src, dst = wiki_dir / f"{old}.md", wiki_dir / f"{new}.md"
            if dst.exists():
                raise FileExistsError(f"{new}.md already exists")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(_retype(src.read_text(encoding="utf-8"), types[new.split("/", 1)[0]]), encoding="utf-8")
            src.unlink()

        link = re.compile(r"\[\[(" + "|".join(re.escape(old) for old, _ in moves) + r")(?:\.md)?(?=[\]|#])")
        target = dict(moves)
        for path in wiki_dir.rglob("*.md"):
            if path.name in ("index.md", "CLAUDE.md") or "_quarantine" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            changed = link.sub(lambda m: "[[" + target[m.group(1)], text)
            if changed != text:
                path.write_text(changed, encoding="utf-8")

        with conn:
            for old, new in moves:
                conn.execute("UPDATE wiki_claims SET page = ? WHERE page = ?", (f"{new}.md", f"{old}.md"))

        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            pages = manifest.get("pages", {})
            for old, new in moves:
                if entry := pages.pop(f"{old}.md", None):
                    entry["page_hash"] = wiki_compiler._page_hash((wiki_dir / f"{new}.md").read_text(encoding="utf-8"))
                    pages[f"{new}.md"] = entry
            wiki_compiler._write_json(manifest_path, manifest)

        wiki_compiler._rebuild_index(wiki_dir)
        wiki_compiler._append_log_entry(wiki_dir, date.today(), "reorganize",
                                        "; ".join(f"{old} moved to {new}" for old, new in moves))
        history.commit(wiki_dir, f"Move {len(moves)} page(s) to the folder of their entity type")
    return [f"{new}.md" for _, new in moves]


def entity_names(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """For each page that is an entity's page, every name the graph knows the
    entity by, lowercased: a record attributed to any of them belongs there."""
    try:
        rows = conn.execute("SELECT e.fields, a.alias FROM entities e JOIN entity_aliases a "
                            "ON a.entity_id = e.id AND a.type = e.type").fetchall()
    except sqlite3.OperationalError:  # no graph built yet
        return {}
    names: dict[str, set[str]] = {}
    for fields, alias in rows:
        for page in json.loads(fields or "{}").get("wiki_pages", []):
            names.setdefault(f"{page}.md", set()).add(alias.lower())
    return names


def pageless_projects(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """Every name (lowercased) of a project of mine that has no page yet,
    with the page a compile should create for it and the project's name."""
    try:
        rows = conn.execute("SELECT e.name, e.fields, a.alias FROM entities e JOIN entity_aliases a "
                            "ON a.entity_id = e.id AND a.type = e.type WHERE e.type = 'Project'").fetchall()
    except sqlite3.OperationalError:
        return {}
    names = {}
    for name, fields, alias in rows:
        if not json.loads(fields or "{}").get("wiki_pages"):
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            names[alias.lower()] = (f"projects/{slug}.md", name)
    return names
