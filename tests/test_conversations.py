"""Conversation windows (Slack, mail, web inboxes) are screenshotted when
opened and again while they stay open; a shot that reads the same as the
window's last one is dropped."""

from datetime import datetime

from capture import conversations as conv, screen_text
from capture.conversations import ConversationShots, is_conversation
from storage.database import Database
from storage.models import Screenshot


def test_what_counts_as_a_conversation():
    assert is_conversation("Slack", "#eng - Acme - Slack")
    assert is_conversation("Mail", "Inbox")
    assert is_conversation("Brave Browser", "Re: pricing", "https://mail.google.com/mail/u/0/#inbox/abc")
    assert is_conversation("Brave Browser", "Inbox (3) - me@x.com - Gmail", None)
    assert not is_conversation("Brave Browser", "Gmail API docs", "https://developers.google.com/gmail/api")
    assert not is_conversation("Code", "mail.py - retra")


def test_shot_after_settling_then_refreshed_while_open():
    shots = ConversationShots()
    a, b = ("Slack", "#eng"), ("Slack", "#sales")
    assert not shots.due(a, 0)                      # just opened
    assert shots.due(a, conv.SETTLE_SECONDS)        # settled
    shots.shot(a, conv.SETTLE_SECONDS)
    assert not shots.due(a, conv.SETTLE_SECONDS + 10)
    assert shots.due(a, conv.SETTLE_SECONDS + conv.REFRESH_SECONDS)  # still open: new messages

    # Tabbing past a channel doesn't shoot it.
    t = 100.0
    shots.shot(a, t)
    assert not shots.due(b, t + 1)
    # Settled on it, but too soon after the last shot; then due.
    assert not shots.due(b, t + 1 + conv.SETTLE_SECONDS)
    assert shots.due(b, t + conv.MIN_GAP_SECONDS)

    # Leaving and coming back settles again.
    shots.away()
    assert not shots.due(b, t + 200)


def _shot(db, tmp_path, name, title="#eng"):
    img = tmp_path / f"{name}.jpg"
    img.write_bytes(b"x")
    return db.insert_screenshot(Screenshot(timestamp=datetime.now(), filepath=str(img), app_name="Slack",
                                           window_title=title)), img


def test_a_repeat_shot_is_dropped_with_its_image(tmp_path, monkeypatch):
    db = Database(tmp_path / "retra.db")
    texts = iter(["Anna: deck by Friday?", "Anna:  deck by Friday?", "Anna: deck by Friday?\nMe: yes", "x"])
    monkeypatch.setattr(screen_text, "extract_screen_text", lambda path: next(texts))
    first, _ = _shot(db, tmp_path, "1")
    repeat, repeat_img = _shot(db, tmp_path, "2")
    changed, _ = _shot(db, tmp_path, "3")
    other, _ = _shot(db, tmp_path, "4", title="#sales")
    for sid, name in ((first, "1"), (repeat, "2"), (changed, "3"), (other, "4")):
        assert screen_text.ocr_screenshot(db, sid, str(tmp_path / f"{name}.jpg"))
    with db._conn() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM screenshots ORDER BY id")]
    assert ids == [first, changed, other] and not repeat_img.exists()
