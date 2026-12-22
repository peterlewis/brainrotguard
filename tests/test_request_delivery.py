"""Tests for delivering video requests to the parent: retries, the reminder, the loop."""

import asyncio
import logging
import sqlite3

import pytest
from telegram.error import BadRequest, NetworkError

import bot.delivery as delivery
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


# --- One pass: cards ----------------------------------------------------------

def test_pass_sends_the_card_for_an_untold_request(harness):
    bot, store, telegram = harness
    _request(store)

    assert asyncio.run(bot._delivery_pass()) is True

    assert len(telegram.cards) == 1
    assert store.get_undelivered_requests() == []


def test_same_video_asked_for_by_two_children_gets_a_card_each(harness):
    bot, store, telegram = harness
    store.create_profile("kid2", "Sam")
    _request(store, profile_id="default")
    _request(store, profile_id="kid2")

    assert asyncio.run(bot._delivery_pass()) is True

    assert len(telegram.cards) == 2
    assert store.get_video("dQw4w9WgXcQ", profile_id="default")["notified_at"] is not None
    assert store.get_video("dQw4w9WgXcQ", profile_id="kid2")["notified_at"] is not None


def test_pass_sends_nothing_for_a_told_request(harness):
    bot, store, telegram = harness
    _told(store, minutes_ago=1)

    assert asyncio.run(bot._delivery_pass()) is True

    assert telegram.sent == []


def test_failed_send_leaves_the_request_for_the_next_pass(harness):
    bot, store, telegram = harness
    _request(store)
    telegram.fail = _down()

    assert asyncio.run(bot._delivery_pass()) is False
    assert store.get_video("dQw4w9WgXcQ")["notified_at"] is None

    assert asyncio.run(bot._delivery_pass()) is True
    assert len(telegram.cards) == 1
    assert store.get_video("dQw4w9WgXcQ")["notified_at"] is not None


def test_cards_stop_at_the_first_failure_and_the_other_request_goes_first_next_time(harness):
    bot, store, telegram = harness
    _request(store, "older123456", title="Older")
    _age(store, "requested_at", "older123456", "-5 minutes")
    _request(store, "newer123456", title="Newer")
    telegram.fail_if = lambda message: "Older" in message["text"]  # this card can never be sent

    assert asyncio.run(bot._delivery_pass()) is False
    assert telegram.sent == []  # oldest first: it failed, so the newer one was not attempted

    assert asyncio.run(bot._delivery_pass()) is False
    # The request that has not failed yet went first and got through;
    # the one that failed before was tried after it and failed again.
    assert len(telegram.cards) == 1
    assert "Newer" in telegram.cards[0]["text"]
    assert store.get_video("newer123456")["notified_at"] is not None
    assert store.get_video("older123456")["notified_at"] is None


def test_card_that_could_not_be_recorded_is_recorded_later_and_not_sent_again(harness, monkeypatch):
    bot, store, telegram = harness
    _request(store)
    _request(store, "aaaaaaaaaaa", title="Another")
    record = store.mark_notified
    monkeypatch.setattr(store, "mark_notified", _refuse)

    assert asyncio.run(bot._delivery_pass()) is True    # both cards went
    assert asyncio.run(bot._delivery_pass()) is False   # neither can be recorded yet
    assert len(telegram.cards) == 2

    monkeypatch.setattr(store, "mark_notified", record)
    assert asyncio.run(bot._delivery_pass()) is True
    assert len(telegram.cards) == 2
    assert store.get_undelivered_requests() == []
    assert store.get_video("dQw4w9WgXcQ")["notify_message_id"] == 101
    assert store.get_video("aaaaaaaaaaa")["notify_message_id"] == 102
    assert bot._unrecorded_cards == {}


def test_a_card_that_cannot_be_recorded_does_not_hold_back_other_requests(harness, monkeypatch):
    bot, store, telegram = harness
    _request(store, "older123456", title="Older")
    _age(store, "requested_at", "older123456", "-5 minutes")
    monkeypatch.setattr(store, "mark_notified", _refuse)
    assert asyncio.run(bot._delivery_pass()) is True   # its card went; the note of it did not

    _request(store, "newer123456", title="Newer")
    assert asyncio.run(bot._delivery_pass()) is False  # the older one still cannot be recorded

    assert ["Older" in c["text"] for c in telegram.cards] == [True, False]
    assert "Newer" in telegram.cards[1]["text"]


def test_card_sent_by_the_resend_button_during_a_pass_is_not_sent_again(harness):
    bot, store, telegram = harness
    _request(store, "first123456", title="First")

    def meanwhile(message):
        # While the pass is busy sending, a second request arrives and the
        # parent resends it by hand, at a moment the database cannot take the
        # note of that.
        if not store.get_video("second12345"):
            _request(store, "second12345", title="Second")
            bot._unrecorded_cards[("default", "second12345")] = 777
        return False

    telegram.fail_if = meanwhile
    assert asyncio.run(bot._delivery_pass()) is True
    telegram.fail_if = None
    assert asyncio.run(bot._delivery_pass()) is True

    assert len(telegram.cards) == 1  # the first request's card; none for the second
    assert store.get_video("second12345")["notify_message_id"] == 777
    assert bot._unrecorded_cards == {}


def test_failed_try_counts_are_dropped_once_the_request_is_answered(harness):
    bot, store, telegram = harness
    _request(store)
    telegram.fail = _down(4)

    asyncio.run(bot._delivery_pass())
    asyncio.run(bot._delivery_pass())
    assert bot._delivery_failures == {("default", "dQw4w9WgXcQ"): 2}

    store.update_status("dQw4w9WgXcQ", "denied")
    asyncio.run(bot._delivery_pass())

    assert bot._delivery_failures == {}


def test_pass_skips_a_request_answered_since_it_was_listed(harness):
    bot, store, telegram = harness
    _request(store)
    listed = store.get_undelivered_requests()
    store.update_status("dQw4w9WgXcQ", "approved")
    store.get_undelivered_requests = lambda: listed  # the loop's list is now stale

    assert asyncio.run(bot._delivery_pass()) is True

    assert telegram.sent == []


def test_pass_skips_a_request_sent_since_it_was_listed(harness):
    bot, store, telegram = harness
    _request(store)
    listed = store.get_undelivered_requests()
    store.mark_notified("dQw4w9WgXcQ", message_id=555)  # the Resend button got there first
    store.get_undelivered_requests = lambda: listed      # the loop's list is now stale

    assert asyncio.run(bot._delivery_pass()) is True
    assert telegram.sent == []


# --- Called from the web side -------------------------------------------------

def test_request_delivery_wakes_the_loop_for_an_untold_request(harness):
    bot, store, telegram = harness
    video = _request(store)

    async def run():
        bot._delivery_wake = asyncio.Event()
        bot.request_delivery(video, "default")
        await asyncio.sleep(0)
        return bot._delivery_wake.is_set()

    assert asyncio.run(run()) is True
    assert telegram.sent == []


def test_request_delivery_sends_a_fresh_card_when_the_parent_was_already_told(harness):
    bot, store, telegram = harness
    _told(store, minutes_ago=1, message_id=555)
    video = store.get_video("dQw4w9WgXcQ")

    async def run():
        bot._delivery_wake = asyncio.Event()
        bot.request_delivery(video, "default")
        for _ in range(20):
            await asyncio.sleep(0)
        return bot._delivery_wake.is_set()

    assert asyncio.run(run()) is False
    assert len(telegram.cards) == 1
    assert store.get_video("dQw4w9WgXcQ")["notify_message_id"] == 101


def test_asking_again_sends_the_fresh_card_for_the_child_who_asked(harness):
    bot, store, telegram = harness
    store.create_profile("kid2", "Sam")
    _told(store, minutes_ago=1, message_id=555, profile_id="default")
    _told(store, minutes_ago=1, message_id=556, profile_id="kid2")
    video = store.get_video("dQw4w9WgXcQ", profile_id="kid2")

    async def run():
        bot._delivery_wake = asyncio.Event()
        bot.request_delivery(video, "kid2")
        for _ in range(20):
            await asyncio.sleep(0)

    asyncio.run(run())
    assert len(telegram.cards) == 1
    assert store.get_video("dQw4w9WgXcQ", profile_id="kid2")["notify_message_id"] == 101
    assert store.get_video("dQw4w9WgXcQ", profile_id="default")["notify_message_id"] == 555


def test_request_delivery_before_start_does_nothing(harness):
    bot, store, telegram = harness
    video = _request(store)
    bot.request_delivery(video, "default")  # no event loop, no wake event: must not raise
    assert telegram.sent == []


# --- The loop -------------------------------------------------------------------

def test_loop_delivers_at_start_and_again_when_woken(harness):
    bot, store, telegram = harness
    _request(store, "first123456", title="First")

    async def run():
        bot._start_delivery()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if store.get_undelivered_requests() == []:
                break
        first = len(telegram.cards)

        video = _request(store, "second12345", title="Second")
        bot.request_delivery(video, "default")
        for _ in range(50):
            await asyncio.sleep(0.01)
            if store.get_undelivered_requests() == []:
                break
        await bot._stop_delivery()
        return first, len(telegram.cards)

    assert asyncio.run(run()) == (1, 2)
    assert bot._delivery_task is None


def test_passes_slow_down_after_ten_failures_in_a_row():
    assert delivery._pass_delay(0) == 30
    assert delivery._pass_delay(9) == 30
    assert delivery._pass_delay(10) == 300
    assert delivery._pass_delay(50) == 300


def test_loop_counts_failed_passes_in_a_row_and_starts_again_after_a_good_one(harness, monkeypatch, caplog):
    bot, store, telegram = harness
    caplog.set_level(logging.DEBUG)
    results = iter([False, False, True, False])
    counts: list[int] = []

    async def fake_pass():
        return next(results, True)

    def fake_delay(failed_passes):
        counts.append(failed_passes)
        return 0.001

    monkeypatch.setattr(bot, "_delivery_pass", fake_pass)
    monkeypatch.setattr(delivery, "_pass_delay", fake_delay)

    async def run():
        bot._start_delivery()
        for _ in range(200):
            await asyncio.sleep(0.005)
            if len(counts) >= 4:
                break
        await bot._stop_delivery()

    asyncio.run(run())
    assert counts[:4] == [1, 2, 0, 1]
    # One line when delivery starts failing and one when it works again; none per failed pass.
    said = [r.getMessage() for r in caplog.records if r.name == "bot.delivery" and r.levelno >= logging.INFO]
    assert said[:3] == [
        "Could not deliver every request; will keep trying",
        "Request delivery is working again after 2 failed passes",
        "Could not deliver every request; will keep trying",
    ]


def test_loop_survives_a_pass_that_raises(harness, monkeypatch):
    bot, store, telegram = harness
    calls = {"n": 0}

    async def flaky_pass():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(bot, "_delivery_pass", flaky_pass)
    monkeypatch.setattr(delivery, "_pass_delay", lambda failed_passes: 0.001)

    async def run():
        bot._start_delivery()
        for _ in range(200):
            await asyncio.sleep(0.005)
            if calls["n"] >= 2:
                break
        await bot._stop_delivery()

    asyncio.run(run())
    assert calls["n"] >= 2


def test_request_arriving_during_a_pass_gets_another_pass_straight_away(harness, monkeypatch):
    bot, store, telegram = harness
    calls = {"n": 0}

    async def pass_with_arrival():
        calls["n"] += 1
        if calls["n"] == 1:
            bot._delivery_wake.set()  # a child's request lands while this pass is running
        return True

    monkeypatch.setattr(bot, "_delivery_pass", pass_with_arrival)
    monkeypatch.setattr(delivery, "_pass_delay", lambda failed_passes: 60)

    async def run():
        bot._start_delivery()
        for _ in range(100):
            await asyncio.sleep(0.005)
            if calls["n"] >= 2:
                break
        await bot._stop_delivery()

    asyncio.run(run())
    assert calls["n"] == 2


def test_stop_just_after_a_wake_still_stops_the_loop(harness):
    bot, store, telegram = harness

    async def stopped_in_time(turns):
        bot._start_delivery()
        task = bot._delivery_task
        await asyncio.sleep(0.02)   # the first pass is over; the loop is waiting
        bot._delivery_wake.set()    # a request arrives...
        for _ in range(turns):
            await asyncio.sleep(0)
        stopping = asyncio.ensure_future(bot._stop_delivery())  # ...as the app shuts down
        await asyncio.wait({task}, timeout=1)
        in_time = task.done()
        task.cancel()               # for a loop that is still going: do not leave it behind
        await asyncio.wait({task, stopping}, timeout=1)
        return in_time

    async def run():
        return [await stopped_in_time(turns) for turns in range(5)]

    assert asyncio.run(run()) == [True] * 5


def test_stop_during_a_pass_stops_the_loop(harness, monkeypatch):
    bot, store, telegram = harness
    started = []

    async def endless_pass():
        started.append(True)
        await asyncio.Event().wait()

    monkeypatch.setattr(bot, "_delivery_pass", endless_pass)

    async def run():
        bot._start_delivery()
        task = bot._delivery_task
        await asyncio.sleep(0.02)
        stopping = asyncio.ensure_future(bot._stop_delivery())
        await asyncio.wait({stopping}, timeout=1)
        return stopping.done() and task.done()

    assert asyncio.run(run()) is True
    assert started == [True]


def test_stop_cancels_a_fresh_card_that_is_still_being_sent(harness):
    bot, store, telegram = harness
    _told(store, minutes_ago=1)
    video = store.get_video("dQw4w9WgXcQ")

    async def never_answers(**kwargs):
        await asyncio.Event().wait()

    telegram.send_message = never_answers

    async def run():
        bot._start_delivery()
        bot.request_delivery(video, "default")
        await asyncio.sleep(0.02)
        sending = list(bot._delivery_tasks)
        await bot._stop_delivery()
        await asyncio.sleep(0.02)
        return [task.done() for task in sending]

    assert asyncio.run(run()) == [True]
