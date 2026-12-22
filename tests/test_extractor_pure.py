"""Tests for pure (no-network) functions in youtube/extractor.py."""

import asyncio

import pytest

import youtube.extractor as yt
from youtube.extractor import (
    extract_video_id,
    format_duration,
    _safe_thumbnail,
    _is_short_url,
    THUMB_ALLOWED_HOSTS,
)


class TestExtractVideoId:
    @pytest.mark.parametrize("input_val, expected", [
        # Standard URLs
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("http://youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        # Shorts URL
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        # Plain video ID
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        # With extra params
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=120", "dQw4w9WgXcQ"),
        # With whitespace
        ("  dQw4w9WgXcQ  ", "dQw4w9WgXcQ"),
    ])
    def test_valid_extraction(self, input_val, expected):
        assert extract_video_id(input_val) == expected

    @pytest.mark.parametrize("input_val", [
        "",
        "not a video!",
        "https://example.com/watch?v=abc",
        "12345",  # Too short
        "dQw4w9WgXcQ_extra",  # Too long
    ])
    def test_invalid_returns_none(self, input_val):
        assert extract_video_id(input_val) is None


class TestFormatDuration:
    @pytest.mark.parametrize("seconds, expected", [
        (0, "?"),
        (None, "?"),
        (60, "1:00"),
        (323, "5:23"),
        (3735, "1:02:15"),
        (5, "0:05"),
        (3600, "1:00:00"),
        (7261, "2:01:01"),
    ])
    def test_format(self, seconds, expected):
        assert format_duration(seconds) == expected


class TestSafeThumbnail:
    def test_allowed_host_passes(self):
        url = "https://i.ytimg.com/vi/abc/hqdefault.jpg"
        assert _safe_thumbnail(url, "dQw4w9WgXcQ") == url

    def test_all_allowed_hosts(self):
        for host in THUMB_ALLOWED_HOSTS:
            url = f"https://{host}/vi/abc/default.jpg"
            assert _safe_thumbnail(url, "dQw4w9WgXcQ") == url

    def test_disallowed_host_falls_back(self):
        url = "https://evil.com/thumb.jpg"
        result = _safe_thumbnail(url, "dQw4w9WgXcQ")
        assert result == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"

    def test_http_scheme_falls_back(self):
        url = "http://i.ytimg.com/vi/abc/default.jpg"
        result = _safe_thumbnail(url, "dQw4w9WgXcQ")
        assert result == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"

    def test_none_url_falls_back(self):
        result = _safe_thumbnail(None, "dQw4w9WgXcQ")
        assert result == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"

    def test_empty_url_falls_back(self):
        result = _safe_thumbnail("", "dQw4w9WgXcQ")
        assert result == "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"

    def test_invalid_video_id_returns_empty(self):
        assert _safe_thumbnail("", "") == ""
        assert _safe_thumbnail(None, "invalid!!!") == ""


class TestIsShortUrl:
    def test_shorts_url(self):
        assert _is_short_url("https://www.youtube.com/shorts/dQw4w9WgXcQ") is True

    def test_regular_url(self):
        assert _is_short_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is False

    def test_none(self):
        assert _is_short_url(None) is False

    def test_empty(self):
        assert _is_short_url("") is False


class TestMetadataDetails:
    """What a video's lookup says beyond its title, channel and length."""

    @pytest.fixture
    def lookup(self, monkeypatch):
        """Look a video up, with YouTube's answer given as keywords."""
        def _lookup(**info):
            class FakeYoutubeDL:
                def __init__(self, opts):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def extract_info(self, url, download=False):
                    return {"id": "dQw4w9WgXcQ", "title": "Test Video", "channel": "Test Channel", **info}

            monkeypatch.setattr(yt.yt_dlp, "YoutubeDL", FakeYoutubeDL)
            return asyncio.run(yt.extract_metadata("dQw4w9WgXcQ"))
        return _lookup

    def test_metadata_includes_the_details_for_the_card(self, lookup):
        meta = lookup(description="Line one", upload_date="20140605", age_limit=18, live_status="not_live")
        assert meta["description"] == "Line one"
        assert meta["published_on"] == "2014-06-05"
        assert meta["age_limit"] == 18
        assert meta["live_status"] == "not_live"

    def test_long_description_is_cut_to_2000_characters(self, lookup):
        meta = lookup(description="x" * 5000)
        assert len(meta["description"]) == 2000

    @pytest.mark.parametrize("upload_date", [None, "", "2014", "not a date"])
    def test_missing_or_odd_details_come_back_empty(self, lookup, upload_date):
        meta = lookup(upload_date=upload_date)
        assert meta["title"] == "Test Video"
        assert [meta[k] for k in ("description", "published_on", "age_limit", "live_status")] == [None] * 4

    def test_empty_description_comes_back_as_none(self, lookup):
        assert lookup(description="")["description"] is None

    def test_details_of_the_wrong_type_come_back_empty(self, lookup):
        meta = lookup(description=["a"], upload_date=20140605.5, age_limit="18+", live_status={"a": 1})
        assert meta["title"] == "Test Video"
        assert [meta[k] for k in ("description", "published_on", "age_limit", "live_status")] == [None] * 4

    def test_description_with_half_an_emoji_can_be_saved(self, lookup):
        # SQLite refuses text that holds half of a surrogate pair.
        assert lookup(description="Hi \ud83d there")["description"] == "Hi ? there"
