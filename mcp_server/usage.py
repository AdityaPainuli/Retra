"""
Local log of MCP tool calls, so we can tell whether agents actually use Retra.

One JSON line per call in data/mcp_usage.jsonl. It never leaves the machine
and is kept out of the database, which the MCP server only opens read-only.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from capture.screen_text import redact
from config.settings import DATA_DIR
from mcp_server.store import PRIVATE, redact_text

# RETRA_USAGE_PATH points evals at their own log, so eval runs don't count
# as real use.
USAGE_PATH = Path(os.environ.get("RETRA_USAGE_PATH") or DATA_DIR / "mcp_usage.jsonl")
MAX_ARG_CHARS = 200
# Logged by the session-start hook, not by an agent, so reported apart.
BRIEF_TOOL = "session_brief"
_URL_TAIL_RE = re.compile(r"(\S)[?#]\S+")


def _clean_arg(value):
    """Arguments are often search text, so apply the same privacy rules as
    the tools' output: blocked apps/URLs dropped, secrets masked, URL query
    strings removed."""
    if not isinstance(value, str):
        return value
    if redact_text(value) != value:
        return PRIVATE
    return _URL_TAIL_RE.sub(r"\1", redact(value))[:MAX_ARG_CHARS]


def log_call(tool: str, client: str | None, args: dict, ms: int, ok: bool, chars: int,
             path: Path = USAGE_PATH):
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "client": client or "unknown",
        "tool": tool,
        "args": {k: _clean_arg(v) for k, v in args.items() if v is not None},
        "ms": ms,
        "ok": ok,
        "chars": chars,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # logging must never break a tool call


def load_calls(path: Path = USAGE_PATH) -> list[dict]:
    if not path.exists():
        return []
    calls = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            calls.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return calls


def weekly_report(weeks: int = 8, path: Path = USAGE_PATH) -> str:
    """Calls per week (Monday start) by client and tool, newest first."""
    calls = load_calls(path)
    if not calls:
        return f"No agent calls logged yet ({path})."

    this_monday = date.today() - timedelta(days=date.today().weekday())
    first = this_monday - timedelta(weeks=weeks - 1)
    by_week: dict[date, list[dict]] = defaultdict(list)
    for c in calls:
        d = datetime.fromisoformat(c["ts"]).date()
        week = d - timedelta(days=d.weekday())
        if week >= first:
            by_week[week].append(c)

    lines = [f"Agent calls to Retra, last {weeks} weeks ({len(calls)} logged in total)", ""]
    for i in range(weeks):
        week = this_monday - timedelta(weeks=i)
        wc = [c for c in by_week.get(week, []) if c["tool"] != BRIEF_TOOL]
        briefs = len(by_week.get(week, [])) - len(wc)
        failed = sum(1 for c in wc if not c.get("ok", True))
        head = f"Week of {week.isoformat()}: {len(wc)} call(s)"
        if failed:
            head += f", {failed} failed"
        if briefs:
            head += f" (plus {briefs} session brief(s))"
        lines.append(head)
        if not wc:
            continue
        clients = Counter(c["client"] for c in wc)
        tools = Counter(c["tool"] for c in wc)
        lines.append("  clients: " + ", ".join(f"{n} {k}" for k, n in clients.most_common()))
        lines.append("  tools:   " + ", ".join(f"{n} {k}" for k, n in tools.most_common()))
    return "\n".join(lines)
