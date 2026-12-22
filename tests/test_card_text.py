"""Tests for the approval card's text: YouTube's words shown literally, and what each card says."""

import time

import pytest

from bot.helpers import _channel_link, _description_excerpt, _literal, _unlinked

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
