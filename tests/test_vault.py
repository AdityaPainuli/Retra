"""The Obsidian vault follows the graph (ontology/vault.py): one note per
entity, daily notes linked to entities, and nothing else as a note."""

import sqlite3
from datetime import date

import pytest

from ontology import vault
from ontology.build import write
from ontology.schema import load
from tests.test_ontology import WORK, World

OLD_DAY = """---
date: 2026-11-05
---

⬅️ [[2026-11-04|Previous Day]] · ➡️ [[2026-11-06|Next Day]]

# Retra

🟡 `10:00–10:30` **[[Apps/Cursor|Cursor]]** — agent
| [[Categories/Deep Work\\|Deep Work]] | 30m | 100% |

## 🗂️ Projects

- [[Projects/agent-fix|agent-fix]] — 30m
- [[Projects/someone/their-tool|someone/their-tool]] — 5m

## 🌐 Top Domains

- [[Domains/films.example|films.example]] — 40m
- [[Domains/news.example|news.example]] — 5m

## 📋 Top Sessions

- 🟡 **[[Apps/Cursor|Cursor]]** (30m) · [[Categories/Deep Work|Deep Work]] — agent
"""


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.vault = tmp_path / "vault"
    w.vault.mkdir()
    w.decisions.interests = [{"slug": "films", "name": "Films", "kind": "entertainment", "domains": ["films.example"]}]
    return w


def links_for(world):
    conn = sqlite3.connect(world.db.db_path)
    conn.row_factory = sqlite3.Row
    write(conn, world.build())
    conn.commit()
    return vault.Links(conn, load())


def my_work(world):
    world.commit(f"{WORK}/agent", "a1", at="2026-11-05T09:00:00")
    world.commit(f"{WORK}/agent-fix", "a1", at="2026-11-05T09:00:00")  # a worktree of the same project
    world.meeting("m1", ("Tara Rao", "tara@acme.io"), start="2026-11-05T15:00:00", end="2026-11-05T15:30:00")
    world.window("Slack", "Tara (DM) - Acme - Slack", at="2026-11-07T10:00:00")
    world.visit("films.example", 3600)


def test_every_entity_is_one_note_written_from_the_graph(world):
    my_work(world)
    (world.vault / "Projects").mkdir()
    mine = world.vault / "Projects" / "ideas.md"
    mine.write_text("# Ideas\nMy own note.\n")

    links = links_for(world)
    assert vault.write_entity_notes(links, world.vault)["notes"] == len(links.note)
    project = (world.vault / "Projects" / "agent.md").read_text()
    assert "type: project" in project and 'aliases: ["agent-fix"]' in project and "| Commits | 1 |" in project
    person = (world.vault / "People" / "Tara Rao.md").read_text()
    assert "Member of [[Organizations/Acme|Acme]]" in person and "| Meetings | 1 |" in person
    assert "- [[People/Tara Rao|Tara Rao]]" in (world.vault / "Organizations" / "Acme.md").read_text()
    assert "- `films.example`" in (world.vault / "Interests" / "Films.md").read_text()
    assert vault.write_entity_notes(links, world.vault)["written"] == 0, "an unchanged graph rewrites nothing"

    world.decisions.interests = []
    assert vault.write_entity_notes(links_for(world), world.vault)["removed"] == 1
    assert not (world.vault / "Interests" / "Films.md").exists() and mine.exists(), "only its own notes are removed"


def test_a_daily_note_links_to_entities_and_to_nothing_else(world):
    my_work(world)
    world.session("s1", f"{WORK}/agent", "agent")
    for minute in (1, 2):
        world.run("INSERT INTO agent_messages (session_id, timestamp, kind, text) VALUES ('s1', ?, 'prompt', 'do it')",
                  f"2026-11-05T11:0{minute}:00")
    links = links_for(world)

    new = vault.relink(OLD_DAY, links, "2026-11-05", ["2026-11-01", "2026-11-05"])
    assert "⬅️ [[2026-11-01|Previous Day]]\n" in new and "Next Day" not in new, "only days that have a note"
    assert "**Cursor** — agent" in new and "| Deep Work | 30m | 100% |" in new and "· Deep Work — agent" in new
    assert "- [[Projects/agent|agent-fix]] — 30m" in new and "- someone/their-tool — 5m" in new
    assert "- [[Interests/Films|films.example]] — 40m" in new and "- news.example — 5m" in new
    assert ("## 🧑‍💻 Coding\n\n- [[Projects/agent|agent]] — 1 commit, 2 prompts\n\n"
            "## 👥 People\n\n[[People/Tara Rao|Tara Rao]]\n\n## 📋 Top Sessions") in new
    assert vault.relink(new, links, "2026-11-05", ["2026-11-01", "2026-11-05"]) == new
    assert "## 👥 People\n\n[[People/Tara Rao|Tara Rao]]" in vault.relink("# Day\n", links, "2026-11-07", []), "a chat counts"


def test_an_older_vault_is_brought_in_line_and_its_old_notes_kept_aside(world):
    my_work(world)
    (world.vault / "2026-11-05.md").write_text(OLD_DAY)
    (world.vault / "Reflection.md").write_text("Mine. [[Apps/Cursor|Cursor]]\n")
    for folder, name in (("Apps", "Cursor"), ("Domains", "films_example"), ("Projects", "agent-fix")):
        (world.vault / folder).mkdir(exist_ok=True)
        (world.vault / folder / f"{name}.md").write_text(f"# {name}\n- [[2026-11-05]]\n")
    links = links_for(world)

    todo = vault.plan(links, world.vault)
    assert list(todo["daily"]) == ["2026-11-05"] and todo["old"] == {"Apps": 1, "Domains": 1, "Projects": 1}
    archive = vault.apply(links, world.vault, todo, today=date(2026, 12, 31))
    assert archive.name == "vault.archive-pre-ontology-20261231" and (archive / "Projects" / "agent-fix.md").exists()
    assert not (world.vault / "Apps").exists() and not (world.vault / "Domains").exists()
    assert (world.vault / "Projects" / "agent.md").exists() and "[[Projects/agent|agent-fix]]" in (world.vault / "2026-11-05.md").read_text()
    assert (world.vault / "Reflection.md").read_text() == "Mine. [[Apps/Cursor|Cursor]]\n", "my own notes are not touched"
    again = vault.plan(links, world.vault)
    assert again["daily"] == {} and again["old"] == {}
