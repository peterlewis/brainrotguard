"""Tests for the approval card's text: YouTube's words shown literally, and what each card says."""

import asyncio
import re
import time

import pytest
from telegram.error import BadRequest

from bot.helpers import _channel_link, _description_excerpt, _literal, _unlinked
from bot.telegram_bot import BrainRotGuardBot
from config import AppConfig, Config, TelegramConfig
from data.video_store import VideoStore

Z = "\u200b"  # a zero-width space


def _units(text: str) -> int:
    """Length in UTF-16 units, which is how Telegram counts."""
    return len(text.encode("utf-16-le")) // 2


class TestUnlinked:
    @pytest.mark.parametrize("text, expected", [
        ("Visit example.com", f"Visit example.{Z}com"),
        ("@someone #shorts /start", f"@{Z}someone #{Z}shorts /{Z}start"),
        ("Part 1. The end.", "Part 1. The end."),
        ("#\ufe0f\u20e3 one", "#\ufe0f\u20e3 one"),  # a keycap emoji, not a tag
    ])
    def test_unlinked(self, text, expected):
        assert _unlinked(text) == expected


class TestLiteral:
    def test_literal_escapes_formatting(self):
        assert _literal("[Free](x) **B** Song (Official)") == r"\[Free\]\(x\) \*\*B\*\* Song \(Official\)"

    def test_literal_breaks_links_before_escaping(self):
        assert _literal("example.com") == f"example\\.{Z}com"


class TestChannelLink:
    def test_channel_link(self):
        assert _channel_link("A]b", "UC123") == r"[A\]b](https://www.youtube.com/channel/UC123)"
        assert _channel_link("Example Games") == (
            "[Example Games](https://www.youtube.com/results?search_query=Example%20Games)")

    def test_address_cannot_end_the_link_early(self):
        assert _channel_link("A", "UC1)x") == r"[A](https://www.youtube.com/channel/UC1\)x)"


class TestDescriptionExcerpt:
    @pytest.mark.parametrize("description, expected", [
        ("Subscribe: https://a.b/c\n\nMore at www.x.com and bit.ly/abc now", "Subscribe: More at and now"),
        ("https://a.b/c\nwww.x.com", ""),
        ("See HTTPS://Example.com/Path and Bit.ly/abc now", "See and now"),
        ("I rate this 9.5/10, from $4.99/month", "I rate this 9.5/10, from $4.99/month"),  # not links
        ("👉 👉", ""),
        ("", ""),
        (None, ""),
    ])
    def test_description_excerpt(self, description, expected):
        assert _description_excerpt(description) == expected

    def test_long_description_is_cut_between_words(self):
        excerpt = _description_excerpt("word " * 100)
        assert excerpt.endswith("word…")
        assert len(excerpt) <= 300

    def test_word_that_ends_right_at_the_cut_is_kept(self):
        assert _description_excerpt("abcd efgh ijkl", limit=10) == "abcd efgh…"

    def test_long_description_is_measured_the_way_telegram_does(self):
        excerpt = _description_excerpt("a" + "😀" * 200)
        assert _units(excerpt) <= 300

    @pytest.mark.parametrize("description", ["Intro " + "/" * 400, "#tag " * 100, "Intro " + "a." * 400])
    def test_spaces_added_to_stop_links_count_towards_the_limit(self, description):
        # Telegram counts the zero-width spaces that _unlinked puts in.
        excerpt = _description_excerpt(description)
        assert excerpt.endswith("…")
        assert _units(_unlinked(excerpt)) <= 300

    def test_description_of_exactly_the_limit_is_not_cut(self):
        assert _description_excerpt("a" * 300) == "a" * 300

    def test_text_without_spaces_is_not_cut_down_to_its_first_word(self):
        # Japanese and Chinese hardly use spaces, so the last one can be near the start.
        excerpt = _description_excerpt("公式 " + "動" * 400)
        assert _units(excerpt) == 300

    def test_nothing_is_shown_when_the_part_that_fits_has_no_words(self):
        assert _description_excerpt("👉 " * 150 + "hello") == ""

    def test_a_long_run_of_dots_and_dashes_is_handled_quickly(self):
        started = time.monotonic()
        _description_excerpt("a-" * 1000)
        _description_excerpt("a." * 1000)
        assert time.monotonic() - started < 1


# --- The cards ----------------------------------------------------------------

VIDEO_ID = "dQw4w9WgXcQ"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
SEARCH_URL = "https://www.youtube.com/results?search_query="
FORMATTED_TITLE = "[Free](https://e.com) **B**"


class _FakeTelegram:
    """Stands in for the Telegram client. `fail` lists exceptions to raise, one per send."""

    def __init__(self):
        self.sent: list[dict] = []
        self.fail: list[Exception] = []

    async def send_message(self, **kwargs):
        if self.fail:
            raise self.fail.pop(0)
        self.sent.append(kwargs)

    async def send_photo(self, **kwargs):
        await self.send_message(**kwargs)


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


class _FakeQuery:
    """Stands in for a press of one of the card's buttons."""

    def __init__(self):
        self.edits: list[dict] = []

    async def answer(self, text: str = ""):
        pass

    async def edit_message_caption(self, **kwargs):
        self.edits.append(kwargs)


@pytest.fixture
def harness(tmp_path):
    store = VideoStore(str(tmp_path / "videos.db"))
    store.create_profile("default", "Sam")
    bot = BrainRotGuardBot(
        bot_token="token",
        admin_chat_id="-100123456",
        video_store=store,
        config=Config(app=AppConfig(locale="en"), telegram=TelegramConfig()),
    )
    telegram = _FakeTelegram()
    bot._app = type("FakeApp", (), {"bot": telegram})()
    yield bot, store, telegram
    store.close()


def _send(harness, title="Test Video", channel="Test Channel", **details) -> str:
    """Ask for a video as the first child and return the text of the card that goes out."""
    bot, store, telegram = harness
    video = store.add_video(VIDEO_ID, title, channel, **details)
    assert asyncio.run(bot.notify_new_request(video)) is True
    return telegram.sent[-1]["text"]


def _approve_for_another_child(store, title="Test Video"):
    store.create_profile("other", "Alex")
    store.add_video(VIDEO_ID, title, "Test Channel", profile_id="other")
    store.update_status(VIDEO_ID, "approved", profile_id="other")


def _decide(bot, action: str) -> str:
    """Press a button on the first child's card and return the text the card then has."""
    query = _FakeQuery()
    if action == "autoapprove":
        asyncio.run(bot._cb_auto_approve(query, "default", VIDEO_ID))
    else:
        asyncio.run(bot._cb_video_action(query, action, "default", VIDEO_ID))
    assert query.edits[0]["parse_mode"] == "MarkdownV2"
    return query.edits[0]["caption"]


def _shown(markdown: str) -> str:
    """What a reader sees of a MarkdownV2 text: no formatting marks and no link addresses."""
    without_addresses = re.sub(r"(?<!\\)\]\((?:\\.|[^)\\])*\)", "", markdown)
    return re.sub(r"\\(.)|\*\*>|\|\||[*_\[]", lambda m: m.group(1) or "", without_addresses)


class TestRequestCard:
    def test_card_with_every_detail(self, harness):
        bot, store, telegram = harness
        store.create_profile("other", "Alex")

        _send(harness, "Example trailer", "Example Games", duration=142, description="The start of it.",
              published_on="2014-06-05", age_limit=18, live_status="not_live")

        assert telegram.sent[0]["parse_mode"] == "MarkdownV2"
        assert telegram.sent[0]["text"] == (
            "*New Video Request from Sam*\n\n"
            "🔞 Age\\-restricted on YouTube\n\n"
            "*Title:* Example trailer\n"
            "*Channel:* [Example Games](https://www.youtube.com/results?search_query=Example%20Games)\n"
            "*Duration:* 2:22\n"
            "*Published:* 5 June 2014\n"
            "**>The start of it\\.||\n"
            "[Watch on YouTube](https://www.youtube.com/watch?v=dQw4w9WgXcQ)"
        )

    def test_card_for_a_request_without_details_has_the_old_lines(self, harness):
        assert _send(harness) == (
            "*New Video Request*\n\n"
            "*Title:* Test Video\n"
            "*Channel:* [Test Channel](https://www.youtube.com/results?search_query=Test%20Channel)\n"
            "*Duration:* ?\n"
            "[Watch on YouTube](https://www.youtube.com/watch?v=dQw4w9WgXcQ)"
        )

    def test_live_stream(self, harness):
        lines = _send(harness, live_status="is_live").split("\n")
        assert "🔴 Live now" in lines
        assert "*Duration:* Live" in lines

    def test_video_that_has_not_started(self, harness):
        text = _send(harness, live_status="is_upcoming", published_on="2014-06-05")
        assert "🕒 Not started yet" in text.split("\n")
        assert "Duration" not in text
        assert "Published" not in text

    def test_video_that_has_not_started_keeps_a_known_duration(self, harness):
        lines = _send(harness, live_status="is_upcoming", duration=142).split("\n")
        assert "*Duration:* 2:22" in lines

    @pytest.mark.parametrize("age_limit", [17, 0, None])
    def test_no_age_warning_below_18(self, harness, age_limit):
        assert "🔞" not in _send(harness, age_limit=age_limit)

    def test_two_warnings_are_on_consecutive_lines_with_age_first(self, harness):
        text = _send(harness, age_limit=18, live_status="is_live")
        assert "\n\n🔞 Age\\-restricted on YouTube\n🔴 Live now\n\n*Title:*" in text

    def test_description_of_only_links_gives_no_quote(self, harness):
        text = _send(harness, description="https://a.b/c\nwww.x.com")
        assert ">" not in text
        assert "||" not in text

    def test_note_about_another_child_stays_last(self, harness):
        _, store, _ = harness
        _approve_for_another_child(store)
        text = _send(harness, description="The start of it.")
        assert text.split("\n")[-1] == "_Already approved for Alex_"

    def test_profile_names_are_escaped(self, harness):
        _, store, _ = harness
        store.create_profile("other", "Alex")
        store.update_profile("default", display_name="Sam_[x](y)*")
        assert _send(harness).split("\n")[0] == r"*New Video Request from Sam\_\[x\]\(y\)\**"

    def test_profile_names_make_no_links_or_formatting(self, harness):
        _, store, telegram = harness
        _approve_for_another_child(store)
        store.update_profile("default", display_name="sam.me")
        store.update_profile("other", display_name="@Kim_2")
        lines = _send(harness).split("\n")
        assert lines[0] == f"*New Video Request from sam\\.{Z}me*"
        assert lines[-1] == f"_Already approved for @{Z}Kim\\_2_"

    def test_card_sent_again_is_the_same(self, harness):
        bot, store, telegram = harness
        first = _send(harness, duration=142, description="The start of it.", published_on="2014-06-05",
                      age_limit=18, live_status="is_live")
        asyncio.run(bot._cb_resend(_FakeQuery(), "default", VIDEO_ID))
        assert len(telegram.sent) == 2
        assert telegram.sent[1]["text"] == first

    def test_card_with_a_thumbnail_carries_the_same_text(self, harness, monkeypatch):
        bot, store, telegram = harness
        monkeypatch.setattr("bot.approval.aiohttp.ClientSession", _FakeThumbnailFetch)
        video = store.add_video(VIDEO_ID, "Test Video", "Test Channel", age_limit=18,
                                thumbnail_url=f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg")
        asyncio.run(bot.notify_new_request(video))
        assert telegram.sent[0]["parse_mode"] == "MarkdownV2"
        assert "🔞 Age\\-restricted on YouTube" in telegram.sent[0]["caption"]

    @pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
    @pytest.mark.parametrize("description", ["Some words " * 72 + "the end.", "Intro " + "/" * 794])
    def test_crowded_card_fits_a_photo_caption(self, harness, live_status, description):
        _, store, _ = harness
        _approve_for_another_child(store)
        text = _send(harness, "😀" * 100, "Channel name " * 7 + "Games", is_short=True, duration=36000,
                     description=description, published_on="2014-09-25", age_limit=18,
                     live_status=live_status)
        shown = _shown(text)
        assert "[SHORT]" in shown and "Already approved for Alex" in shown and "…" in shown
        assert _units(shown) <= 1024


class TestTextFromYouTubeOnTheCards:
    """Formatting and links in a title must have no effect on any form of the card."""

    def test_request_card(self, harness):
        text = _send(harness, FORMATTED_TITLE)
        assert _literal(FORMATTED_TITLE) in text
        assert "](https://e.com)" not in text

    @pytest.mark.parametrize("action", ["approve_fun", "deny", "autoapprove"])
    def test_decided_card(self, harness, action):
        bot, store, _ = harness
        if action == "autoapprove":
            _approve_for_another_child(store)
        store.add_video(VIDEO_ID, FORMATTED_TITLE, "A]b @c", channel_id="UC123")
        text = _decide(bot, action)
        assert _literal(FORMATTED_TITLE) in text
        assert "](https://e.com)" not in text
        assert f"[A\\]b @{Z}c](https://www.youtube.com/channel/UC123)" in text

    def test_plain_text_card(self, harness):
        bot, store, telegram = harness
        _approve_for_another_child(store)
        telegram.fail = [BadRequest("can't parse entities")]
        text = _send(harness, FORMATTED_TITLE, "Games @c", duration=142, description="See e.com now.",
                     published_on="2014-06-05", age_limit=18)
        assert "parse_mode" not in telegram.sent[0]
        assert text == (
            "New Video Request from Sam\n\n"
            "🔞 Age-restricted on YouTube\n\n"
            f"Title: [Free](https:/{Z}/{Z}e.{Z}com) **B**\n"
            f"Channel: Games @{Z}c\n"
            "Duration: 2:22\n"
            "Published: 5 June 2014\n"
            f"See e.{Z}com now.\n"
            f"Watch on YouTube: {WATCH_URL}\n"
            "Already approved for Alex"
        )


class TestDecidedCard:
    """After a decision the card keeps the short form it has always had."""

    @pytest.mark.parametrize("action, heading", [
        ("approve_fun", "*APPROVED \\(Entertainment\\)*"),
        ("deny", "*DENIED*"),
    ])
    def test_lines_after_a_decision(self, harness, action, heading):
        bot, store, _ = harness
        store.add_video(VIDEO_ID, "Test Video", "Test Channel", duration=142, description="The start of it.",
                        published_on="2014-06-05", age_limit=18, live_status="not_live")
        assert _decide(bot, action) == (
            f"{heading}\n\n"
            "*Title:* Test Video\n"
            f"*Channel:* [Test Channel]({SEARCH_URL}Test%20Channel)\n"
            "*Duration:* 2:22\n"
            f"[Watch on YouTube]({WATCH_URL})"
        )

    def test_auto_approved_card_has_no_duration(self, harness):
        bot, store, _ = harness
        _approve_for_another_child(store)
        store.add_video(VIDEO_ID, "Test Video", "Test Channel", duration=142)
        assert _decide(bot, "autoapprove") == (
            "*AUTO\\-APPROVED \\(Entertainment\\)*\n\n"
            "*Title:* Test Video\n"
            f"*Channel:* [Test Channel]({SEARCH_URL}Test%20Channel)\n"
            f"[Watch on YouTube]({WATCH_URL})"
        )
