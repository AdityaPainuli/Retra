"""The ontology (ontology/retra.json) and the graph built from stored records:
one identity per person, organization, project, interest and topic, decided
by key fields and written-down rules, never by a model or by similarity.
"""

import json
import sqlite3

import pytest

from ontology import decisions as decisions_file
from ontology.build import build, entity_id, write
from ontology.decisions import Decisions
from ontology.schema import OntologyError, check, load
from storage.database import Database

WORK = "/Users/me/work"


class World:
    """A fixture database to fill with the records a build reads."""

    def __init__(self, tmp_path):
        self.db = Database(tmp_path / "retra.db")
        self.wiki = tmp_path / "wiki"
        self.remotes: dict[str, str] = {}
        self.decisions = Decisions()
        self.private: set[str] = set()
        self._n = 0

    def run(self, sql, *args):
        with self.db._conn() as conn:
            conn.execute(sql, args)

    def commit(self, path, sha, author="Me Myself", at="2026-11-01T10:00:00"):
        self.run("INSERT INTO git_commits (repo_path, sha, project, repo, committed_at, author, subject) "
                 "VALUES (?, ?, ?, NULL, ?, ?, 'work')", path, sha, path.rsplit("/", 1)[-1], at, author)

    def session(self, sid, cwd, project, at="2026-11-02T10:00:00"):
        self.run("INSERT INTO agent_sessions (session_id, source, cwd, project, title, started_at, ended_at) "
                 "VALUES (?, 'claude-code', ?, ?, 'Work', ?, ?)", sid, cwd, project, at, at)

    def meeting(self, event_id, *people, title="Sync", start="2026-11-03T10:00:00", end="2026-11-03T10:30:00"):
        attendees = [{"name": p[0], "email": p[1], "me": len(p) > 2} for p in people]
        self.run("INSERT INTO calendar_events (event_id, title, start, \"end\", attendees, synced_at) "
                 "VALUES (?, ?, ?, ?, ?, '2026-11-03')", event_id, title, start, end, json.dumps(attendees))

    def promise(self, who, direction="mine", status="open", session=None):
        self._n += 1
        self.run("INSERT INTO commitments (id, direction, who, what, status, fingerprint, made_at, last_seen) "
                 "VALUES (?, ?, ?, 'send it', ?, ?, '2026-11-04T10:00:00', '2026-11-04T10:00:00')",
                 self._n, direction, who, status, f"f{self._n}")
        if session:
            self.run("INSERT INTO commitment_evidence (commitment_id, kind, source_kind, source_ref, at) "
                     "VALUES (?, 'made', 'session', ?, '2026-11-04')", self._n, f"retra://session/{session}?day=2026-11-04")
        return str(self._n)

    def window(self, app, title, hint=None, at="2026-11-05T10:00:00"):
        self.run("INSERT INTO window_events (timestamp, app_name, window_title, category, project_hint) "
                 "VALUES (?, ?, ?, 'communication', ?)", at, app, title, hint)

    def visit(self, domain, seconds, category="entertainment", at="2026-11-06T10:00:00"):
        self.run("INSERT INTO url_events (timestamp, url, domain, app_name, category, duration_seconds) "
                 "VALUES (?, ?, ?, 'Browser', ?, ?)", at, f"https://{domain}/", domain, category, seconds)

    def page(self, folder, slug, title=None, aliases=None):
        (self.wiki / folder).mkdir(parents=True, exist_ok=True)
        head = f"---\ntitle: {title or slug}\n" + (f"aliases: {aliases}\n" if aliases else "") + "---\n# Page\n"
        (self.wiki / folder / f"{slug}.md").write_text(head)

    def build(self):
        conn = sqlite3.connect(self.db.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return build(conn, load(), self.decisions, wiki_dir=self.wiki, remote_of=self.remotes.get,
                         is_private=lambda text: any(word in text for word in self.private))
        finally:
            conn.close()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def named(graph, type_, name):
    hit = graph.aliases.get((type_, name.casefold()))
    return graph.entities[hit[0]] if hit else None


def records(graph, entity, kind):
    return sorted(ref for eid, _, k, ref, _ in graph.refs if eid == entity.id and k == kind)


# ── the blueprint ───────────────────────────────────────────────────

def test_the_shipped_ontology_loads_and_says_what_identifies_each_type():
    onto = load()
    assert onto.identity_types() == ["Person", "Organization", "Project", "Interest", "Topic"]
    assert all(onto.entities[t]["key"] for t in onto.identity_types())
    assert onto.allows("OWED_TO", "Commitment", "Person") and not onto.allows("OWED_TO", "Person", "Commitment")


@pytest.mark.parametrize("change, complaint", [
    (lambda o: o["entities"][0].pop("key"), "no key"),
    (lambda o: o["edges"].append({"name": "LIKES", "from": "Person", "to": "Pet"}), "unknown entity"),
    (lambda o: o["rules"].append({"id": "RT-01", "kind": "required", "class": "*"}), "declared twice"),
    (lambda o: o["entities"][0]["fields"].update(age={"type": "years"}), "unknown type"),
])
def test_a_blueprint_that_contradicts_itself_is_refused(tmp_path, change, complaint):
    raw = json.loads(json.dumps(load().raw))
    change(raw)
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(OntologyError, match=complaint):
        load(path)


# ── projects ────────────────────────────────────────────────────────

def test_worktrees_that_share_a_commit_are_one_project(world):
    world.commit(f"{WORK}/agent", "a1")
    world.commit(f"{WORK}/agent-fix-login", "a1")
    world.commit(f"{WORK}/agent-fix-login", "a2")
    world.commit(f"{WORK}/other", "b1")
    world.remotes[f"{WORK}/agent"] = "github.com/Acme/Agent"
    world.session("s1", f"{WORK}/agent-fix-login/src", "agent-fix-login")

    g = world.build()
    assert len(g.of_type("Project")) == 2
    agent = named(g, "Project", "agent-fix-login")
    assert agent is named(g, "Project", "agent") is named(g, "Project", "github.com/acme/agent")
    assert (agent.key, agent.name) == ("remote:github.com/acme/agent", "Agent"), "the repository, not a folder name"
    assert agent.fields["commits"] == 2 and agent.fields["folders"] == 2, "a1 is counted once"
    assert records(g, agent, "Session") == ["s1"] and records(g, agent, "Commit") == ["a1", "a2"]


def test_a_folder_with_no_repository_is_a_project_and_holds_the_ones_inside_it(world):
    world.commit(f"{WORK}/client/api", "c1")
    world.session("s1", f"{WORK}/client/notes", "client")
    world.session("s2", f"{WORK}/client/notes/deep", "client")
    world.session("s3", "/Users/me/Library/Application Support/Claude/scratch-workspaces/x/scratch-1", "scratch-1")

    g = world.build()
    client, api = named(g, "Project", "client"), named(g, "Project", "api")
    assert client.key == f"path:{WORK}/client" and client.fields["sessions"] == 2
    assert (api.id, "PART_OF", client.id, "folder") in g.edges
    assert named(g, "Project", "scratch-1") is None and g.stats["sessions_without_project"] == 1


def test_a_wiki_page_with_no_folder_is_a_topic_until_i_say_it_is_mine(world):
    world.commit(f"{WORK}/agent", "a1")
    world.page("projects", "agent")
    world.page("projects", "cognee", title="Cognee")
    world.page("learning", "linear-algebra", title="Linear Algebra")
    world.window("Browser", "cognee - GitHub", hint="cognee")
    world.window("Browser", "qdrant - GitHub", hint="qdrant")

    g = world.build()
    assert [e.name for e in g.of_type("Project")] == ["agent"]
    assert sorted(e.name for e in g.of_type("Topic")) == ["Cognee", "Linear Algebra"]
    assert g.not_projects == [("qdrant", 1)], "seen on screen only: nothing"

    world.decisions.projects.append("cognee")
    g = world.build()
    assert named(g, "Project", "cognee").fields["wiki_only"] and named(g, "Topic", "cognee") is None


def test_two_wiki_pages_for_one_project_are_reported(world):
    world.commit(f"{WORK}/daylens", "a1")
    world.remotes[f"{WORK}/daylens"] = "github.com/me/Retra"
    world.page("projects", "daylens")
    world.page("projects", "retra")

    g = world.build()
    project = named(g, "Project", "daylens")
    assert project is named(g, "Project", "retra") and project.name == "Retra"
    assert [r["kind"] for r in g.review] == ["duplicate_pages"]


def test_a_project_is_work_when_an_organization_owns_it_and_personal_when_i_do(world):
    world.meeting("m1", ("boss@acme.io", "boss@acme.io"))
    for path, sha, remote in ((f"{WORK}/agent", "a1", "github.com/acme/agent"), (f"{WORK}/blog", "b1", "github.com/MeMyself/blog"),
                              (f"{WORK}/lib", "l1", "github.com/someone/lib"), (f"{WORK}/acme/notes", "n1", None),
                              (f"{WORK}/acme/scratch/their-tool", "t1", "github.com/vendor/their-tool"),
                              (f"{WORK}/sketches", "k1", None)):
        world.commit(path, sha, author="Someone Else" if "their-tool" in path else "Me Myself")
        world.remotes[path] = remote
    world.commit(f"{WORK}/acme/portal", "p1")  # Acme's code under an account that is not named Acme
    world.remotes[f"{WORK}/acme/portal"] = "github.com/acme-eng/portal"

    g = world.build()
    kinds = {e.name: e.fields["kind"] for e in g.of_type("Project")}
    assert kinds == {"agent": "work", "blog": "personal", "lib": "open_source", "notes": "work",
                     "their-tool": "open_source", "sketches": "personal", "portal": "work"}
    acme, owned = named(g, "Organization", "acme.io"), lambda n: {(e, r) for s, e, d, r in g.edges if s == named(g, "Project", n).id}
    assert owned("agent") == {("OWNED_BY", "repository owner")} and owned("notes") == {("OWNED_BY", "name on its path")}
    assert owned("their-tool") == set(), "someone else's repository is not Acme's because I cloned it into Acme's folder"
    assert (named(g, "Person", "me").id, "MEMBER_OF", acme.id, "RT-13") in g.edges, "I wrote commits in a project Acme owns"

    world.decisions.kinds["lib"] = "study"
    assert named(world.build(), "Project", "lib").fields["kind"] == "study"


# ── people and organizations ────────────────────────────────────────

def test_a_person_is_their_email_and_every_way_of_writing_them_is_one_person(world):
    world.meeting("m1", ("tara.rao@acme.io", "tara.rao@acme.io"), ("me@home.io", "me@home.io", True))
    a = world.promise("Tara Rao")
    b = world.promise("Tara", status="done")
    world.promise("Dr. Tara Rao", direction="theirs")
    world.window("Slack", "Tara (DM) - Acme - 2 new items - Slack")

    g = world.build()
    tara = named(g, "Person", "tara.rao@acme.io")
    assert [e.name for e in g.of_type("Person") if not e.fields.get("is_me")] == ["Tara Rao"]
    assert tara.key == "tara.rao@acme.io" and tara.id == entity_id("Person", "tara.rao@acme.io")
    assert g.aliases[("Person", "tara")][2] == "RT-05", "the rule that joined the short name is kept"
    assert tara.fields["commitments"] == 3 and tara.fields["open_commitments"] == 2
    assert records(g, tara, "Commitment") == sorted([a, b, "3"]) and records(g, tara, "Meeting") == ["m1"]
    acme = named(g, "Organization", "Acme")
    assert acme.key == "acme.io" and (tara.id, "MEMBER_OF", acme.id, "email domain") in g.edges


def test_a_first_name_two_people_share_is_asked_about_not_guessed(world):
    world.promise("Sam Reed")
    world.promise("Sam Stone")
    world.promise("Sam")

    g = world.build()
    assert sorted(e.name for e in g.of_type("Person")) == ["Sam", "Sam Reed", "Sam Stone"]
    assert [(r["kind"], r["subject"]) for r in g.review] == [("ambiguous", "Sam")]


def test_teams_bots_and_shared_mailboxes_are_not_people(world):
    world.meeting("m1", ("hr@acme.io", "hr@acme.io"), ("jobs.acme@gmail.com", "jobs.acme@gmail.com"))
    team = world.promise("Acme HR")
    world.promise("Sentry")
    world.window("Slack", "Linear (DM) - Acme - Slack")
    world.window("WhatsApp", "\u200e+1 555 010 0199 - WhatsApp video call")
    world.window("WhatsApp", "\u200eMaya 🤓 - WhatsApp voice call")

    g = world.build()
    assert g.of_type("Person") == []
    acme = named(g, "Organization", "acme.io")
    assert records(g, acme, "Commitment") == [team], "a team's promise is its organization's"
    assert g.stats["shared_mailboxes"] == 2
    assert [r["command"] for r in g.review] == ['python main.py ontology person "Maya"'], "a call alone is asked about"

    world.decisions.people = ["Maya"]
    g = world.build()
    maya = named(g, "Person", "Maya")
    assert maya.fields["chat_events"] == 1 and maya.sources == {"declared", "whatsapp"} and g.review == []


def test_thin_sources_add_to_people_i_know_and_never_create_one(world):
    world.promise("Tara Rao")
    world.commit(f"{WORK}/lib", "l1", author="Stranger Dev")
    world.commit(f"{WORK}/lib", "l2")
    world.commit(f"{WORK}/lib", "l3")
    world.window("Slack", "Passerby (DM) - Acme - Slack")
    world.window("Brave Browser", "Tara Rao - Chat [chat.google.com]", at="2026-11-07T10:00:00")
    world.window("Brave Browser", "Meet - Tara / Me 🔊 [meet.google.com]", at="2026-11-08T10:00:00")
    world.window("Brave Browser", "Meet - Standup 🔊 [meet.google.com]")
    world.window("Brave Browser", "(4) Calendar | Me / Tara (External) | Microsoft Teams", at="2026-11-09T10:00:00")

    g = world.build()
    assert sorted(e.name for e in g.of_type("Person")) == ["Me Myself", "Tara Rao"]
    tara = named(g, "Person", "Tara")
    assert (tara.fields["chat_events"], tara.fields["call_events"]) == (1, 2)
    assert tara.fields["last_contact"] == "2026-11-09T10:00:00" and tara.sources == {"commitments", "chat", "call"}
    assert [r["subject"] for r in g.review] == ["Passerby"], "a commit author or a meeting title is not asked about"


def test_a_full_name_that_comes_after_the_short_one_is_asked_about(world):
    world.meeting("m1", ("Tara", "tara@acme.io"))
    world.promise("Tara Rao Iyer")
    g = world.build()
    assert len(g.of_type("Person")) == 2
    assert [r["command"] for r in g.review] == ['python main.py ontology same Person "Tara Rao Iyer" "Tara"']


def test_i_am_one_person_across_my_addresses_and_my_commits(world):
    for sha in ("a1", "a2", "a3"):
        world.commit(f"{WORK}/agent", sha, author="Me Myself")
    world.commit(f"{WORK}/agent", "a4", author="me myself")
    world.commit(f"{WORK}/agent", "a5", author="Guest Dev")
    world.meeting("m1", ("me@home.io", "me@home.io", True))
    world.meeting("m2", ("me@acme.io", "me@acme.io", True))
    world.window("Slack", "Me (DM) - Acme - Slack")

    g = world.build()
    me = named(g, "Person", "me")
    assert me.name == "Me Myself" and sorted(me.fields["emails"]) == ["me@acme.io", "me@home.io"]
    assert len(records(g, me, "Commit")) == 4 and "chat_events" not in me.fields
    assert [e.name for e in g.of_type("Person")] == ["Me Myself"], "someone else's commit does not make them a person"


def test_my_decisions_win_and_last_through_rebuilds(world, tmp_path):
    world.promise("Tara Rao")
    world.promise("Dan (Tara)")
    world.promise("BLK team")
    world.meeting("m1", ("tara.rao@bluelake.io", "tara.rao@bluelake.io"))

    g = world.build()
    asked = {r["subject"]: r["command"] for r in g.review if r["kind"] == "maybe_same"}
    assert asked == {"Dan": 'python main.py ontology same Person "Tara Rao" "Dan"',
                     "BLK": 'python main.py ontology same Organization "bluelake.io" "BLK"'}
    assert named(g, "Person", "Dan") is not named(g, "Person", "Tara Rao")

    path = tmp_path / "decisions.json"
    decisions_file.mark_same(world.decisions, "Person", "Tara Rao", ["Dan"])
    decisions_file.mark_same(world.decisions, "Organization", "bluelake.io", ["BLK"])
    decisions_file.mark_not(world.decisions, "Person", "Tara Rao")
    decisions_file.mark_same(world.decisions, "Person", "Dan", ["Danny"])  # folds into the group Dan is in
    world.decisions.names = {"Organization": {"bluelake.io": "Blue Lake"}}
    decisions_file.save(world.decisions, path)
    world.decisions = decisions_file.load(path)
    assert world.decisions.same["Person"] == [["Dan", "Danny", "Tara Rao"]]

    world.decisions.not_ = {}
    g = world.build()
    assert named(g, "Person", "Danny") is None and not [r for r in g.review if r["kind"] == "maybe_same"]
    assert [e.fields.get("commitments") for e in g.of_type("Person")] == [2]
    org = named(g, "Organization", "bluelake.io")
    assert org.name == "Blue Lake" and org.fields["commitments"] == 1


def test_names_that_read_alike_are_asked_about_never_merged(world):
    world.promise("Aaron")
    for minute in (1, 2, 3):
        world.window("Slack", "Aron (DM) - Acme - Slack", at=f"2026-11-05T10:0{minute}:00")

    g = world.build()
    assert len(g.of_type("Person")) == 2
    assert [r["command"] for r in g.review] == ['python main.py ontology same Person "Aaron" "Aron"']

    decisions_file.mark_different(world.decisions, "Person", "aron", "Aaron")
    decisions_file.mark_different(world.decisions, "Person", "Aaron", "Aron")
    g = world.build()
    assert world.decisions.different == {"Person": [["aron", "Aaron"]]}
    assert len(g.of_type("Person")) == 2 and g.review == [], "told once, it stops asking"


# ── interests, facts, privacy ───────────────────────────────────────

def test_an_interest_is_declared_and_its_hours_are_counted(world):
    world.decisions.interests = [{"slug": "films", "name": "Films", "kind": "entertainment", "domains": ["films.tv"]},
                                 {"slug": "fitness", "name": "Gym", "kind": "health", "calendar": ["gym"]}]
    world.decisions.ignore_domains = ["meet.acme.io"]
    world.visit("films.tv", 5400)
    world.visit("films.tv", 1800, at="2026-11-08T21:00:00")
    world.visit("clips.tv", 4 * 3600)
    world.visit("meet.acme.io", 9 * 3600, category="browsing")
    world.visit("github.com", 9 * 3600, category="coding")
    world.meeting("g1", title="GYM", start="2026-11-07T07:00:00", end="2026-11-07T08:30:00")

    g = world.build()
    films, gym = named(g, "Interest", "films"), named(g, "Interest", "gym")
    assert (films.fields["hours"], films.fields["days"], films.last_seen) == (2.0, 2, "2026-11-08T21:00:00")
    assert gym.fields["hours"] == 1.5 and gym.sources == {"declared", "calendar"}
    assert [(r["kind"], r["subject"]) for r in g.review] == [("unassigned_time", "clips.tv")]


def test_facts_and_commitments_point_at_what_they_are_about(world):
    world.commit(f"{WORK}/agent", "a1")
    world.session("s1", f"{WORK}/agent", "agent")
    world.page("people", "tara", title="Tara")
    world.page("learning", "graphs", title="Graphs")
    for i, (page, subject) in enumerate([("projects/agent.md", "agent/launch-date"), ("people/tara.md", "tara/role"),
                                         ("learning/graphs.md", "graphs/basics"), ("projects/agent.md", "old")], 1):
        world.run("INSERT INTO wiki_claims (id, page, subject, statement, confidence, valid_from, retracted_at) "
                  "VALUES (?, ?, ?, 'x', 'high', '2026-11-01', ?)", i, page, subject, "2026-11-02" if subject == "old" else None)
    promise = world.promise("Tara", session="s1")

    g = world.build()
    agent = named(g, "Project", "agent")
    assert records(g, agent, "Fact") == ["1"] and records(g, agent, "Commitment") == [promise]
    assert records(g, named(g, "Person", "tara"), "Fact") == ["2"]
    assert records(g, named(g, "Topic", "graphs"), "Fact") == ["3"]
    assert (g.stats["facts"], g.stats["facts_linked"]) == (3, 3), "a retracted fact is not in the graph"


def test_a_fact_also_points_at_everyone_it_names(world):
    world.commit(f"{WORK}/agent", "a1")
    world.commit(f"{WORK}/side-quest", "q1")
    world.commit(f"{WORK}/release", "r1")
    world.promise("Tara Rao")
    world.run("INSERT INTO wiki_claims (id, page, subject, statement, confidence, valid_from) VALUES "
              "(1, 'projects/agent.md', 'agent/owner', 'Tara asked for the release of side-quest by Friday', 'confirmed', '2026-11-01')")
    g = world.build()
    links = {(g.entities[eid].name, edge) for eid, edge, kind, ref, _ in g.refs if kind == "Fact"}
    assert links == {("agent", "ABOUT"), ("Tara Rao", "MENTIONS"), ("side-quest", "MENTIONS")}, "'release' is a word, not a mention"


def test_a_folder_i_said_is_not_my_project_stays_out(world):
    world.commit(f"{WORK}/their-fork", "f1")
    world.commit(f"{WORK}/agent", "a1")
    decisions_file.mark_not(world.decisions, "Project", "their-fork")
    g = world.build()
    assert [e.name for e in g.of_type("Project")] == ["agent"] and len(records(g, named(g, "Project", "agent"), "Commit")) == 1


def test_private_records_create_nothing(world):
    world.private.add("secret")
    world.commit(f"{WORK}/secret-app", "s1")
    world.session("s1", f"{WORK}/secret-app", "secret-app")
    world.session("s2", f"{WORK}/notes", "notes")
    world.window("Slack", "secret friend (DM) - Acme - Slack")

    g = world.build()
    assert [e.name for e in g.of_type("Project")] == ["notes"] and g.of_type("Person") == []


# ── checking and storing ────────────────────────────────────────────

def test_the_graph_is_checked_against_the_blueprints_rules(world):
    world.promise("Tara Rao")
    world.commit(f"{WORK}/agent", "a1")
    onto = load()
    g = world.build()
    assert check(onto, g) == {"conforms": True, "results": []}

    tara, agent = named(g, "Person", "Tara Rao"), named(g, "Project", "agent")
    g.edges.add((tara.id, "PART_OF", agent.id, "test"))
    g.refs.add((agent.id, "ATTENDED_BY", "Meeting", "m1", None))
    tara.sources.clear()
    agent.name = ""
    report = check(onto, g)
    assert not report["conforms"]
    assert sorted({r["rule_id"] for r in report["results"]}) == ["RT-01", "RT-03", "RT-04"]


def test_writing_replaces_the_stored_graph_and_keeps_ids(world):
    world.promise("Tara Rao")
    world.commit(f"{WORK}/agent", "a1")
    world.promise("Dan (Tara)")

    def stored():
        with world.db._conn() as conn:
            write(conn, world.build())
            return ({r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM entities")},
                    conn.execute("SELECT count(*) FROM entity_refs").fetchone()[0],
                    conn.execute("SELECT count(*) FROM entity_review").fetchone()[0],
                    {r["ontology_version"] for r in conn.execute("SELECT ontology_version FROM entities")})

    first = stored()
    assert set(first[0]) == {"Tara Rao", "Dan", "Me Myself", "agent"} and first[2] == 1
    assert first[3] == {load().version}
    assert stored() == first, "a rebuild from the same records is the same graph"

    decisions_file.mark_same(world.decisions, "Person", "Tara Rao", ["Dan"])
    names, _, questions, _ = stored()
    assert "Dan" not in names and names["Tara Rao"] == first[0]["Tara Rao"] and questions == 0


# ── the wiki follows the graph ──────────────────────────────────────

def test_a_page_moves_to_the_folder_of_what_it_is(world, tmp_path, monkeypatch):
    from export import wiki_history
    from ontology import wiki

    monkeypatch.setattr(wiki_history, "WIKI_GIT_DIR", tmp_path / "wiki.git")
    monkeypatch.setattr(wiki_history, "WIKI_LOCK_PATH", tmp_path / "wiki.lock")
    world.commit(f"{WORK}/agent", "a1")
    world.page("projects", "agent")
    world.page("projects", "cognee", title="Cognee")
    world.page("people", "tara", title="Tara")
    world.promise("Tara")
    (world.wiki / "projects" / "agent.md").write_text(
        "---\ntitle: agent\ntype: project\nrelated: [[projects/cognee]]\n---\nUses [[projects/cognee|Cognee]] and [[cognee]].\n")
    (world.wiki / "projects" / "cognee.md").write_text("---\ntitle: Cognee\ntype: project\n---\n# Cognee\nA graph memory library.\n")
    world.run("INSERT INTO wiki_claims (page, subject, statement, confidence, valid_from) "
              "VALUES ('projects/cognee.md', 'cognee/what', 'A library', 'confirmed', '2026-11-01')")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"pages": {"projects/cognee.md": {"page_hash": "old", "run_id": "r1"}}}))

    onto, g = load(), world.build()
    assert named(g, "Person", "Tara").fields["wiki_pages"] == ["people/tara"]
    assert [r["kind"] for r in g.review] == ["misfiled_pages"], "a topic under projects/ is reported"
    todo = wiki.plan(g, onto, world.wiki)
    assert todo == {"moves": [("projects/cognee", "learning/cognee")], "blocked": []}

    with world.db._conn() as conn:
        assert wiki.apply(conn, onto, world.wiki, todo["moves"], manifest) == ["learning/cognee.md"]
        assert [r[0] for r in conn.execute("SELECT page FROM wiki_claims")] == ["learning/cognee.md"]
    assert not (world.wiki / "projects" / "cognee.md").exists()
    assert (world.wiki / "learning" / "cognee.md").read_text() == "---\ntitle: Cognee\ntype: learning\n---\n# Cognee\nA graph memory library.\n"
    agent = (world.wiki / "projects" / "agent.md").read_text()
    assert "related: [[learning/cognee]]" in agent and "[[learning/cognee|Cognee]] and [[cognee]]" in agent
    assert list(json.loads(manifest.read_text())["pages"]) == ["learning/cognee.md"]
    assert "[[learning/cognee|Cognee]]" in (world.wiki / "index.md").read_text()

    g = world.build()
    assert g.review == [] and wiki.plan(g, onto, world.wiki)["moves"] == []
    assert named(g, "Topic", "cognee").fields["wiki_pages"] == ["learning/cognee"]


def test_a_move_onto_an_existing_page_is_left_for_me(world):
    from ontology import wiki

    world.page("projects", "cognee")
    world.page("learning", "cognee")
    todo = wiki.plan(world.build(), load(), world.wiki)
    assert todo["moves"] == [] and todo["blocked"] == [("projects/cognee", "learning/cognee")]
