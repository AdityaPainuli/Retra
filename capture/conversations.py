"""
Conversation windows (Slack, mail apps, Gmail and other web inboxes) get
screenshots of their own: one shortly after you open a channel or thread,
and another every REFRESH_SECONDS while it stays open, so the messages you
read are captured even though the window title doesn't change. Everything
else keeps the regular screenshot interval.

Private messaging apps (Messages, WhatsApp, Signal, Telegram) stay in
`screenshot_skip_apps` and are never shot.
"""

from __future__ import annotations

from typing import Optional

CONVERSATION_APPS = ("slack", "mail", "outlook", "microsoft teams", "discord", "superhuman", "spark", "mimestream")
CONVERSATION_SITES = ("mail.google.com", "app.slack.com", "outlook.live.com", "outlook.office", "teams.microsoft.com",
                      "discord.com/channels", "linkedin.com/messaging")
# For a browser whose URL couldn't be read.
CONVERSATION_TITLES = ("gmail", "inbox (")

SETTLE_SECONDS = 4      # a window must stay this long first (skips tabbing past)
MIN_GAP_SECONDS = 10    # between shots of different windows
REFRESH_SECONDS = 45    # between shots of the same window


def is_conversation(app: str, title: str = "", url: Optional[str] = None) -> bool:
    a, t, u = (app or "").lower(), (title or "").lower(), (url or "").lower()
    if any(x in a for x in CONVERSATION_APPS):
        return True
    if u:
        return any(x in u for x in CONVERSATION_SITES)
    return any(x in t for x in CONVERSATION_TITLES)


class ConversationShots:
    """When the conversation window in front is due for a screenshot."""

    def __init__(self):
        self._key: Optional[tuple] = None
        self._since = 0.0
        self._shot_key: Optional[tuple] = None
        self._shot_at = float("-inf")

    def due(self, key: tuple, now: float) -> bool:
        if key != self._key:
            self._key, self._since = key, now
        if now - self._since < SETTLE_SECONDS:
            return False
        if key != self._shot_key:
            return now - self._shot_at >= MIN_GAP_SECONDS
        return now - self._shot_at >= REFRESH_SECONDS

    def shot(self, key: tuple, now: float):
        """Record a shot (or a skipped one, so a private window isn't retried every poll)."""
        self._shot_key, self._shot_at = key, now

    def away(self):
        """Another kind of window is in front: settle again on return."""
        self._key = None
