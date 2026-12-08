"""
Retra Menubar App
A lightweight macOS menubar icon for quick access to Retra features.
Uses the `rumps` library. Shows live recording health status.
"""

import threading
import time
import webbrowser
from datetime import date, datetime, timedelta

try:
    import rumps
except ImportError:
    print("[Retra] rumps not installed. Run: pip install rumps")
    raise


from storage.database import Database
from export.obsidian import export_to_obsidian
from capture.health import get_health
from config.settings import get_settings, DB_PATH
from todos import core as todos, suggest

SUGGEST_EVERY = 3 * 3600
TODO_HINT = "e.g.  Read multi-hop paper @2pm  ·  Call Pietro tomorrow 10:30 for 15m  ·  Review RFC friday"


class RetraMenubar(rumps.App):
    def __init__(self):
        super().__init__(
            "Retra",
            icon=None,
            title="🔍 ...",
            quit_button=None,
        )
        self.db = Database(DB_PATH)
        self.settings = get_settings()
        self._last_health_ok = True
        self._notified_down = False

        self._recording_status = rumps.MenuItem("Recording: checking...")
        self._recording_status.set_callback(None)
        self._pipeline_status = rumps.MenuItem("Pipeline: checking...")
        self._pipeline_status.set_callback(None)
        self._notified_pipeline_problems: tuple = ()

        self._calendar = todos.default_calendar()
        self._open_todos = 0
        self._suggesting = threading.Lock()
        self._last_suggest = 0.0
        self._menu_sig = None
        self.build_menu()

        # Timer: update title + health every 10 seconds
        self.timer = rumps.Timer(self.update_title, 10)
        self.timer.start()
        self._maybe_suggest()

    # ── Menu ──────────────────────────────────────────────────────

    def _todo_items(self) -> list:
        now = datetime.now()
        today = todos.today(self.db, now)
        self._open_todos = sum(t["status"] == "open" for t in today)
        done = len(today) - self._open_todos
        items: list = [rumps.MenuItem("Add todo…", callback=self.add_todo, key="n")]
        head = rumps.MenuItem(f"Today · {done} of {len(today)} done" if today else "Today · nothing yet")
        items.append(head)
        used: set[str] = set()

        def unique(title: str) -> str:
            while title in used:
                title += "\u200b"  # rumps keys menu items by title
            used.add(title)
            return title

        for t in today:
            when = t["due_at"][11:16] + "  " if t["due_at"] else ""
            late = "↻ " if t["status"] == "open" and t["day"] < now.date().isoformat() else ""
            item = rumps.MenuItem(unique(f"{late}{when}{t['text']}"), callback=self._toggle(t["id"]))
            item.state = 1 if t["status"] == "done" else 0
            items.append(item)

        manage = rumps.MenuItem("Move or drop")
        for t in today:
            if t["status"] != "open":
                continue
            sub_item = rumps.MenuItem(unique(t["text"][:60]))
            sub_item.add(rumps.MenuItem("Tomorrow", callback=self._move(t["id"], 1)))
            sub_item.add(rumps.MenuItem("Next week", callback=self._move(t["id"], 7)))
            sub_item.add(rumps.MenuItem("Drop", callback=self._drop(t["id"])))
            manage.add(sub_item)
        upcoming = self.db.upcoming_todos(now.date())
        later = rumps.MenuItem(f"Upcoming ({len(upcoming)})")
        for t in upcoming:
            day = datetime.fromisoformat(t["day"]).strftime("%a")
            when = f"{day} {t['due_at'][11:16]}" if t["due_at"] else day
            later.add(rumps.MenuItem(unique(f"{when}  {t['text']}"), callback=None))
        sugg = self.db.get_suggestions("new")
        ideas = rumps.MenuItem(f"Suggestions ({len(sugg)})")
        for s in sugg:
            idea = rumps.MenuItem(unique(s["text"][:70]))
            if s.get("reason"):
                idea.add(rumps.MenuItem(unique(s["reason"][:90]), callback=None))
                idea.add(None)
            idea.add(rumps.MenuItem("Add to today", callback=self._accept(s["ref"])))
            idea.add(rumps.MenuItem("Not now", callback=self._dismiss(s["ref"])))
            ideas.add(idea)
        if sugg:
            ideas.add(None)
        ideas.add(rumps.MenuItem("Refresh suggestions", callback=self.refresh_suggestions))
        items += [x for x in (manage if any(t["status"] == "open" for t in today) else None,
                              later if upcoming else None) if x is not None]
        items += [ideas, None]
        return items

    def build_menu(self, force: bool = False):
        """Rebuild the menu when the todos, suggestions or day changed."""
        now = datetime.now()
        sig = (now.date(), tuple(tuple(t.values()) for t in todos.today(self.db, now)),
               tuple(tuple(t.values()) for t in self.db.upcoming_todos(now.date())),
               tuple(s["ref"] for s in self.db.get_suggestions("new")))
        if sig == self._menu_sig and not force:
            return
        self._menu_sig = sig
        self.menu.clear()
        self.menu.update(self._todo_items() + [
            self._recording_status,
            self._pipeline_status,
            None,
            rumps.MenuItem("Open Dashboard", callback=self.open_dashboard),
            None,
            rumps.MenuItem("Today's Stats", callback=self.show_stats),
            rumps.MenuItem("Recording Health", callback=self.show_health),
            rumps.MenuItem("Generate Journal", callback=self.generate_journal),
            rumps.MenuItem("Compile Wiki", callback=self.compile_wiki),
            None,
            rumps.MenuItem("Quit Retra", callback=self.quit_app),
        ])

    # ── Todos ─────────────────────────────────────────────────────

    def add_todo(self, _):
        window = rumps.Window(message=TODO_HINT, title="Add todo", default_text="", ok="Add", cancel="Cancel",
                              dimensions=(420, 24))
        reply = window.run()
        line = (reply.text or "").strip()
        if not reply.clicked or not line:
            return
        t = todos.add(self.db, line, calendar=self._calendar)
        when = ""
        if t["due_at"]:
            due = datetime.fromisoformat(t["due_at"])
            day = "today" if due.date() == date.today() else due.strftime("%a %d %b")
            when = f"{day} {due:%H:%M}"
            when += (", in your calendar" if t["calendar_item"] else
                     f", calendar failed: {t['calendar_error']}" if t["calendar_error"] else "")
        elif t["day"] != date.today().isoformat():
            when = datetime.fromisoformat(t["day"]).strftime("%a %d %b")
        rumps.notification("Todo added", t["text"], when or "today")
        self.build_menu(force=True)

    def _toggle(self, todo_id):
        def cb(item):
            todos.set_done(self.db, todo_id, done=not item.state)
            self.build_menu(force=True)
        return cb

    def _move(self, todo_id, days):
        def cb(_):
            todos.move_to(self.db, todo_id, date.today() + timedelta(days=days), calendar=self._calendar)
            self.build_menu(force=True)
        return cb

    def _drop(self, todo_id):
        def cb(_):
            todos.drop(self.db, todo_id, calendar=self._calendar)
            self.build_menu(force=True)
        return cb

    def _accept(self, ref):
        def cb(_):
            if t := suggest.accept(self.db, ref, calendar=self._calendar):
                rumps.notification("Todo added", t["text"], "from suggestions")
            self.build_menu(force=True)
        return cb

    def _dismiss(self, ref):
        def cb(_):
            suggest.dismiss(self.db, ref)
            self.build_menu(force=True)
        return cb

    def refresh_suggestions(self, _):
        self._maybe_suggest(force=True)

    def _maybe_suggest(self, force: bool = False):
        """Work out suggestions in the background (Claude can take a minute);
        the menu picks them up on its next tick."""
        if not self.settings.todos.suggestions:
            return
        if not force and time.time() - self._last_suggest < SUGGEST_EVERY:
            return
        if not self._suggesting.acquire(blocking=False):
            return
        self._last_suggest = time.time()

        def work():
            try:
                suggest.refresh(Database(DB_PATH))
            except Exception as e:
                print(f"[Retra] Todo suggestions failed: {e}")
            finally:
                self._suggesting.release()
        threading.Thread(target=work, daemon=True, name="retra-suggest").start()

    def _remind(self):
        for t in todos.due_reminders(self.db):
            rumps.notification("Todo coming up", t["text"], f"at {t['due_at'][11:16]}")

    def update_title(self, _):
        """Update menubar title with focus time and recording indicator."""
        try:
            self._remind()
            self.build_menu()
            self._maybe_suggest()
        except Exception as e:
            print(f"[Retra] Todo menu update failed: {e}")
        health = get_health()

        # Update recording status in menu
        if health.recording_ok:
            self._recording_status.title = "Recording: Active"
            indicator = "●"  # solid dot = recording
            if not self._last_health_ok and self._notified_down:
                rumps.notification("Retra", "Recording resumed", "Capture daemon is active again.")
                self._notified_down = False
            self._last_health_ok = True
        else:
            self._recording_status.title = "Recording: STOPPED"
            indicator = "○"  # hollow dot = not recording
            if self._last_health_ok:
                rumps.notification(
                    "Retra",
                    "Recording stopped!",
                    "Capture daemon is not running. Use 'python main.py start' to restart.",
                )
                self._notified_down = True
            self._last_health_ok = False

        problems = health.pipeline_problems
        if problems:
            self._pipeline_status.title = f"Pipeline: FAILING ({len(problems)})"
            indicator += "!"
            # Notify once per distinct set of problems, not every 10s tick
            if tuple(problems) != self._notified_pipeline_problems:
                rumps.notification(
                    "Retra",
                    "Nightly pipeline failing",
                    "; ".join(problems)[:200],
                )
                self._notified_pipeline_problems = tuple(problems)
        else:
            self._pipeline_status.title = "Pipeline: OK"
            self._notified_pipeline_problems = ()

        # Show focus time
        try:
            summary = self.db.compute_daily_summary(date.today())
            h, m = divmod(summary.focus_minutes, 60)
            self.title = f"{indicator} {h}h{m}m" + (f" · ☐{self._open_todos}" if self._open_todos else "")
        except Exception:
            self.title = f"{indicator} --"

    @rumps.clicked("Open Dashboard")
    def open_dashboard(self, _):
        port = self.settings.dashboard.port
        webbrowser.open(f"http://localhost:{port}")

    @rumps.clicked("Today's Stats")
    def show_stats(self, _):
        summary = self.db.compute_daily_summary(date.today())
        stats = (
            f"Focus Score: {summary.focus_score}/100\n"
            f"Deep Work: {summary.focus_minutes // 60}h {summary.focus_minutes % 60}m\n"
            f"Total Tracked: {summary.total_tracked_display()}\n"
            f"Longest Streak: {summary.longest_focus_streak_minutes}m\n"
            f"App Switches: {summary.app_switches}"
        )
        rumps.alert(title="Retra — Today", message=stats, ok="Close")

    @rumps.clicked("Recording Health")
    def show_health(self, _):
        health = get_health()
        lines = health.summary_lines()
        overall = "ALL OK" if health.recording_ok and not health.pipeline_problems else "NOT OK"
        msg = f"Overall: {overall}\n\n" + "\n".join(lines)
        rumps.alert(title="Retra — Recording Health", message=msg, ok="Close")

    @rumps.clicked("Generate Journal")
    def generate_journal(self, _):
        try:
            filepath = export_to_obsidian()
            rumps.notification(
                title="Retra",
                subtitle="Journal exported!",
                message=f"Saved to: {filepath.name}",
            )
        except Exception as e:
            rumps.alert(title="Export Error", message=str(e))

    @rumps.clicked("Compile Wiki")
    def compile_wiki(self, _):
        try:
            from export.wiki_compiler import compile_daily_note
            compile_daily_note()
            rumps.notification(
                title="Retra",
                subtitle="Wiki compiled!",
                message="Today's daily note compiled into wiki.",
            )
        except Exception as e:
            rumps.alert(title="Compile Error", message=str(e))

    @rumps.clicked("Quit Retra")
    def quit_app(self, _):
        rumps.quit_application()


def run_menubar():
    """Start the menubar app."""
    RetraMenubar().run()
