"""Tests for delivering video requests to the parent: retries, the reminder, the loop."""

import asyncio
import sqlite3

import pytest
from telegram.error import BadRequest, NetworkError

from bot.telegram_bot import BrainRotGuardBot
from config import AppConfig, Config, TelegramConfig
from data.video_store import VideoStore


class _Sent:
    """What the stand-in client hands back for a sent message."""

    def __init__(self, message_id: int):
        self.message_id = message_id


class _FakeTelegram:
    """Stands in for the Telegram client.

    `fail` lists exceptions to raise, one per send, before anything gets through.
    `fail_if` is called with a message's arguments; a true result fails that send.
    """

    def __init__(self):
        self.sent: list[dict] = []
        self.fail: list[Exception] = []
        self.fail_if = None
        self._next_id = 100

    async def send_message(self, **kwargs):
        if self.fail:
            raise self.fail.pop(0)
        if self.fail_if and self.fail_if(kwargs):
            raise NetworkError("telegram unreachable")
        self._next_id += 1
        self.sent.append(kwargs)
        return _Sent(self._next_id)

    async def send_photo(self, **kwargs):
        return await self.send_message(**kwargs)

    @property
    def cards(self) -> list[dict]:
        return [m for m in self.sent if m.get("reply_markup") is not None]

    @property
    def reminders(self) -> list[dict]:
        return [m for m in self.sent if m.get("reply_markup") is None]


class _FakeThumbnailFetch:
    """Stands in for aiohttp.ClientSession: every GET answers 200 with a few bytes."""

    status = 200

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url):
        return self

    async def read(self):
        return b"not really a jpeg"


def _refuse(*args, **kwargs):
    """Stands in for a store method while the database cannot be written."""
    raise sqlite3.OperationalError("database is locked")


def _down(times: int = 2) -> list[Exception]:
    """Failures for `times` sends. A card without a thumbnail is two sends: Markdown, then plain text."""
    return [NetworkError("telegram unreachable") for _ in range(times)]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.delenv("BRG_REMINDER_MINUTES", raising=False)
    store = VideoStore(str(tmp_path / "videos.db"))
    store.create_profile("default", "Default")
    bot = BrainRotGuardBot(
        bot_token="token",
        admin_chat_id="-100123456",
        video_store=store,
        config=Config(app=AppConfig(locale="en"), telegram=TelegramConfig(reminder_minutes=10)),
    )
    telegram = _FakeTelegram()
    bot._app = type("FakeApp", (), {"bot": telegram})()
    yield bot, store, telegram
    store.close()


def _request(store, video_id="dQw4w9WgXcQ", title="Test Video", profile_id="default") -> dict:
    return store.add_video(video_id, title, "Test Channel", profile_id=profile_id)


def _age(store, column, video_id, modifier, profile_id="default"):
    store.conn.execute(
        f"UPDATE videos SET {column} = datetime('now', ?) WHERE video_id = ? AND profile_id = ?",
        (modifier, video_id, profile_id),
    )
    store.conn.commit()


def _told(store, video_id="dQw4w9WgXcQ", minutes_ago=11, message_id=555, profile_id="default"):
    """A request the parent was sent `minutes_ago` minutes ago."""
    _request(store, video_id, profile_id=profile_id)
    store.mark_notified(video_id, profile_id=profile_id, message_id=message_id)
    _age(store, "notified_at", video_id, f"-{minutes_ago} minutes", profile_id=profile_id)


# --- Sending the card -------------------------------------------------------

def test_notify_reports_success_and_marks_the_request_told(harness):
    bot, store, telegram = harness
    video = _request(store)

    assert asyncio.run(bot.notify_new_request(video)) is True

    assert len(telegram.cards) == 1
    row = store.get_video("dQw4w9WgXcQ")
    assert row["notified_at"] is not None
    assert row["notify_message_id"] == 101


def test_notify_reports_failure_and_leaves_the_request_untold(harness):
    bot, store, telegram = harness
    video = _request(store)
    telegram.fail = _down()

    assert asyncio.run(bot.notify_new_request(video)) is False

    assert store.get_video("dQw4w9WgXcQ")["notified_at"] is None


def test_notify_before_the_bot_has_started_reports_failure(harness):
    bot, store, _ = harness
    bot._app = None
    assert asyncio.run(bot.notify_new_request(_request(store))) is False


def test_card_with_a_thumbnail_goes_once_as_a_photo(harness, monkeypatch):
    bot, store, telegram = harness
    monkeypatch.setattr("bot.approval.aiohttp.ClientSession", _FakeThumbnailFetch)
    video = store.add_video(
        "dQw4w9WgXcQ", "Test Video", "Test Channel",
        thumbnail_url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
    )

    assert asyncio.run(bot.notify_new_request(video)) is True

    assert len(telegram.sent) == 1
    assert "photo" in telegram.sent[0]
    assert store.get_video("dQw4w9WgXcQ")["notify_message_id"] == 101


def test_card_that_went_out_but_could_not_be_recorded_still_counts_as_sent(harness, monkeypatch):
    bot, store, telegram = harness
    video = _request(store)
    monkeypatch.setattr(store, "mark_notified", _refuse)

    assert asyncio.run(bot.notify_new_request(video)) is True

    assert len(telegram.cards) == 1
    assert bot._unrecorded_cards == {("default", "dQw4w9WgXcQ"): 101}


def test_card_that_only_gets_through_as_plain_text_still_records_its_message_id(harness):
    bot, store, telegram = harness
    video = _request(store)
    telegram.fail = _down(1)  # the Markdown send fails; the plain-text one goes

    assert asyncio.run(bot.notify_new_request(video)) is True

    assert len(telegram.cards) == 1
    assert "parse_mode" not in telegram.cards[0]
    assert store.get_video("dQw4w9WgXcQ")["notify_message_id"] == 101


def test_card_is_made_for_and_recorded_against_the_child_who_asked(harness, monkeypatch):
    bot, store, telegram = harness
    store.create_profile("kid2", "Sam")
    _request(store, profile_id="default")
    video = _request(store, profile_id="kid2")

    assert asyncio.run(bot.notify_new_request(video, profile_id="kid2")) is True

    buttons = [b.callback_data for row in telegram.cards[0]["reply_markup"].inline_keyboard for b in row]
    assert "deny:kid2:dQw4w9WgXcQ" in buttons
    assert store.get_video("dQw4w9WgXcQ", profile_id="kid2")["notify_message_id"] == 101
    assert store.get_video("dQw4w9WgXcQ", profile_id="default")["notified_at"] is None

    monkeypatch.setattr(store, "mark_notified", _refuse)
    assert asyncio.run(bot.notify_new_request(video, profile_id="kid2")) is True
    assert bot._unrecorded_cards == {("kid2", "dQw4w9WgXcQ"): 102}
