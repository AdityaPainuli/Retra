"""The ontology file: what kinds of things exist, what identifies each one,
how they may connect, and the rules a built graph has to pass.

The file is the blueprint; nothing here reads the database. `load` refuses a
blueprint that contradicts itself, `check` runs the blueprint's own rules
over a built graph and reports what breaks them.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

ONTOLOGY_PATH = Path(__file__).with_name("retra.json")
SCHEMA = "retra.ontology/v1"
LAYERS = ("identity", "record")
RULE_KINDS = ("required", "unique_key", "endpoints", "evidence", "merge", "exclude", "derived", "decision")
CHECKED_KINDS = ("required", "unique_key", "endpoints", "evidence")


class OntologyError(ValueError):
    pass


def _as_list(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


@dataclass
class Ontology:
    raw: dict
    entities: dict[str, dict] = field(default_factory=dict)
    edges: dict[str, dict] = field(default_factory=dict)

    @property
    def version(self) -> str:
        return self.raw["version"]

    @property
    def settings(self) -> dict:
        return self.raw.get("settings", {})

    def identity_types(self) -> list[str]:
        return [n for n, e in self.entities.items() if e["layer"] == "identity"]

    def record_types(self) -> list[str]:
        return [n for n, e in self.entities.items() if e["layer"] == "record"]

    def allows(self, edge: str, src: str, dst: str) -> bool:
        e = self.edges.get(edge)
        return bool(e) and src in _as_list(e["from"]) and dst in _as_list(e["to"])

    def wiki_folder(self, type_: str) -> Optional[str]:
        """The wiki folder that holds the pages of this type, if it has pages."""
        return self.entities[type_].get("wiki", {}).get("folder")

    def vault_folder(self, type_: str) -> Optional[str]:
        """The folder of the Obsidian vault that holds this type's notes, if it has notes."""
        return self.entities[type_].get("vault", {}).get("folder")

    def required_fields(self, type_: str) -> list[str]:
        return [n for n, f in self.entities[type_].get("fields", {}).items()
                if f.get("required") and not f.get("derived")]


def load(path: Path = ONTOLOGY_PATH) -> Ontology:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("schema") != SCHEMA:
        raise OntologyError(f"expected schema {SCHEMA!r}, got {raw.get('schema')!r}")
    onto = Ontology(raw)
    types = set(raw.get("value_types", []))
    for e in raw.get("entities", []):
        name = e["name"]
        if name in onto.entities:
            raise OntologyError(f"entity {name} is declared twice")
        if e.get("layer") not in LAYERS:
            raise OntologyError(f"{name}: layer must be one of {LAYERS}")
        if not e.get("key"):
            raise OntologyError(f"{name}: no key, so nothing says when two of them are the same")
        if e["layer"] == "record" and not e.get("table"):
            raise OntologyError(f"{name}: a record names the table it lives in")
        fields = e.get("fields", {})
        for fname, f in fields.items():
            if f.get("type") not in types:
                raise OntologyError(f"{name}.{fname}: unknown type {f.get('type')!r}")
            if f["type"] == "enum" and not f.get("values"):
                raise OntologyError(f"{name}.{fname}: an enum lists its values")
        if e["layer"] == "identity":
            for k in [*e["key"], *e.get("key_fallback", [])]:
                if k not in fields:
                    raise OntologyError(f"{name}: key field {k!r} is not one of its fields")
        onto.entities[name] = e
    for edge in raw.get("edges", []):
        for end in (*_as_list(edge["from"]), *_as_list(edge["to"])):
            if end not in onto.entities:
                raise OntologyError(f"edge {edge['name']}: unknown entity {end!r}")
        onto.edges[edge["name"]] = edge
    seen = set()
    for rule in raw.get("rules", []):
        if rule["id"] in seen:
            raise OntologyError(f"rule {rule['id']} is declared twice")
        seen.add(rule["id"])
        if rule.get("kind") not in RULE_KINDS:
            raise OntologyError(f"rule {rule['id']}: unknown kind {rule.get('kind')!r}")
        target = rule.get("class") or rule.get("edge")
        if target not in ("*", None) and target not in onto.entities and target not in onto.edges:
            raise OntologyError(f"rule {rule['id']}: unknown class or edge {target!r}")
    return onto


def check(onto: Ontology, graph) -> dict:
    """Run the blueprint's checkable rules over a built graph. Returns
    {conforms, results: [{rule_id, severity, focus, message}]}; a violation
    means the graph must not be written."""
    results = []
    rules = {r["kind"]: r for r in onto.raw.get("rules", []) if r["kind"] in CHECKED_KINDS}

    def report(kind: str, focus: str, message: str):
        if rule := rules.get(kind):
            results.append({"rule_id": rule["id"], "severity": rule.get("severity", "violation"),
                            "focus": focus, "message": message})

    keys: dict[tuple[str, str], str] = {}
    for e in graph.entities.values():
        if e.type not in onto.entities or onto.entities[e.type]["layer"] != "identity":
            report("endpoints", e.id, f"{e.type} is not an identity type in the ontology")
            continue
        for fname in onto.required_fields(e.type):
            if not (e.name if fname == "name" else e.fields.get(fname)):
                report("required", e.id, f"{e.type} {e.name!r} has no {fname}")
        if other := keys.get((e.type, e.key)):
            report("unique_key", e.id, f"{e.type} key {e.key!r} is also on {other}")
        keys[(e.type, e.key)] = e.id
        if not e.sources:
            report("evidence", e.id, f"{e.type} {e.name!r} names no source")
    for src, edge, dst, _ in graph.edges:
        a, b = graph.entities.get(src), graph.entities.get(dst)
        if not a or not b or not onto.allows(edge, a.type, b.type):
            report("endpoints", src, f"{edge} from {a.type if a else '?'} to {b.type if b else '?'} is not declared")
    for entity_id, edge, kind, ref, _ in graph.refs:
        e = graph.entities.get(entity_id)
        if not e or not onto.allows(edge, kind, e.type):
            report("endpoints", f"{kind}:{ref}", f"{edge} from {kind} to {e.type if e else '?'} is not declared")
    return {"conforms": not any(r["severity"] == "violation" for r in results), "results": results}
