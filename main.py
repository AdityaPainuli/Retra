#!/usr/bin/env python3
"""
Retra — Your Day, In Focus
Main CLI entry point.

Usage:
    python main.py start       Start everything (capture + dashboard + menubar)
    python main.py stop        Stop all Retra processes
    python main.py status      Show recording health & today's stats
    python main.py capture     Start the capture daemon (foreground)
    python main.py dashboard   Start the web dashboard (foreground)
    python main.py menubar     Start the menubar app
    python main.py journal     Generate today's Obsidian journal
    python main.py journal YYYY-MM-DD  Generate journal for a specific date
    python main.py catchup     Redo failed/missed journal, reflection and wiki runs (last 3 days)
    python main.py compile     Compile today's daily note into wiki
    python main.py compile YYYY-MM-DD  Compile a specific date into wiki
    python main.py compile [YYYY-MM-DD] --force  Recompile even if the note hasn't changed
    python main.py compile-week   Generate weekly rollup
    python main.py lint        Health check the wiki
    python main.py wiki-diff [YYYY-MM-DD]  Show what the last compile (or that day's) changed in the wiki
    python main.py ask "question"  Query the wiki
    python main.py backfill    Compile all existing daily notes into wiki
    python main.py mcp         Run the read-only MCP server (stdio) for local agents
    python main.py mcp-usage   Show how often agents called the MCP server, per week
    python main.py calendar-access  Ask macOS for calendar access and sync events once
    python main.py drive-connect     Connect a Google account's Drive for meeting transcripts (repeat per account)
    python main.py drive-disconnect <email>  Forget a connected Google account
    python main.py transcripts-sync  Read transcripts from every configured source now
    python main.py commitments-scan [--days N]  Find new commitments now (headless claude -p)
    python main.py commitments [--all]  List open commitments (--all: done and dropped too)
    python main.py commitment-close <id> done|dropped|open  Close (or reopen) a commitment by hand
    python main.py ontology            Rebuild people, organizations, projects and interests from stored records
    python main.py ontology same <Type> "<keep>" "<other>"...  Decide these names are one entity
    python main.py ontology different <Type> "<a>" "<b>"  Decide these two are not the same, so it stops asking
    python main.py ontology not <Type> "<name>"   Decide this name is not an entity of that type
    python main.py ontology person "<name>"       Keep someone the records alone are too thin to create
    python main.py ontology owner "<project>" "<organization>"  Decide which organization a project belongs to
    python main.py ontology kind "<project>" work|personal|open_source  Decide what kind of project it is
    python main.py ontology wiki [--apply]        Show (or make) the page moves that put each wiki page in its entity's folder
    python main.py ontology vault [--apply]       Show (or make) the Obsidian vault follow the graph: a note per entity, days linked to them
    python main.py ontology project "<name>"      Decide a wiki page with no folder is a project of mine
    python main.py ontology name <Type> "<name>" "<shown as>"  Choose the name an entity is shown under
    python main.py brief [--hook]  Print the session-start brief for this folder (--hook: read a Claude Code hook's JSON from stdin)
    python main.py wiki-eval [--pages N]  Check sampled wiki claims against the raw records
    python main.py agent-eval [--model M] [--runs N]  Score an agent's answers with and without Retra
    python main.py install     Install as macOS Launch Agent (auto-start on login)
    python main.py uninstall   Remove Launch Agent
    python main.py install <agent>    Add Retra's MCP server and skill to claude, codex or cursor
    python main.py install --list     Show each agent and whether Retra is installed there
    python main.py uninstall <agent>  Remove Retra's MCP server and skill from an agent
    python main.py install brief-hook    Give every new Claude Code session the brief (SessionStart hook)
    python main.py uninstall brief-hook  Remove that hook
"""

import sys
import os
import subprocess
import signal
import time
from datetime import date
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))


def cmd_start():
    """Launch capture daemon + dashboard + menubar in one command."""
    from capture.health import get_health
    from config.settings import PID_PATH

    health = get_health()
    script = str(Path(__file__).resolve())
    python = sys.executable
    log_dir = Path.home() / "Library" / "Logs"
    log_dir.mkdir(exist_ok=True)

    # 1. Start capture daemon (background)
    if health.daemon_running:
        print(f"  Capture daemon already running (PID {health.daemon_pid})")
    else:
        capture_log = log_dir / "retra.log"
        capture_err = log_dir / "retra.error.log"
        with open(capture_log, "a") as out, open(capture_err, "a") as err:
            proc = subprocess.Popen(
                [python, script, "capture"],
                stdout=out, stderr=err,
                start_new_session=True,
            )
        # Wait briefly and verify it started
        time.sleep(1)
        health = get_health()
        if health.daemon_running:
            print(f"  Capture daemon started (PID {health.daemon_pid})")
        else:
            print(f"  WARNING: Capture daemon may not have started (PID {proc.pid})")
            print(f"  Check logs: {capture_err}")

    # 2. Start dashboard (background)
    dash_pid_path = Path(__file__).resolve().parent / "data" / "dashboard.pid"
    dash_running = False
    if dash_pid_path.exists():
        try:
            pid = int(dash_pid_path.read_text().strip())
            os.kill(pid, 0)
            dash_running = True
            print(f"  Dashboard already running (PID {pid})")
        except (ProcessLookupError, ValueError, OSError):
            pass

    if not dash_running:
        dash_log = log_dir / "retra-dashboard.log"
        with open(dash_log, "a") as out:
            proc = subprocess.Popen(
                [python, script, "dashboard"],
                stdout=out, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        dash_pid_path.parent.mkdir(parents=True, exist_ok=True)
        dash_pid_path.write_text(str(proc.pid))
        print(f"  Dashboard started (PID {proc.pid}) — http://localhost:5173")

    # 3. Start menubar (background)
    menu_pid_path = Path(__file__).resolve().parent / "data" / "menubar.pid"
    menu_running = False
    if menu_pid_path.exists():
        try:
            pid = int(menu_pid_path.read_text().strip())
            os.kill(pid, 0)
            menu_running = True
            print(f"  Menubar already running (PID {pid})")
        except (ProcessLookupError, ValueError, OSError):
            pass

    if not menu_running:
        proc = subprocess.Popen(
            [python, script, "menubar"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        menu_pid_path.parent.mkdir(parents=True, exist_ok=True)
        menu_pid_path.write_text(str(proc.pid))
        print(f"  Menubar started (PID {proc.pid})")

    print()
    print("Retra is running. Use 'python main.py status' to verify recording.")
    print("Use 'python main.py stop' to stop everything.")


def cmd_stop():
    """Stop all Retra processes."""
    from config.settings import PID_PATH

    data_dir = Path(__file__).resolve().parent / "data"
    pid_files = {
        "Capture daemon": PID_PATH,
        "Dashboard": data_dir / "dashboard.pid",
        "Menubar": data_dir / "menubar.pid",
    }

    any_stopped = False
    for name, pid_path in pid_files.items():
        if pid_path.exists():
            try:
                pid = int(pid_path.read_text().strip())
                os.kill(pid, signal.SIGTERM)
                print(f"  Stopped {name} (PID {pid})")
                any_stopped = True
            except ProcessLookupError:
                print(f"  {name} was not running (stale PID file)")
            except (ValueError, OSError) as e:
                print(f"  Could not stop {name}: {e}")
            finally:
                try:
                    pid_path.unlink(missing_ok=True)
                except Exception:
                    pass
        else:
            print(f"  {name}: not running")

    if any_stopped:
        print("\nRetra stopped.")
    else:
        print("\nNothing was running.")


def cmd_capture():
    from capture.daemon import run_daemon
    run_daemon()


def cmd_dashboard():
    from ui.server import run_server
    run_server()


def cmd_menubar():
    from ui.menubar import run_menubar
    run_menubar()


def cmd_journal(target_date: str = None):
    from export.catchup import journal_lock
    from export.obsidian import export_to_obsidian

    if target_date:
        d = date.fromisoformat(target_date)
    else:
        d = date.today()

    with journal_lock():
        filepath = export_to_obsidian(d)
    print(f"Journal exported: {filepath}")


def cmd_catchup():
    from export.catchup import run_catchup

    done = run_catchup()
    print("Catch-up complete" if done else "Catch-up incomplete, will retry")


def cmd_compile(*args: str):
    from export.wiki_compiler import compile_daily_note

    force = "--force" in args
    dates = [a for a in args if a != "--force"]
    d = date.fromisoformat(dates[0]) if dates else date.today()
    compile_daily_note(d, force=force)


def cmd_compile_week():
    from export.wiki_compiler import compile_week
    compile_week()


def cmd_lint():
    from export.wiki_compiler import lint_wiki
    lint_wiki()


def cmd_wiki_diff(day: str = None):
    from export.wiki_compiler import _get_wiki_dir
    from export.wiki_history import diff
    print(diff(_get_wiki_dir(), day))


def cmd_ask(question: str):
    from export.wiki_compiler import query_wiki
    query_wiki(question)


def cmd_backfill():
    """Compile all existing daily notes into the wiki."""
    from export.wiki_compiler import compile_daily_note
    settings = __import__("config.settings", fromlist=["get_settings"]).get_settings()
    vault_path = settings.obsidian.resolved_vault_path
    daylens_dir = vault_path / settings.obsidian.daily_notes_folder

    notes = sorted(daylens_dir.glob("*.md"))
    print(f"[Retra] Found {len(notes)} daily notes to backfill")

    for note_path in notes:
        date_str = note_path.stem
        try:
            d = date.fromisoformat(date_str)
            print(f"  Compiling {date_str}...")
            compile_daily_note(d)
        except ValueError:
            continue

    print("[Retra] Backfill complete")


def cmd_mcp():
    from mcp_server.server import run
    run()


def cmd_brief(*args: str):
    from mcp_server import brief
    if "--hook" in args:
        text = brief.run_hook(sys.stdin.read())
    else:
        text = brief.build(os.getcwd())
    if text:
        print(text)


def cmd_calendar_access():
    from capture.calendar import CalendarError, request_access, sync_calendar
    from storage.database import Database
    from config.settings import DB_PATH
    try:
        state = request_access()
        if state != "granted":
            print(f"[Retra] Calendar access: {state}. Allow retra-calendar in System Settings > "
                  "Privacy & Security > Calendars, then run this again.")
            sys.exit(1)
        from config.settings import get_settings
        synced = sync_calendar(Database(DB_PATH), retention_days=get_settings().privacy.event_retention_days)
        print(f"[Retra] Calendar access granted. Synced {synced} event(s).")
    except CalendarError as e:
        print(f"[Retra] Calendar: {e}")
        sys.exit(1)


def cmd_drive_connect():
    from capture.google_drive import DriveError, accounts, connect
    try:
        email = connect()
    except DriveError as e:
        print(f"[Retra] Not connected: {e}")
        sys.exit(1)
    print(f"[Retra] Connected {email}. Connected accounts: {', '.join(accounts())}")
    print("Add it to config/settings.toml to read its transcripts:\n")
    print(f'[[sources.transcripts]]\nkind = "google_drive"\naccount = "{email}"')


def cmd_drive_disconnect(email: str):
    from capture.google_drive import disconnect
    print(f"[Retra] Removed {email}" if disconnect(email) else f"[Retra] {email} wasn't connected")


def cmd_transcripts_sync():
    from capture.transcripts import sync_transcripts
    from config.settings import DB_PATH, get_settings
    from storage.database import Database
    settings = get_settings()
    sources = settings.sources.transcripts
    if not sources:
        print("[Retra] No transcript sources: add [[sources.transcripts]] entries to config/settings.toml")
        sys.exit(1)
    print(f"[Retra] Synced {sync_transcripts(Database(DB_PATH), sources, retention_days=settings.privacy.event_retention_days)} transcript(s) "
          f"from {len(sources)} source(s). Problems, if any, are in the log above.")


def cmd_commitments_scan(*args: str):
    from config.settings import DB_PATH
    from export.commitments import scan
    from storage.database import Database
    days = int(_flag(args, "--days", "0")) or None
    stats = scan(Database(DB_PATH), days=days)
    print(f"[Retra] Read {stats['units']} new or changed source(s) in {stats['batches']} batch(es): "
          f"{stats['added']} commitment(s) found or seen again, {stats['completed']} marked done"
          + (f", {stats['failed']} batch(es) failed (see the log above)" if stats["failed"] else ""))


def cmd_commitments(*args: str):
    from config.settings import DB_PATH
    from storage.database import Database
    rows = Database(DB_PATH).get_commitments(status=None if "--all" in args else "open", limit=500)
    if not rows:
        print("[Retra] No commitments yet. Run `python main.py commitments-scan`.")
        return
    for c in rows:
        arrow = "I owe" if c["direction"] == "mine" else "owes me"
        who = f"{arrow} {c['who']}" if c["direction"] == "mine" else f"{c['who']} {arrow}"
        due = f"  due {c['due']}" if c["due"] else ""
        status = "" if c["status"] == "open" else f"  [{c['status']}]"
        print(f"#{c['id']:<4} {who}: {c['what']}{due}{status}  (since {c['made_at'][:10]})")


def cmd_ontology(*args: str):
    from config.settings import DB_PATH
    from ontology import decisions as decisions_file
    from ontology.build import rebuild
    from ontology.schema import load
    from storage.database import Database

    if args and args[0] == "vault":
        return _ontology_vault("--apply" in args)
    if args and args[0] == "wiki":
        return _ontology_wiki("--apply" in args)
    if args:
        types = load().identity_types()
        need = {"same": 4, "different": 4, "not": 3, "name": 4, "project": 2, "person": 2, "owner": 3, "kind": 3}.get(args[0])
        if (need is None or len(args) < need or (args[0] not in ("project", "person", "owner", "kind") and args[1] not in types)
                or (args[0] == "kind" and args[2] not in ("work", "personal", "open_source"))):
            print('Usage: python main.py ontology [same <Type> "<keep>" "<other>"... | different <Type> "<a>" "<b>" | not <Type> "<name>" | '
                  f'project "<name>" | person "<name>" | name <Type> "<name>" "<shown as>" | owner "<project>" "<organization>" | '
                  f'kind "<project>" work|personal|open_source]\nTypes: {", ".join(types)}')
            sys.exit(1)
        decisions = decisions_file.load()
        if args[0] == "same":
            decisions_file.mark_same(decisions, args[1], args[2], list(args[3:]))
        elif args[0] == "different":
            decisions_file.mark_different(decisions, args[1], args[2], args[3])
        elif args[0] == "not":
            decisions_file.mark_not(decisions, args[1], args[2])
        elif args[0] == "project":
            decisions_file.mark_project(decisions, args[1])
        elif args[0] == "person":
            decisions.people.append(args[1]) if args[1] not in decisions.people else None
        elif args[0] == "owner":
            decisions.owners[args[1]] = args[2]
        elif args[0] == "kind":
            decisions.kinds[args[1]] = args[2]
        else:
            decisions.names.setdefault(args[1], {})[args[2]] = args[3]
        decisions_file.save(decisions)

    graph, report = rebuild(Database(DB_PATH))
    if not report["conforms"]:
        print(f"[Retra] Graph breaks the ontology's rules, nothing written ({len(report['results'])} finding(s)):")
        for r in report["results"][:20]:
            print(f"  {r['rule_id']} {r['message']}")
        sys.exit(1)
    counts = {t: len(graph.of_type(t)) for t in load().identity_types()}
    print(f"[Retra] Ontology {graph.version}: " + ", ".join(f"{n} {t.lower()}(s)" for t, n in counts.items())
          + f"; {len(graph.refs)} record link(s), {len(graph.review)} question(s) for you")
    for item in graph.review:
        print(f"  ? {item['detail']}" + (f"\n      {item['command']}" if item["command"] else ""))


def _ontology_vault(apply: bool):
    from config.settings import DB_PATH, get_settings
    from mcp_server.store import redact_text
    from ontology import vault
    from ontology.build import rebuild
    from ontology.schema import load
    from storage.database import Database

    db = Database(DB_PATH)
    graph, report = rebuild(db)
    if not report["conforms"]:
        print("[Retra] The graph breaks the ontology's rules; fix that first (python main.py ontology).")
        sys.exit(1)
    out_dir = get_settings().obsidian.output_dir
    with db._conn() as conn:
        links = vault.Links(conn, load(), is_private=lambda text: redact_text(text) != text)
        todo = vault.plan(links, out_dir)
        old = ", ".join(f"{n} in {folder}/" for folder, n in todo["old"].items())
        print(f"[Retra] {todo['entities']} entity note(s) to keep current, {len(todo['daily'])} daily note(s) to relink"
              + (f", {sum(todo['old'].values())} old note(s) to move out ({old})" if old else "") + ".")
        if not apply and (todo["daily"] or todo["old"]):
            print("[Retra] Run `python main.py ontology vault --apply`. Old notes are moved beside the vault, not deleted.")
            return
        archive = vault.apply(links, out_dir, todo)
    print(f"[Retra] Vault follows the graph: {out_dir}" + (f". Old notes are in {archive}" if archive else ""))


def _ontology_wiki(apply: bool):
    from config.settings import DB_PATH
    from export.wiki_compiler import MANIFEST_PATH, _get_wiki_dir
    from ontology import wiki
    from ontology.build import rebuild
    from ontology.schema import load
    from storage.database import Database

    db, onto, wiki_dir = Database(DB_PATH), load(), _get_wiki_dir()
    graph, report = rebuild(db)
    if not report["conforms"]:
        print("[Retra] Graph breaks the ontology's rules, no page moved. Run `python main.py ontology`.")
        sys.exit(1)
    todo = wiki.plan(graph, onto, wiki_dir)
    for old, new in todo["blocked"]:
        print(f"  ! {old} cannot move to {new}: that page exists. Merge them by hand.")
    for old, new in todo["moves"]:
        print(f"  {old} -> {new}")
    if not todo["moves"]:
        print("[Retra] Every page is in its entity's folder.")
    elif not apply:
        print(f"[Retra] {len(todo['moves'])} page(s) to move. Run `python main.py ontology wiki --apply`.")
    else:
        with db._conn() as conn:
            wiki.apply(conn, onto, wiki_dir, todo["moves"], MANIFEST_PATH)
        rebuild(db)
        print(f"[Retra] Moved {len(todo['moves'])} page(s).")


def cmd_commitment_close(cid: str, status: str):
    from config.settings import DB_PATH
    from storage.database import Database
    if status not in ("done", "dropped", "open") or not cid.isdigit():
        print("Usage: python main.py commitment-close <id> done|dropped|open")
        sys.exit(1)
    changed = Database(DB_PATH).close_commitment(int(cid), status)
    print(f"[Retra] #{cid} is now {status}." if changed else f"[Retra] #{cid} not found or already {status}.")


def cmd_mcp_usage():
    from mcp_server.usage import weekly_report
    print(weekly_report())


def _flag(args: tuple, name: str, default: str) -> str:
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else default


def cmd_wiki_eval(*args: str):
    from evals import wiki_eval
    try:
        report, path = wiki_eval.run(pages=int(_flag(args, "--pages", "15")))
    except RuntimeError as e:
        print(f"[Retra] wiki-eval failed: {e}")
        sys.exit(1)
    print(wiki_eval.table(report, wiki_eval.previous_report("wiki", report["date"])))
    if failed := report["summary"]["failed_pages"]:
        print(f"[Retra] {len(failed)} page(s) failed and are left out of the rates: {', '.join(failed)}")
    print(f"[Retra] Saved {path}")


def cmd_agent_eval(*args: str):
    from evals import agent_eval, wiki_eval
    report, path = agent_eval.run(model=_flag(args, "--model", "sonnet"), repeats=int(_flag(args, "--runs", "1")))
    if report is None:
        print(f"[Retra] Write the questions and gold answers in {agent_eval.SCENARIOS_PATH} first "
              f"(a template is there), using real dates instead of placeholders.")
        sys.exit(1)
    print(agent_eval.table(report, wiki_eval.previous_report("agent", report["date"])))
    print(f"[Retra] Saved {path}")


def cmd_status():
    from capture.health import get_health
    from storage.database import Database
    from config.settings import DB_PATH

    print(f"\n  Retra — {date.today().strftime('%A, %B %d')}")
    print(f"{'─' * 44}")

    # Recording health
    health = get_health()
    print("\n  RECORDING HEALTH")
    if health.recording_ok:
        print("  Status:       ALL OK")
    elif health.daemon_running:
        print("  Status:       DEGRADED (heartbeat stale)")
    else:
        print("  Status:       NOT RECORDING")

    for line in health.summary_lines():
        print(line)

    # Today's stats
    if health.db_exists:
        db = Database(DB_PATH)
        summary = db.compute_daily_summary(date.today())
        print(f"\n  TODAY'S ACTIVITY")
        print(f"  Focus Score:    {summary.focus_score}/100")
        print(f"  Deep Work:      {summary.focus_minutes // 60}h {summary.focus_minutes % 60}m")
        print(f"  Total Tracked:  {summary.total_tracked_display()}")
        print(f"  Longest Streak: {summary.longest_focus_streak_minutes}m")
        print(f"  App Switches:   {summary.app_switches}")
        print(f"  Communication:  {summary.communication_minutes}m")
        print(f"  Browsing:       {summary.browsing_minutes}m")
        print(f"  Entertainment:  {summary.entertainment_minutes}m")
    else:
        print("\n  No database yet — start recording first.")

    print()


def _make_plist(label: str, command: str, log_name: str, keep_alive: bool = True) -> str:
    """Generate a launchd plist XML for a Retra service."""
    python_path = sys.executable
    script_path = Path(__file__).resolve()
    home = Path.home()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_path}</string>
        <string>{script_path}</string>
        <string>{command}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <{'true' if keep_alive else 'false'}/>
    <key>StandardOutPath</key>
    <string>{home}/Library/Logs/{log_name}.log</string>
    <key>StandardErrorPath</key>
    <string>{home}/Library/Logs/{log_name}.error.log</string>
</dict>
</plist>"""


SERVICES = [
    ("com.retra.capture",   "capture",   "retra",           True),
    ("com.retra.dashboard", "dashboard", "retra-dashboard", True),
    ("com.retra.menubar",   "menubar",   "retra-menubar",   False),
]

JOURNAL_LABEL = "com.retra.journal"


def _make_scheduled_plist(label: str, command: str, hour: int, minute: int, log_name: str) -> str:
    """Generate a launchd plist that runs a command daily at a specific time."""
    python_path = sys.executable
    script_path = Path(__file__).resolve()
    home = Path.home()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_path}</string>
        <string>{script_path}</string>
        <string>{command}</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>{hour}</integer>
        <key>Minute</key>
        <integer>{minute}</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>{home}/Library/Logs/{log_name}.log</string>
    <key>StandardErrorPath</key>
    <string>{home}/Library/Logs/{log_name}.error.log</string>
</dict>
</plist>"""


def cmd_install():
    """Install all Retra services as macOS Launch Agents.
    They auto-start on login and survive sleep/wake cycles."""
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(exist_ok=True)

    # Stop existing processes first so launchd takes over cleanly
    cmd_stop()
    print()

    for label, command, log_name, keep_alive in SERVICES:
        plist_path = plist_dir / f"{label}.plist"

        # Unload if already loaded
        os.system(f"launchctl unload {plist_path} 2>/dev/null")

        plist_path.write_text(_make_plist(label, command, log_name, keep_alive))
        os.system(f"launchctl load {plist_path}")
        print(f"  Installed {label}")

    # Install scheduled journal + compile (daily at 23:00)
    # journal already auto-triggers wiki compile, so one job handles both
    journal_plist_path = plist_dir / f"{JOURNAL_LABEL}.plist"
    os.system(f"launchctl unload {journal_plist_path} 2>/dev/null")
    journal_plist_path.write_text(
        _make_scheduled_plist(JOURNAL_LABEL, "journal", 23, 0, "retra-journal")
    )
    os.system(f"launchctl load {journal_plist_path}")
    print(f"  Installed {JOURNAL_LABEL} (daily at 23:00)")

    print()
    print("Retra installed. All services will:")
    print("  - Start automatically on login")
    print("  - Resume after sleep/wake")
    print("  - Restart if they crash (capture + dashboard)")
    print("  - Auto-export journal + compile wiki daily at 23:00")
    print()
    print(f"Logs: ~/Library/Logs/retra*.log")
    print("To remove: python main.py uninstall")


def cmd_uninstall():
    """Remove all Retra Launch Agents."""
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    any_found = False

    all_labels = [label for label, _, _, _ in SERVICES] + [JOURNAL_LABEL]
    for label in all_labels:
        plist_path = plist_dir / f"{label}.plist"
        if plist_path.exists():
            os.system(f"launchctl unload {plist_path}")
            plist_path.unlink()
            print(f"  Removed {label}")
            any_found = True

    if any_found:
        print("\nRetra Launch Agents removed.")
    else:
        print("No Launch Agents found.")


def cmd_install_agent(agent: str):
    from mcp_server.install import InstallError, install, list_hosts

    if agent == "--list":
        print(list_hosts())
        return
    if agent == "brief-hook":
        from mcp_server.install import install_hook
        try:
            changed = install_hook()
        except InstallError as e:
            print(f"[Retra] Not installed: {e}")
            sys.exit(1)
        print(f"  Wrote {changed[0]}" if changed else "[Retra] Brief hook already installed, nothing changed")
        return
    try:
        changed = install(agent)
    except InstallError as e:
        print(f"[Retra] Not installed: {e}")
        sys.exit(1)
    if not changed:
        print(f"[Retra] Already installed for {agent}, nothing changed")
        return
    for line in changed:
        print(f"  Wrote {line}")
    print(f"\n[Retra] Installed for {agent}. Restart the agent to pick up the MCP server.")


def cmd_uninstall_agent(agent: str):
    from mcp_server.install import InstallError, uninstall, uninstall_hook

    try:
        removed = uninstall_hook() if agent == "brief-hook" else uninstall(agent)
    except InstallError as e:
        print(f"[Retra] Not uninstalled: {e}")
        sys.exit(1)
    for line in removed:
        print(f"  Removed {line}")
    print(f"[Retra] Uninstalled from {agent}" if removed else f"[Retra] Nothing to remove for {agent}")


COMMANDS = {
    "start": cmd_start,
    "stop": cmd_stop,
    "status": cmd_status,
    "capture": cmd_capture,
    "dashboard": cmd_dashboard,
    "menubar": cmd_menubar,
    "journal": cmd_journal,
    "catchup": cmd_catchup,
    "compile": cmd_compile,
    "compile-week": cmd_compile_week,
    "lint": cmd_lint,
    "wiki-diff": cmd_wiki_diff,
    "ask": cmd_ask,
    "backfill": cmd_backfill,
    "mcp": cmd_mcp,
    "mcp-usage": cmd_mcp_usage,
    "brief": cmd_brief,
    "calendar-access": cmd_calendar_access,
    "drive-connect": cmd_drive_connect,
    "drive-disconnect": cmd_drive_disconnect,
    "transcripts-sync": cmd_transcripts_sync,
    "commitments-scan": cmd_commitments_scan,
    "commitments": cmd_commitments,
    "commitment-close": cmd_commitment_close,
    "ontology": cmd_ontology,
    "wiki-eval": cmd_wiki_eval,
    "agent-eval": cmd_agent_eval,
    "install": cmd_install,
    "uninstall": cmd_uninstall,
}


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    command = sys.argv[1]

    if command not in COMMANDS:
        print(f"Unknown command: {command}")
        print(f"Available: {', '.join(COMMANDS.keys())}")
        sys.exit(1)

    # Pass extra args to commands that accept them
    if command in ("compile", "wiki-eval", "agent-eval", "brief", "commitments-scan", "commitments", "ontology"):
        COMMANDS[command](*sys.argv[2:])
    elif command == "drive-disconnect":
        if len(sys.argv) < 3:
            print("Usage: python main.py drive-disconnect <email>")
            sys.exit(1)
        cmd_drive_disconnect(sys.argv[2])
    elif command == "commitment-close":
        if len(sys.argv) < 4:
            print("Usage: python main.py commitment-close <id> done|dropped|open")
            sys.exit(1)
        cmd_commitment_close(sys.argv[2], sys.argv[3])
    elif command in ("journal", "wiki-diff") and len(sys.argv) > 2:
        COMMANDS[command](sys.argv[2])
    elif command == "install" and len(sys.argv) > 2:
        cmd_install_agent(sys.argv[2])
    elif command == "uninstall" and len(sys.argv) > 2:
        cmd_uninstall_agent(sys.argv[2])
    elif command == "ask":
        if len(sys.argv) < 3:
            print("Usage: python main.py ask \"your question here\"")
            sys.exit(1)
        cmd_ask(" ".join(sys.argv[2:]))
    else:
        COMMANDS[command]()


if __name__ == "__main__":
    main()
