"""Tests for starting the bot: a start that fails, and starting the web app without Telegram."""

import asyncio
import logging
import sqlite3

import pytest
from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter, TelegramError, TimedOut

import bot.telegram_bot as telegram_bot
from bot.telegram_bot import BrainRotGuardBot
from config import Config, DatabaseConfig, TelegramConfig
from data.video_store import VideoStore

TOKEN = "123456:secret-token"


class _FakeRequest:
    """Stands in for the HTTP client that start() opens."""

    def __init__(self):
        self.closed = False

    async def shutdown(self):
        self.closed = True


class _FakeClient:
    """Stands in for the Telegram client of a started application."""

    def __init__(self, starts):
        self._starts = starts
        self.sent: list[dict] = []

    async def send_message(self, **kwargs):
        if self._starts.on_send:
            self._starts.on_send()
        self.sent.append(kwargs)
        return type("Sent", (), {"message_id": 100 + len(self.sent)})()


class _FakeUpdater:
    def __init__(self, app):
        self._app = app
        self.running = False

    async def start_polling(self, **kwargs):
        self._app.polling_options = kwargs
        self.running = True
        try:
            self._app.step("start_polling")
        except Exception:
            # As in the library: an error puts the flag back, a cancellation does not.
            self.running = False
            raise

    async def stop(self):
        if not self.running:
            raise RuntimeError("This Updater is not running!")
        self.running = False


class _FakeApp:
    """Stands in for the Telegram application.

    It behaves like the library where start() can tell the difference: stopping
    what is not running raises, and shutting down what never initialized does
    nothing. `fail` maps a step ("initialize", "start" or "start_polling") to
    the error that step raises.
    """

    def __init__(self, starts, fail=None):
        self.fail = dict(fail or {})
        self.initialized = False
        self.running = False
        self.polling_options = None
        self.bot = _FakeClient(starts)
        self.updater = _FakeUpdater(self)

    def step(self, name):
        if name in self.fail:
            raise self.fail[name]

    async def initialize(self):
        self.step("initialize")
        self.initialized = True

    async def start(self):
        self.step("start")
        self.running = True

    async def stop(self):
        if not self.running:
            raise RuntimeError("This Application is not running!")
        self.running = False

    async def shutdown(self):
        if self.running:
            raise RuntimeError("This Application is still running!")
        self.initialized = False


class _Starts:
    """What a test sets up and sees about the bot's attempts to start."""

    def __init__(self):
        self.plan: list[dict] = []   # one `fail` mapping per attempt; attempts beyond the list succeed
        self.attempts: list[tuple[_FakeApp, _FakeRequest]] = []
        self.on_send = None          # called whenever a stand-in client sends a message

    def build(self):
        pair = (_FakeApp(self, self.plan.pop(0) if self.plan else None), _FakeRequest())
        self.attempts.append(pair)
        return pair


@pytest.fixture
def start_harness(tmp_path, monkeypatch):
    monkeypatch.setattr(telegram_bot, "START_RETRY_INTERVAL", 0.01)
    store = VideoStore(str(tmp_path / "videos.db"))
    store.create_profile("default", "Default")
    bot = BrainRotGuardBot(bot_token=TOKEN, admin_chat_id="-100123456", video_store=store, config=Config())
    starts = _Starts()
    monkeypatch.setattr(bot, "_build_application", starts.build)
    yield bot, starts
    store.close()


def _unreachable() -> dict:
    return {"initialize": NetworkError("telegram unreachable")}


def _logged(caplog, level=logging.INFO) -> list[str]:
    """What the bot's start-up code logged at `level` or above, in order."""
    return [r.getMessage() for r in caplog.records if r.name == "bot.telegram_bot" and r.levelno >= level]


async def _until(condition, timeout=2.0):
    """Wait until condition() is true; fail the test if it never is."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
        await asyncio.sleep(0.005)


# --- One attempt --------------------------------------------------------------

def test_start_begins_polling_without_the_librarys_own_retries(start_harness):
    bot, starts = start_harness

    async def scenario():
        await bot.start()
        app = starts.attempts[0][0]
        assert bot._app is app
        assert app.running and app.updater.running
        assert app.polling_options == {"drop_pending_updates": True, "bootstrap_retries": 0}
        await bot.stop()
        assert not app.running and not app.updater.running

    asyncio.run(scenario())


@pytest.mark.parametrize("step", ["initialize", "start", "start_polling"])
def test_start_that_fails_raises_and_leaves_nothing_behind(start_harness, step):
    bot, starts = start_harness
    starts.plan.append({step: NetworkError("telegram unreachable")})

    with pytest.raises(NetworkError):
        asyncio.run(bot.start())

    app, request = starts.attempts[0]
    assert bot._app is None
    assert not app.running and not app.updater.running and not app.initialized
    assert request.closed


def test_start_cancelled_part_way_cleans_up_too(start_harness):
    bot, starts = start_harness
    starts.plan.append({"start_polling": asyncio.CancelledError()})

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await bot.start()

    asyncio.run(scenario())

    app, request = starts.attempts[0]
    assert bot._app is None
    assert not app.running and not app.updater.running and request.closed


def test_start_can_be_tried_again_after_a_failure(start_harness):
    bot, starts = start_harness
    starts.plan.append(_unreachable())

    async def scenario():
        with pytest.raises(NetworkError):
            await bot.start()
        await bot.start()
        started = bot._app
        await bot.stop()
        return started

    assert asyncio.run(scenario()) is starts.attempts[1][0]
    assert len(starts.attempts) == 2


def test_trouble_after_connecting_does_not_fail_the_start(start_harness, monkeypatch):
    bot, starts = start_harness

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bot.video_store, "get_channel_handles_set", broken)

    async def scenario():
        await bot.start()  # must not raise: the bot is connected
        assert bot._app is starts.attempts[0][0]
        assert bot._update_check_task is not None
        await bot.stop()

    asyncio.run(scenario())


# --- Keeping on trying ----------------------------------------------------------

def test_retry_interval_is_thirty_seconds():
    assert telegram_bot.START_RETRY_INTERVAL == 30


def test_connected_at_once_reports_true_and_does_not_retry(start_harness):
    bot, starts = start_harness

    async def scenario():
        assert await bot.start_and_keep_trying() is True
        assert bot._start_retry_task is None
        await asyncio.sleep(0.05)
        await bot.stop()

    asyncio.run(scenario())
    assert len(starts.attempts) == 1


@pytest.mark.parametrize("error", [
    NetworkError("telegram unreachable"),
    TimedOut(),
    RetryAfter(5),
    # What the library raises for a reply that is not JSON, such as the HTML
    # error page of a gateway that is down. Exactly this class, not a subclass.
    TelegramError("Invalid server response"),
])
def test_unreachable_telegram_reports_false_and_the_bot_connects_later(start_harness, error):
    bot, starts = start_harness
    starts.plan += [{"initialize": error}, _unreachable()]

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        assert bot._app is None
        await _until(lambda: bot._app is not None)
        started = bot._app
        await bot.stop()
        return started

    assert asyncio.run(scenario()) is starts.attempts[2][0]
    assert len(starts.attempts) == 3


@pytest.mark.parametrize("error", [InvalidToken("rejected"), BadRequest("bad request")])
def test_first_attempt_refused_by_telegram_raises_and_does_not_retry(start_harness, error):
    bot, starts = start_harness
    starts.plan.append({"initialize": error})

    with pytest.raises(type(error)):
        asyncio.run(bot.start_and_keep_trying())

    assert bot._start_retry_task is None
    assert len(starts.attempts) == 1


def test_retries_go_on_after_a_failure_that_is_not_a_network_failure(start_harness, caplog):
    bot, starts = start_harness
    rejected = InvalidToken(f"The token `{TOKEN}` was rejected by the server.")
    starts.plan += [_unreachable()] + [{"initialize": rejected} for _ in range(3)]

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        await _until(lambda: bot._app is not None)
        await bot.stop()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())

    assert len(starts.attempts) == 5
    # The library puts the token in the text of this error; it must not reach the log.
    assert TOKEN not in caplog.text
    # Said once, by its class name, however many times it happens in a row.
    errors = _logged(caplog, logging.ERROR)
    assert len(errors) == 1 and "InvalidToken" in errors[0]


def test_retries_that_fail_the_same_way_add_nothing_to_the_log(start_harness, caplog):
    bot, starts = start_harness
    bot.config.telegram.api_url = "https://relay.example"
    starts.plan += [_unreachable() for _ in range(12)]

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        await _until(lambda: bot._app is not None)
        await bot.stop()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())

    assert len(starts.attempts) == 13
    lines = _logged(caplog)
    assert lines[:3] == [
        "Starting BrainRotGuard bot...",
        "Using custom Telegram API server: relay.example",
        "Cannot reach Telegram (telegram unreachable). Starting without the bot; trying again every 0.01 seconds.",
    ]
    # Twelve failed attempts later, the next thing said is that it worked.
    assert lines[3] == "BrainRotGuard bot started"
    assert "BrainRotGuard bot connected after 13 attempts" in lines


def test_trouble_after_connecting_in_the_background_does_not_start_a_second_bot(start_harness, monkeypatch):
    bot, starts = start_harness
    starts.plan.append(_unreachable())

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bot.video_store, "get_channel_handles_set", broken)

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        await _until(lambda: bot._app is not None)
        await asyncio.sleep(0.1)  # time for ten more attempts, were any made
        running = [app for app, _ in starts.attempts if app.running]
        await bot.stop()
        return running

    running = asyncio.run(scenario())
    assert len(starts.attempts) == 2
    assert running == [starts.attempts[1][0]]
    assert not any(app.running or app.updater.running for app, _ in starts.attempts)


def test_stop_while_still_retrying_cancels_the_retries(start_harness):
    bot, starts = start_harness
    starts.plan += [_unreachable() for _ in range(1000)]

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        task = bot._start_retry_task
        await asyncio.sleep(0.03)
        await bot.stop()
        made = len(starts.attempts)
        await asyncio.sleep(0.05)
        return task, made

    task, made = asyncio.run(scenario())
    assert task.done()
    assert bot._start_retry_task is None and bot._app is None
    assert len(starts.attempts) == made


# --- The whole app --------------------------------------------------------------

# web/app.py registers its start-up hook in a way newer FastAPI versions warn
# about when the module is first imported. That is not what these tests are for.
_quiet_import = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _app_with(bot, monkeypatch):
    """The main program, set up with this bot, and a web server that only records being run."""
    import main

    served = []

    class _FakeServer:
        def __init__(self, config):
            pass

        async def serve(self):
            served.append(True)

    monkeypatch.setattr(main.uvicorn, "Server", _FakeServer)
    program = main.BrainRotGuard(Config())

    async def setup():
        program.video_store, program.bot = bot.video_store, bot

    monkeypatch.setattr(program, "setup", setup)
    return program, served


@_quiet_import
def test_web_app_is_served_while_telegram_is_unreachable(start_harness, monkeypatch):
    bot, starts = start_harness
    starts.plan += [_unreachable() for _ in range(1000)]
    program, served = _app_with(bot, monkeypatch)

    async def scenario():
        await program.run()
        assert bot._start_retry_task is not None
        await program.stop()
        assert bot._start_retry_task is None

    asyncio.run(scenario())
    assert served == [True]


@_quiet_import
def test_rejected_token_still_stops_the_app_before_the_web_server(start_harness, monkeypatch):
    bot, starts = start_harness
    starts.plan.append({"initialize": InvalidToken("rejected")})
    program, served = _app_with(bot, monkeypatch)

    with pytest.raises(InvalidToken):
        asyncio.run(program.run())

    assert served == []


@_quiet_import
def test_web_app_hands_a_request_to_the_delivery_loop_and_sends_nothing_itself(tmp_path, monkeypatch):
    import main
    from fastapi import FastAPI

    web = FastAPI()  # setup() changes the web app, so not the one other tests share
    monkeypatch.setattr(main, "fastapi_app", web)
    program = main.BrainRotGuard(Config(
        database=DatabaseConfig(path=str(tmp_path / "videos.db")),
        telegram=TelegramConfig(bot_token=TOKEN, admin_chat_id="-100123456"),
    ))
    asyncio.run(program.setup())
    handed_over, sent = [], []

    async def send(*args, **kwargs):
        sent.append(args)

    monkeypatch.setattr(program.bot, "request_delivery", lambda *args: handed_over.append(args))
    monkeypatch.setattr(program.bot, "notify_new_request", send)

    video = {"video_id": "dQw4w9WgXcQ"}
    asyncio.run(web.state.notify_callback(video, "kid2"))
    program.video_store.close()

    assert handed_over == [(video, "kid2")]
    assert sent == []


# --- With the delivery loop ------------------------------------------------------

def test_start_starts_the_delivery_loop_and_stop_stops_it(start_harness):
    bot, _ = start_harness

    async def scenario():
        await bot.start()
        task = bot._delivery_task
        assert task is not None and not task.done()
        await bot.stop()
        assert task.done()
        assert bot._delivery_task is None

    asyncio.run(scenario())


def test_failed_start_does_not_start_the_delivery_loop(start_harness):
    bot, starts = start_harness
    starts.plan.append(_unreachable())

    with pytest.raises(NetworkError):
        asyncio.run(bot.start())

    assert bot._delivery_task is None


def test_delivery_loop_is_running_before_the_first_run_message_goes_out(start_harness):
    bot, starts = start_harness
    loop_running = []
    starts.on_send = lambda: loop_running.append(bot._delivery_task is not None)

    async def scenario():
        await bot.start()
        await bot.stop()

    asyncio.run(scenario())
    assert loop_running[:1] == [True]


def test_request_made_while_not_connected_gets_its_card_once_connected(start_harness):
    bot, starts = start_harness
    starts.plan.append(_unreachable())
    store = bot.video_store

    async def scenario():
        assert await bot.start_and_keep_trying() is False
        video = store.add_video("dQw4w9WgXcQ", "Test Video", "Test Channel")
        bot.request_delivery(video, "default")  # the web app's call: nothing is listening yet
        await _until(lambda: store.get_undelivered_requests() == [])
        await bot.stop()

    asyncio.run(scenario())
    sent = starts.attempts[1][0].bot.sent
    assert len([m for m in sent if "Test Video" in m.get("text", "")]) == 1
