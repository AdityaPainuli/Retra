"""Build the graph the ontology describes from the records Retra already has.

No model is called. Every entity gets its identity from key fields (an email,
a repository, a folder), names only join an entity through the rules in
ontology/retra.json, and whatever the rules can't settle goes on a review
list instead of being guessed. The result is a view: `write` replaces it
whole, so a better rule or a new decision fixes every past record at once.
"""

import json
import os
import re
import subprocess
import unicodedata
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from ontology.decisions import Decisions
from ontology.schema import Ontology

_NAMESPACE = uuid.UUID("6f1d3c0a-5a0e-4c57-9d0b-2a0b5f3e7a11")
_SLACK_DM_RE = re.compile(r"^[!*\s]*(.+?) \(DM\) - (.+?)(?: - \d+ new items?)? - Slack")
_SLACK_HUDDLE_RE = re.compile(r"^Huddle: @(.+?) - (.+?)(?: - \d+ new items?)? - Slack")
_WHATSAPP_CALL_RE = re.compile(r"^(.+?) - WhatsApp (?:voice|video) call")
_SESSION_URI_RE = re.compile(r"^retra://session/([^?]+)")
_GOOGLE_CHAT_RE = re.compile(r"^(?:\(\d+\) )?(.+?) - Chat\b.*\[chat\.google\.com\]")
_MEET_RE = re.compile(r"^Meet - (.+?)\s*\[meet\.google\.com\]")
_TEAMS_RE = re.compile(r"\| ([^|]+?) \| Microsoft Teams")
# The windows that name who I am talking to.
CONTACT_WINDOWS = ("(app_name = 'Slack' OR app_name LIKE '%WhatsApp%' OR window_title LIKE '%chat.google.com%' "
                   "OR window_title LIKE '%meet.google.com%' OR window_title LIKE '%Microsoft Teams%')")


def title_contacts(app: Optional[str], title: Optional[str]) -> Optional[tuple[str, list[str], Optional[str]]]:
    """The people a chat or call window names: (source, names, chat workspace)."""
    plain = _plain(title)
    if app == "Slack":
        if m := _SLACK_DM_RE.match(title or "") or _SLACK_HUDDLE_RE.match(title or ""):
            return "slack", m.group(1).split(", "), m.group(2)
    elif "WhatsApp" in (app or ""):
        if m := _WHATSAPP_CALL_RE.match(plain):
            return "whatsapp", [m.group(1)], None
    elif m := _GOOGLE_CHAT_RE.match(plain):
        return "chat", [m.group(1)], None
    elif m := _MEET_RE.match(plain) or _TEAMS_RE.search(plain):
        names = [n.strip() for n in re.split(r"\s*/+\s*", re.sub(r"\(External\)", "", m.group(1))) if n.strip()]
        return "call", names, None
    return None


_CONTACT_SOURCES = ("calendar", "slack", "whatsapp", "commitments", "call", "chat")
# Sources too thin to create a person: they only add to one I already know (RT-14).
_ASK_BEFORE_CREATING = ("slack", "whatsapp")
_THIN_SLACK = 3  # fewer Slack windows than this is not yet a person
# Sites that are work whatever they are filed under; their time needs no interest.
_WORK_CATEGORIES = ("coding", "communication", "writing")


def _plain(text: Optional[str]) -> str:
    """Text without invisible marks and emoji (WhatsApp names carry both) or odd spaces."""
    text = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", " ", "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "So", "Sk") and ch != "\ufe0f")).strip()


def norm(text: Optional[str]) -> str:
    return _plain(text).casefold()


def squash(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", norm(text))


def entity_id(type_: str, key: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{type_}:{key}"))


def git_remote(path: str) -> Optional[str]:
    """host/owner/name of the folder's origin, or None. An ssh alias such as
    github-work is the host it stands for."""
    if not os.path.isdir(path):
        return None
    try:
        out = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    out = re.sub(r"^[\w.-]+@([\w.-]+):", r"\1/", out)      # git@host:owner/name
    out = re.sub(r"^\w+://(?:[^@/]+@)?", "", out)          # scheme and any credentials
    out = re.sub(r"^github-[\w-]+/", "github.com/", re.sub(r"\.git$", "", out.rstrip("/")))
    return out if out.count("/") >= 2 else None


@dataclass
class Entity:
    id: str
    type: str
    key: str
    name: str
    fields: dict = field(default_factory=dict)
    sources: set = field(default_factory=set)
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None

    def seen(self, *times: Optional[str]):
        for at in times:
            if at:
                self.first_seen = min(self.first_seen or at, at)
                self.last_seen = max(self.last_seen or at, at)


@dataclass
class Graph:
    version: str
    entities: dict[str, Entity] = field(default_factory=dict)
    # (type, alias_norm) -> (entity id, the alias as written, the rule that joined it)
    aliases: dict[tuple[str, str], tuple[str, str, str]] = field(default_factory=dict)
    # (src entity, edge, dst entity, rule)
    edges: set = field(default_factory=set)
    # (entity, edge, record kind, record ref, at): the record points at the entity
    refs: set = field(default_factory=set)
    review: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    # Names seen on screen that are no project of mine, with how often.
    not_projects: list[tuple[str, int]] = field(default_factory=list)

    def of_type(self, type_: str) -> list[Entity]:
        return [e for e in self.entities.values() if e.type == type_]


@dataclass
class _Mention:
    name: Optional[str]
    source: str
    at: Optional[str]
    email: Optional[str] = None
    me: bool = False
    first: Optional[str] = None
    org: Optional[str] = None
    ref: Optional[tuple[str, str, str]] = None
    count: int = 1
    weak: bool = False  # RT-14: adds to a person I know, never creates one
    group: bool = False  # a chat with several people


class Builder:
    def __init__(self, conn, onto: Ontology, decisions: Optional[Decisions] = None,
                 wiki_dir: Optional[Path] = None, remote_of: Callable[[str], Optional[str]] = git_remote,
                 is_private: Callable[[str], bool] = lambda text: False):
        self.conn = conn
        self.onto = onto
        self.decisions = decisions or Decisions()
        self.wiki_dir = wiki_dir
        self.remote_of = remote_of
        self.is_private = is_private
        self.g = Graph(version=onto.version)
        self.stats: Counter = Counter()
        # RT-12: (type, a name) -> every name I said is the same entity, the kept one first.
        self._same: dict[tuple[str, str], list[str]] = {}
        for type_, groups in self.decisions.same.items():
            for group in groups:
                for member in group:
                    self._same[(type_, norm(member))] = group
        self._not = {(t, norm(n)) for t, names in self.decisions.not_.items() for n in names}
        self._apart = {(t, frozenset(map(norm, pair))) for t, pairs in self.decisions.different.items() for pair in pairs}
        self._me: Optional[Entity] = None
        self._org_by_letters: dict[str, str] = {}
        self._roots: dict[str, str] = {}          # project folder -> entity id
        self._session_project: dict[str, str] = {}

    def q(self, sql: str, *args):
        return self.conn.execute(sql, args).fetchall()

    # ── shared ──────────────────────────────────────────────────────

    def _entity(self, type_: str, key: str, name: str, source: str, *times, **fields) -> Entity:
        eid = entity_id(type_, key)
        e = self.g.entities.get(eid)
        if e is None:
            e = self.g.entities[eid] = Entity(eid, type_, key, name)
        e.fields.update({k: v for k, v in fields.items() if v is not None})
        e.sources.add(source)
        e.seen(*times)
        return e

    def _alias(self, e: Entity, alias: Optional[str], rule: str = "key"):
        n = norm(alias)
        if n and (e.type, n) not in self.g.aliases:
            self.g.aliases[(e.type, n)] = (e.id, _plain(alias), rule)

    def _find(self, type_: str, name: Optional[str]) -> Optional[Entity]:
        """The entity this name resolves to, under any name I said is the same."""
        n = norm(name)
        for member in [n, *map(norm, self._same.get((type_, n), []))]:
            if hit := self.g.aliases.get((type_, member)):
                return self.g.entities[hit[0]]
        return None

    def _ask_same(self, a: Entity, b: Entity, detail: str):
        """Ask whether two entities are one, unless I already said they are not."""
        names = lambda e: {n for (t, n), (eid, _, _) in self.g.aliases.items() if eid == e.id and t == e.type}
        if any((a.type, frozenset((x, y))) in self._apart for x in names(a) for y in names(b)):
            return
        keep = a.fields.get("domain") or a.name
        self._ask("maybe_same", a.type, b.name, detail, f'python main.py ontology same {a.type} "{keep}" "{b.name}"')

    def _ask(self, kind: str, type_: str, subject: str, detail: str, command: Optional[str] = None):
        item = {"kind": kind, "type": type_, "subject": subject, "detail": detail, "command": command}
        if item not in self.g.review:
            self.g.review.append(item)

    def build(self) -> Graph:
        self._people()
        self._projects()
        self._interests()
        self._facts()
        self._derive()
        for type_, names in self.decisions.names.items():
            for alias, shown in names.items():
                if e := self._find(type_, alias):
                    e.name = shown
        self.g.stats = dict(self.stats)
        return self.g

    # ── people and organizations ────────────────────────────────────

    def _people(self):
        s = self.onto.settings
        self._public = set(s.get("public_email_domains", []))
        self._mailbox = set(s.get("mailbox_words", []))
        self._groups = set(s.get("group_words", []))
        self._honorifics = set(s.get("honorifics", []))
        self._not_people = set(s.get("not_people", []))

        mentions: list[_Mention] = []
        for r in self.q("SELECT event_id, start, attendees, organizer FROM calendar_events"):
            people = json.loads(r["attendees"] or "[]")
            if r["organizer"]:
                people.append(json.loads(r["organizer"]))
            seen = set()
            for p in people:
                email = (p.get("email") or "").strip().lower()
                if email and email not in seen:
                    seen.add(email)
                    mentions.append(_Mention(p.get("name"), "calendar", r["start"], email=email, me=bool(p.get("me")),
                                             ref=("ATTENDED_BY", "Meeting", r["event_id"])))
        for r in self.q("SELECT id, direction, who, made_at, last_seen FROM commitments"):
            edge = "OWED_TO" if r["direction"] == "mine" else "OWED_BY"
            mentions.append(_Mention(r["who"], "commitments", r["last_seen"] or r["made_at"], first=r["made_at"],
                                     ref=(edge, "Commitment", str(r["id"]))))
        slack: list[_Mention] = []
        others: list[_Mention] = []
        for r in self.q(f"SELECT app_name AS app, window_title AS t, count(*) AS n, min(timestamp) AS a, "
                        f"max(timestamp) AS b FROM window_events WHERE {CONTACT_WINDOWS} GROUP BY app_name, window_title"):
            if self.is_private(r["t"]) or not (found := title_contacts(r["app"], r["t"])):
                continue
            source, names, workspace = found
            group = len(names) > (2 if source == "call" else 1)  # a call's title names me too
            (slack if source == "slack" else others).extend(
                _Mention(name, source, r["b"], first=r["a"], org=workspace, count=r["n"], weak=source != "slack",
                         group=group) for name in names)
        windows = Counter()
        for m in slack:
            windows[norm(m.name)] += m.count
        for m in slack:
            m.weak = windows[norm(m.name)] < _THIN_SLACK
        mentions += slack + others
        authors: Counter = Counter()
        shown: dict[str, Counter] = defaultdict(Counter)
        for r in self.q("SELECT author, sha, min(committed_at) AS at, "
                        "group_concat(repo_path || ' ' || coalesce(project, '') || ' ' || coalesce(repo, ''), ' ') AS place "
                        "FROM git_commits WHERE author IS NOT NULL AND author != '' GROUP BY author, sha"):
            if self.is_private(r["place"]):
                continue
            authors[norm(r["author"])] += 1
            shown[norm(r["author"])][_plain(r["author"])] += 1
            mentions.append(_Mention(r["author"], "git", r["at"], ref=("AUTHORED_BY", "Commit", r["sha"]), weak=True))
        for page in self._wiki_pages("people"):
            mentions.append(_Mention(page["title"], "wiki", None, ref=None))
        mentions += [_Mention(name, "declared", None) for name in self.decisions.people]

        # Me: the calendar's own address, and whoever wrote most of the commits.
        me_name = None
        if authors:
            top, n = authors.most_common(1)[0]
            if n * 2 > sum(authors.values()):
                me_name = shown[top].most_common(1)[0][0]
        if me_name or any(m.me for m in mentions):
            self._me = self._entity("Person", "me", me_name or "Me", "calendar" if not me_name else "git",
                                    name_norm=norm(me_name or "me"), is_me=True)
            self._alias(self._me, "me")
            self._alias(self._me, me_name)

        hints: list[tuple[Entity, str, str]] = []
        for m in (m for m in mentions if m.email):
            self._credit(self._person_from_email(m), m)
        named = [m for m in mentions if not m.email]
        # Sources that can create a person first, and among them full names first.
        named.sort(key=lambda m: (m.weak, len(norm(self._clean_name(m.name)[0]).split()) == 1))
        self._unknown: dict[str, list] = {}
        for m in named:
            name, hint = self._clean_name(m.name)
            target = self._person_from_name(name, m)
            self._credit(target, m)
            if hint and target is not None and target.type == "Person":
                hints.append((target, hint, _plain(m.name)))
        for target, hint, raw in hints:
            other = self._find("Person", hint) or self._by_first_name(norm(hint))
            if other and other.id != target.id:
                self._ask_same(other, target, f"written as {raw!r}: is {target.name} the same person as {other.name}?")
        for name, source, count in sorted(self._unknown.values()):
            if source in _ASK_BEFORE_CREATING and ("Person", norm(name)) not in self._not:
                seen = f"{count} WhatsApp call window(s)" if source == "whatsapp" else f"{count} Slack window(s)"
                self._ask("maybe_person", "Person", name, f"{name}: {seen} and nothing else. Someone to keep?",
                          f'python main.py ontology person "{name}"')
        people = sorted(self.g.of_type("Person"), key=lambda e: e.name)
        for i, a in enumerate(people):
            for b in people[i + 1:]:
                if _letters_once(a.name) == _letters_once(b.name):
                    self._ask_same(a, b, f"{a.name} and {b.name} read alike: the same person?")
        for org in self.g.of_type("Organization"):
            if org.key.startswith("name:"):
                letters = squash(org.name)
                for other in self.g.of_type("Organization"):
                    label = squash(other.fields.get("domain", "").split(".")[0])
                    if label and 2 <= len(letters) <= 5 and label[0] == letters[0] and _in_order(letters, label):
                        self._ask_same(other, org, f"is {org.name} short for {other.fields['domain']}?")

    def _clean_name(self, raw: Optional[str]) -> tuple[str, Optional[str]]:
        """The name without titles, and what stood in brackets after it."""
        text, hint = _plain(raw), None
        if m := re.search(r"\(([^)]+)\)", text):
            hint, text = m.group(1).strip(), text[:m.start()] + text[m.end():]
        words = [w for w in text.split() if norm(w).strip(".") not in self._honorifics]
        return " ".join(words).strip(" ,.-"), hint

    def _person_from_email(self, m: _Mention) -> Optional[Entity]:
        local, _, domain = m.email.partition("@")
        org = None
        if domain and domain not in self._public:
            org = self._org_from_domain(domain, m.source, m.first, m.at)
        if m.me and self._me is not None:
            emails = self._me.fields.setdefault("emails", [])
            if m.email not in emails:
                emails.append(m.email)
                self._alias(self._me, m.email)
            person = self._me
        else:
            words = [w for w in (re.sub(r"\d+", "", t) for t in re.split(r"[._\-+]", local)) if w]
            if not words or self._mailbox & set(words):
                self.stats["shared_mailboxes"] += 1
                return None  # RT-08: a shared mailbox is its organization, not a person
            name = m.name if m.name and "@" not in m.name else " ".join(w.capitalize() for w in words)
            if (("Person", norm(name)) in self._not) or (("Person", m.email) in self._not):
                return None
            person = self._find("Person", m.email) or self._entity(
                "Person", m.email, _plain(name), m.source, name_norm=norm(name), email=m.email)
            self._alias(person, m.email)
            self._alias(person, name)
        if org is not None:
            self.g.edges.add((person.id, "MEMBER_OF", org.id, "email domain"))
        return person

    def _by_first_name(self, word: str) -> Optional[Entity]:
        found = [e for e in self.g.of_type("Person") if e.fields.get("name_norm", "").split()[:1] == [word]]
        return found[0] if len(found) == 1 else None

    def _person_from_name(self, name: str, m: _Mention) -> Optional[Entity]:
        n = norm(name)
        if not re.search(r"[^\W\d_]", n) or n in self._not_people or ("Person", n) in self._not:
            return None
        if e := self._find("Person", n):
            self._alias(e, name, "RT-12")
            return e
        if group := self._same.get(("Person", n)):
            name, n = group[0], norm(group[0])
        words = n.split()
        if self._groups & set(words):  # RT-08: "Acme HR" is Acme
            rest = " ".join(w for w in name.split() if norm(w) not in self._groups)
            return self._org_from_name(rest, m.source, m.first, m.at) if rest else None
        if len(words) == 1:
            found = [e for e in self.g.of_type("Person") if e.fields.get("name_norm", "").split()[:1] == [n]]
            if len(found) == 1:  # RT-05
                self._alias(found[0], name, "RT-05")
                return found[0]
            if found:
                self._ask("ambiguous", "Person", name,
                          f"{name} could be {', '.join(sorted(e.name for e in found))}; kept apart until you say",
                          f'python main.py ontology same Person "<full name>" "{name}"')
        if m.weak:  # RT-14
            known = self._unknown.setdefault(n, [name, m.source, 0])
            known[2] += m.count
            return None
        short = [e for e in self.g.of_type("Person") if len(words) > 1 and e.fields.get("name_norm") == words[0]]
        person = self._entity("Person", f"name:{n}", name, m.source, name_norm=n)
        self._alias(person, name)
        for e in short:  # the full name came after the short one: likely one person, but not mine to merge
            self._ask_same(person, e, f"{name} and {e.name}: the same person?")
        return person

    def _org_from_domain(self, domain: str, source: str, *times: Optional[str]) -> Optional[Entity]:
        label = domain.split(".")[0]
        if ("Organization", norm(domain)) in self._not:
            return None
        org = self._entity("Organization", domain, label.capitalize(), source, *times, domain=domain)
        self._alias(org, domain)
        self._alias(org, label)
        self._org_by_letters.setdefault(squash(label), org.id)
        return org

    def _org_from_name(self, name: str, source: str, *times: Optional[str]) -> Optional[Entity]:
        n = norm(name)
        if not n or ("Organization", n) in self._not:
            return None
        org = self._find("Organization", n)
        if org is not None:
            self._alias(org, name, "RT-12")
        elif group := self._same.get(("Organization", n)):
            name, n = group[0], norm(group[0])
        if org is None and (eid := self._org_by_letters.get(squash(n))):  # RT-07
            org = self.g.entities[eid]
            self._alias(org, name, "RT-07")
            if " " in name and " " not in org.name:
                org.name = _plain(name)  # "Acme Labs" reads better than "Acmelabs"
        if org is None:
            org = self._entity("Organization", f"name:{n}", _plain(name), source)
            self._alias(org, name)
            self._org_by_letters.setdefault(squash(n), org.id)
        org.sources.add(source)
        org.seen(*times)
        return org

    def _credit(self, target: Optional[Entity], m: _Mention):
        """Hang the mention's record, counts and workspace on what it resolved to."""
        if target is None:
            self.stats[f"skipped_{m.source}"] += 1
            return
        target.sources.add(m.source)
        target.seen(m.first, m.at)
        if m.ref and self.onto.allows(m.ref[0], m.ref[1], target.type):
            self.g.refs.add((target.id, m.ref[0], m.ref[1], m.ref[2], m.at))
        if target.type != "Person" or target.fields.get("is_me"):
            return
        if m.source in ("slack", "whatsapp", "chat", "call"):
            count = ("group_" if m.group else "") + ("call_events" if m.source == "call" else "chat_events")
            target.fields[count] = target.fields.get(count, 0) + m.count
        if m.source in _CONTACT_SOURCES and m.at and not m.group:
            target.fields["last_contact"] = max(target.fields.get("last_contact") or m.at, m.at)
        if m.org and not target.fields.get("is_me"):
            if org := self._org_from_name(m.org, m.source, m.first, m.at):
                self.g.edges.add((target.id, "MEMBER_OF", org.id, "chat workspace"))

    # ── projects ────────────────────────────────────────────────────

    def _projects(self):
        # RT-06: folders that hold the same commit are one project.
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            while parent.setdefault(x, x) != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        by_sha: dict[str, set[str]] = defaultdict(set)
        labels: dict[str, set[str]] = defaultdict(set)
        when: dict[str, str] = {}
        for r in self.q("SELECT repo_path, sha, project, repo, committed_at FROM git_commits"):
            path = r["repo_path"]
            if self.is_private(f"{path} {r['project'] or ''} {r['repo'] or ''}"):
                self.stats["skipped_private"] += 1
                continue
            find(path)
            by_sha[r["sha"]].add(path)
            labels[path].update(x for x in (r["project"], r["repo"]) if x)
            when[r["sha"]] = min(when.get(r["sha"]) or r["committed_at"], r["committed_at"])
        for paths in by_sha.values():
            first, *rest = sorted(paths)
            for p in rest:
                parent[find(p)] = find(first)
        folders: dict[str, list[str]] = defaultdict(list)
        for path in parent:
            folders[find(path)].append(path)
        self.stats["repo_folders"] = len(parent)

        project_of: dict[str, Entity] = {}
        for paths in folders.values():
            paths.sort(key=lambda p: (len(p), p))
            remote = next((r for r in map(self.remote_of, paths) if r), None)
            names = {Path(p).name for p in paths} | ({remote, remote.rsplit("/", 1)[-1]} if remote else set())
            if any(("Project", norm(n)) in self._not for n in names):  # RT-12: I said it is not a project of mine
                continue
            e = self._entity("Project", f"remote:{remote.lower()}" if remote else f"path:{paths[0]}",
                             remote.rsplit("/", 1)[-1] if remote else Path(paths[0]).name, "git",
                             remote=remote, root_path=paths[0], folders=len(paths))
            for p in paths:
                project_of[p] = e
                self._roots[p] = e.id
                self._alias(e, Path(p).name, "RT-06")
                for label in sorted(labels[p]):
                    self._alias(e, label, "RT-06")
            if remote:
                self._alias(e, remote)
                self._alias(e, remote.rsplit("/", 1)[-1])
        commits: Counter = Counter()
        for sha, paths in by_sha.items():
            if (e := project_of.get(next(iter(paths)))) is None:
                continue
            commits[e.id] += 1
            e.seen(when[sha])
            self.g.refs.add((e.id, "IN_PROJECT", "Commit", sha, when[sha]))
        for eid, n in commits.items():
            self.g.entities[eid].fields["commits"] = n

        sessions = self.q("SELECT session_id, cwd, project, repo, title, started_at, ended_at "
                          "FROM agent_sessions ORDER BY length(cwd)")
        for r in sessions:
            if self.is_private(" ".join(str(r[k] or "") for k in ("cwd", "project", "repo", "title"))):
                self.stats["skipped_private"] += 1
                continue
            e = self._project_for_session(r["cwd"], r["project"])
            if e is None:
                self.stats["sessions_without_project"] += 1
                continue
            e.sources.add("sessions")
            e.seen(r["started_at"], r["ended_at"])
            e.fields["sessions"] = e.fields.get("sessions", 0) + 1
            self._session_project[r["session_id"]] = e.id
            self.g.refs.add((e.id, "IN_PROJECT", "Session", r["session_id"], r["started_at"]))

        self._wiki_projects()

        unknown: Counter = Counter()
        for r in self.q("SELECT project_hint AS h, count(*) AS n, min(timestamp) AS a, max(timestamp) AS b "
                        "FROM window_events WHERE project_hint IS NOT NULL AND project_hint != '' GROUP BY project_hint"):
            if e := self._find("Project", r["h"]) or self._find("Topic", r["h"]):
                e.sources.add("activity")
                e.fields["window_events"] = e.fields.get("window_events", 0) + r["n"]
            else:
                unknown[r["h"]] += r["n"]  # RT-09: seen on screen, no folder or page of mine
        for e in self.g.of_type("Topic"):
            if e.fields.get("window_events", 0) >= 50:
                self._ask("maybe_project", "Topic", e.name,
                          f"{e.name} has a wiki page and {e.fields['window_events']} screen events but no folder: "
                          f"a project of mine?", f'python main.py ontology project "{e.fields["slug"]}"')
        for person in self.g.of_type("Person"):
            if self._find("Project", person.name) or self._find("Topic", person.name):
                self._ask("maybe_not", "Person", person.name,
                          f"{person.name} is also the name of a project: a person, or an app?",
                          f'python main.py ontology not Person "{person.name}"')
        self.stats["names_not_projects"] = len(unknown)
        self.g.not_projects = unknown.most_common()

        projects = self.g.of_type("Project")
        roots = {e.fields["root_path"]: e for e in projects if e.fields.get("root_path")}
        orgs = self.g.of_type("Organization")
        my_commits = {ref for eid, edge, _, ref, _ in self.g.refs
                      if self._me is not None and eid == self._me.id and edge == "AUTHORED_BY"}
        for e in projects:
            root = e.fields.get("root_path")
            if root:
                inside = [r for r in roots if root.startswith(r + "/") and roots[r].id != e.id]
                if inside:
                    self.g.edges.add((e.id, "PART_OF", roots[max(inside, key=len)].id, "folder"))
            owner = self._decided(self.decisions.owners, e)
            org = self._find("Organization", owner) if owner else None
            rule = "RT-12"
            account = e.fields["remote"].split("/")[-2] if e.fields.get("remote") else None
            mine = account is None or (self._me is not None and squash(account) == squash(self._me.name))
            if org is None and account:  # the account the repository sits under, by any name I gave it
                org, rule = self._find("Organization", account), "repository owner"
            wrote = bool(my_commits & {ref for eid, edge, kind, ref, _ in self.g.refs
                                       if eid == e.id and edge == "IN_PROJECT" and kind == "Commit"})
            if org is None and (mine or wrote):  # a repository I only cloned is not an organization's because of where it sits
                words = {squash(part) for part in Path(root).parts} if root else set()
                found = [o for o in orgs if {squash(o.name), squash(o.fields.get("domain", "").split(".")[0])} & words - {""}]
                org, rule = (found[0], "name on its path") if len(found) == 1 else (None, rule)
            if org is None and account:
                found = [o for o in orgs if squash(account) in {squash(o.name), squash(o.fields.get("domain", "").split(".")[0])}]
                org, rule = (found[0], "repository owner") if len(found) == 1 else (None, rule)
            if org is not None:
                self.g.edges.add((e.id, "OWNED_BY", org.id, rule))
                if wrote:
                    self.g.edges.add((self._me.id, "MEMBER_OF", org.id, "RT-13"))
            e.fields["kind"] = (self._decided(self.decisions.kinds, e)
                                or ("work" if org is not None else "personal" if mine else "open_source"))

    def _decided(self, table: dict[str, str], e: Entity) -> Optional[str]:
        for alias, value in table.items():
            hit = self.g.aliases.get((e.type, norm(alias)))
            if hit and hit[0] == e.id:
                return value
        return None

    def _project_for_session(self, cwd: Optional[str], project: Optional[str]) -> Optional[Entity]:
        cwd = (cwd or "").rstrip("/")
        inside = [r for r in self._roots if cwd == r or cwd.startswith(r + "/")]
        repo_roots = [r for r in inside if self.g.entities[self._roots[r]].fields.get("commits")]
        if repo_roots:
            return self.g.entities[self._roots[max(repo_roots, key=len)]]
        if project:
            if e := self._find("Project", project):
                return e
            if not cwd or "/scratch-workspaces/" in cwd:
                return None
            parts = Path(cwd).parts
            at = max((i for i, part in enumerate(parts) if part == project), default=len(parts) - 1)
            root = str(Path(*parts[:at + 1]))
            remote = self.remote_of(root)
            if remote and (e := self._find("Project", remote)):
                self._roots[root] = e.id
                return e
            e = self._entity("Project", f"remote:{remote.lower()}" if remote else f"path:{root}", project, "sessions",
                             remote=remote, root_path=root, folders=1)
            self._roots[root] = e.id
            self._alias(e, project)
            self._alias(e, remote)
            self._alias(e, remote.rsplit("/", 1)[-1] if remote else None)
            return e
        return self.g.entities[self._roots[max(inside, key=len)]] if inside else None

    def _wiki_pages(self, folder: str) -> list[dict]:
        pages = []
        if not self.wiki_dir or not (self.wiki_dir / folder).is_dir():
            return pages
        for path in sorted((self.wiki_dir / folder).glob("*.md")):
            head = path.read_text(encoding="utf-8", errors="replace")[:3000]
            title = re.search(r"^title:\s*(.+)$", head, re.M)
            aliases = re.search(r"^aliases:\s*(.+)$", head, re.M)
            names = [a.strip().strip("\"'") for a in (aliases.group(1).strip("[] ") if aliases else "").split(",")]
            pages.append({"slug": path.stem, "title": title.group(1).strip().strip("\"'") if title else path.stem,
                          "aliases": [re.sub(r"\.git$", "", a) for a in names if a]})
        return pages

    def _wiki_projects(self):
        mine = {norm(n) for n in self.decisions.projects}
        pages = [(folder, page) for folder in ("projects", "learning") for page in self._wiki_pages(folder)]
        for folder, page in pages:
            slug = page["slug"]
            if ("Project", norm(slug)) in self._not:
                continue
            e = self._find("Project", slug) or self._find("Project", page["title"])
            if e is None:  # only then the page's own list of other names
                others = [*page["aliases"], *(a.rsplit("/", 1)[-1] for a in page["aliases"])]
                found = {e.id: e for e in (self._find("Project", n) for n in others) if e}
                if len(found) > 1:
                    self._ask("ambiguous", "Project", slug,
                              f"wiki page {slug} names {len(found)} projects: "
                              f"{', '.join(sorted(e.name for e in found.values()))}")
                    continue
                e = next(iter(found.values()), None)
            if e is None and {norm(slug), norm(page["title"])} & mine:  # RT-12: I said it is mine
                e = self._entity("Project", f"wiki:{slug}", slug, "wiki", wiki_only=True)
            if e is None:  # RT-09: a page with no folder of mine is a topic
                self._topic(page, folder)
                continue
            e.sources.add("wiki")
            e.fields.setdefault("wiki_pages", []).append(f"{folder}/{slug}")
            for n in (slug, page["title"]):
                self._alias(e, n, "wiki page")
        for e in self.g.of_type("Project"):
            pages = [p.split("/", 1)[1] for p in e.fields.get("wiki_pages", [])]
            if len(pages) == 1 and not e.fields.get("wiki_only"):
                e.name = pages[0]  # the name I use for it
            elif len(pages) > 1:
                self._ask("duplicate_pages", "Project", e.name,
                          f"{len(pages)} wiki pages describe this one project: {', '.join(pages)}")
        for page in self._wiki_pages("people"):
            if person := self._find("Person", page["title"]) or self._find("Person", page["slug"]):
                person.fields.setdefault("wiki_pages", []).append(f"people/{page['slug']}")
        misfiled = sorted(p for e in self.g.entities.values() for p in e.fields.get("wiki_pages", [])
                          if self.onto.wiki_folder(e.type) and p.split("/", 1)[0] != self.onto.wiki_folder(e.type))
        if misfiled:
            self._ask("misfiled_pages", "Topic", misfiled[0],
                      f"{len(misfiled)} wiki page(s) sit in the wrong folder for what they are: "
                      f"{', '.join(misfiled[:6])}{' ...' if len(misfiled) > 6 else ''}",
                      "python main.py ontology wiki --apply")

    def _topic(self, page: dict, folder: str):
        if ("Topic", norm(page["slug"])) in self._not:
            return
        e = self._entity("Topic", page["slug"], page["title"], "wiki", slug=page["slug"])
        e.fields.setdefault("wiki_pages", []).append(f"{folder}/{page['slug']}")
        self._alias(e, page["slug"])
        self._alias(e, page["title"])

    # ── interests, facts, derived fields ────────────────────────────

    def _interests(self):
        claimed: set[str] = set(self.decisions.ignore_domains)
        for item in self.decisions.interests:
            domains = [d.lower() for d in item.get("domains", [])]
            claimed.update(domains)
            e = self._entity("Interest", item["slug"], item.get("name") or item["slug"], "declared",
                             slug=item["slug"], kind=item.get("kind"), domains=domains or None)
            self._alias(e, item["slug"])
            self._alias(e, item.get("name"))
            seconds = 0.0
            if domains:
                marks = ",".join("?" * len(domains))
                r = self.q(f"SELECT sum(duration_seconds) AS s, min(timestamp) AS a, max(timestamp) AS b, "
                           f"count(DISTINCT substr(timestamp, 1, 10)) AS days FROM url_events WHERE domain IN ({marks})",
                           *domains)[0]
                if r["s"]:
                    seconds += r["s"]
                    e.sources.add("url_events")
                    e.seen(r["a"], r["b"])
                    e.fields["days"] = r["days"]
            for word in item.get("calendar", []):
                for r in self.q("SELECT start, end FROM calendar_events WHERE all_day = 0 AND lower(title) LIKE ?",
                                f"%{word.lower()}%"):
                    seconds += (datetime.fromisoformat(r["end"]) - datetime.fromisoformat(r["start"])).total_seconds()
                    e.sources.add("calendar")
                    e.seen(r["start"])
            e.fields["hours"] = round(seconds / 3600, 1)
        skip = ",".join("?" * len(_WORK_CATEGORIES))
        for r in self.q(f"SELECT domain, round(sum(duration_seconds) / 3600.0, 1) AS h FROM url_events "
                        f"WHERE category NOT IN ({skip}) AND domain NOT IN ('localhost', '127.0.0.1') "
                        f"GROUP BY domain HAVING h >= 3 ORDER BY h DESC", *_WORK_CATEGORIES):
            if r["domain"] not in claimed:
                self._ask("unassigned_time", "Interest", r["domain"],
                          f"{r['h']} h on {r['domain']} belongs to no interest")

    def _facts(self):
        total = linked = 0
        # Everyone and everything a fact names besides its subject. A project counts
        # only under a name that can't be an ordinary word ("release" is one).
        distinct = {"Person": lambda n: len(n) >= 4, "Organization": lambda n: len(n) >= 3,
                    "Project": lambda n: len(n) >= 6 and bool(re.search(r"[-_\d]", n)),
                    "Topic": lambda n: len(n) >= 6 and bool(re.search(r"[-_\d]", n))}
        named = {re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I): eid
                 for (type_, name), (eid, _, _) in self.g.aliases.items()
                 if type_ in distinct and distinct[type_](name) and "@" not in name and "/" not in name
                 and not self.g.entities[eid].fields.get("is_me")}
        firsts = Counter(e.fields.get("name_norm", "").split()[0] for e in self.g.of_type("Person") if e.fields.get("name_norm"))
        for e in self.g.of_type("Person"):  # a first name only one person I know has
            first = e.fields.get("name_norm", "").split()[:1]
            if first and firsts[first[0]] == 1 and len(first[0]) >= 4 and not e.fields.get("is_me"):
                named[re.compile(rf"(?<!\w){re.escape(first[0])}(?!\w)", re.I)] = e.id
        for r in self.q("SELECT id, subject, page, statement, valid_from FROM wiki_claims "
                        "WHERE retracted_at IS NULL AND superseded_by IS NULL"):
            total += 1
            names = [r["subject"].split("/")[0], Path(r["page"]).stem]
            e = next((e for n in names for t in ("Project", "Person", "Organization", "Interest", "Topic")
                      if (e := self._find(t, n))), None)
            if e is not None:
                linked += 1
                self.g.refs.add((e.id, "ABOUT", "Fact", str(r["id"]), r["valid_from"]))
            for eid in {eid for word, eid in named.items() if eid != getattr(e, "id", None) and word.search(r["statement"])}:
                self.g.refs.add((eid, "MENTIONS", "Fact", str(r["id"]), r["valid_from"]))
        self.stats["facts"], self.stats["facts_linked"] = total, linked
        for r in self.q("SELECT commitment_id, source_ref, at FROM commitment_evidence WHERE source_kind = 'session'"):
            m = _SESSION_URI_RE.match(r["source_ref"] or "")
            if m and (eid := self._session_project.get(m.group(1))):
                self.g.refs.add((eid, "ABOUT", "Commitment", str(r["commitment_id"]), None))

    def _derive(self):
        status = {str(r["id"]): r["status"] for r in self.q("SELECT id, status FROM commitments")}
        counts: dict[str, Counter] = defaultdict(Counter)
        for eid, edge, kind, ref, _ in self.g.refs:
            if kind == "Commitment" and edge in ("OWED_TO", "OWED_BY"):
                counts[eid]["commitments"] += 1
                counts[eid]["open_commitments"] += status.get(ref) == "open"
            elif kind == "Meeting":
                counts[eid]["meetings"] += 1
            elif kind == "Fact":
                counts[eid]["facts"] += 1
        for eid, c in counts.items():
            self.g.entities[eid].fields.update({k: v for k, v in c.items() if v})
        for e in self.g.of_type("Project"):
            e.fields["first_active"], e.fields["last_active"] = e.first_seen, e.last_seen


def _letters_once(name: str) -> str:
    """The name with repeated letters written once: Aaron and Aron, saaam and Sam."""
    return re.sub(r"(.)\1+", r"\1", squash(name))


def _in_order(letters: str, word: str) -> bool:
    it = iter(word)
    return all(ch in it for ch in letters)


def build(conn, onto: Ontology, decisions: Optional[Decisions] = None, **kwargs) -> Graph:
    return Builder(conn, onto, decisions, **kwargs).build()


def write(conn, graph: Graph):
    """Replace the stored graph with this one."""
    for table in ("entity_refs", "entity_edges", "entity_aliases", "entity_review", "entities"):
        conn.execute(f"DELETE FROM {table}")
    conn.executemany(
        "INSERT INTO entities (id, type, key, name, fields, sources, first_seen, last_seen, ontology_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(e.id, e.type, e.key, e.name, json.dumps(e.fields, ensure_ascii=False, sort_keys=True),
          json.dumps(sorted(e.sources)), e.first_seen, e.last_seen, graph.version) for e in graph.entities.values()])
    conn.executemany("INSERT INTO entity_aliases (type, alias_norm, alias, entity_id, rule) VALUES (?, ?, ?, ?, ?)",
                     [(t, n, alias, eid, rule) for (t, n), (eid, alias, rule) in graph.aliases.items()])
    conn.executemany("INSERT OR IGNORE INTO entity_edges (src, edge, dst, rule) VALUES (?, ?, ?, ?)", sorted(graph.edges))
    conn.executemany("INSERT OR IGNORE INTO entity_refs (entity_id, edge, record_kind, record_ref, at) VALUES (?, ?, ?, ?, ?)",
                     sorted(graph.refs, key=lambda r: tuple(x or "" for x in r)))
    conn.executemany("INSERT INTO entity_review (kind, type, subject, detail, command) VALUES (?, ?, ?, ?, ?)",
                     [(r["kind"], r["type"], r["subject"], r["detail"], r["command"]) for r in graph.review])


def rebuild(db, decisions: Optional[Decisions] = None, **kwargs) -> tuple[Graph, dict]:
    """Build the graph from the database with my settings and decisions,
    check it against the ontology's rules, and store it if it passes."""
    from config.settings import get_settings
    from mcp_server.store import redact_text
    from ontology import decisions as decisions_file
    from ontology.schema import check, load

    onto = load()
    kwargs.setdefault("wiki_dir", get_settings().obsidian.resolved_vault_path / "retra-wiki")
    kwargs.setdefault("is_private", lambda text: redact_text(text) != text)
    with db._conn() as conn:
        graph = build(conn, onto, decisions or decisions_file.load(), **kwargs)
        report = check(onto, graph)
        if report["conforms"]:
            write(conn, graph)
    return graph, report
