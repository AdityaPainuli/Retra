"""What I decided about my own data: these two names are one person, this is
not a project, these sites are a hobby. Kept in a file beside the database,
never in it, because the graph is rebuilt from scratch on every build and a
decision has to survive that.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from config.settings import DATA_DIR

DECISIONS_PATH = DATA_DIR / "ontology_decisions.json"


@dataclass
class Decisions:
    # type -> groups of names that are one entity. A name not seen before is
    # created under the group's first name.
    same: dict[str, list[list[str]]] = field(default_factory=dict)
    # type -> pairs of names that are two entities, however alike they read.
    different: dict[str, list[list[str]]] = field(default_factory=dict)
    # People I said to keep, whom the records alone are too thin to create.
    people: list[str] = field(default_factory=list)
    # type -> names that are not an entity of that type.
    not_: dict[str, list[str]] = field(default_factory=dict)
    # type -> {a name or key of the entity: the name to show}.
    names: dict[str, dict[str, str]] = field(default_factory=dict)
    # Wiki pages with no folder that are projects of mine all the same.
    projects: list[str] = field(default_factory=list)
    # {a project's name: "work" | "personal" | "open_source" | "study"}.
    kinds: dict[str, str] = field(default_factory=dict)
    # {a project's name: an organization's name or domain}.
    owners: dict[str, str] = field(default_factory=dict)
    # [{slug, name, kind, domains: [...], calendar: [...]}]
    interests: list[dict] = field(default_factory=list)
    # Sites whose time needs no interest (work tools, search).
    ignore_domains: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"same": self.same, "different": self.different, "people": self.people, "not": self.not_, "names": self.names, "projects": self.projects, "kinds": self.kinds,
                "owners": self.owners, "interests": self.interests, "ignore_domains": self.ignore_domains}


def load(path: Optional[Path] = None) -> Decisions:
    path = path or DECISIONS_PATH
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Decisions()
    return Decisions(same=raw.get("same", {}), different=raw.get("different", {}), people=raw.get("people", []), not_=raw.get("not", {}), names=raw.get("names", {}),
                     projects=raw.get("projects", []), kinds=raw.get("kinds", {}), owners=raw.get("owners", {}),
                     interests=raw.get("interests", []), ignore_domains=raw.get("ignore_domains", []))


def save(decisions: Decisions, path: Optional[Path] = None):
    path = path or DECISIONS_PATH
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(decisions.to_json(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def mark_same(decisions: Decisions, type_: str, keep: str, others: list[str]):
    """Record that `others` are the entity `keep`, folding in any group that
    already holds one of them."""
    groups = decisions.same.setdefault(type_, [])
    wanted = [keep, *others]
    lowered = {n.casefold() for n in wanted}
    merged = list(wanted)
    for group in [g for g in groups if lowered & {n.casefold() for n in g}]:
        groups.remove(group)
        merged += [n for n in group if n.casefold() not in {m.casefold() for m in merged}]
    groups.append(merged)


def mark_different(decisions: Decisions, type_: str, a: str, b: str):
    pairs = decisions.different.setdefault(type_, [])
    if {a.casefold(), b.casefold()} not in [{x.casefold() for x in pair} for pair in pairs]:
        pairs.append([a, b])


def mark_not(decisions: Decisions, type_: str, name: str):
    names = decisions.not_.setdefault(type_, [])
    if name.casefold() not in {n.casefold() for n in names}:
        names.append(name)


def mark_project(decisions: Decisions, name: str):
    if name.casefold() not in {n.casefold() for n in decisions.projects}:
        decisions.projects.append(name)
