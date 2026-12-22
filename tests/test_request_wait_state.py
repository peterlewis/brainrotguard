"""Tests for what the waiting page tells a child about a pending request."""

from datetime import datetime, timedelta, timezone

from web.helpers import request_wait_state

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def _ago(seconds: int) -> str:
    """A database timestamp `seconds` before NOW (UTC, as SQLite's datetime('now') writes it)."""
    return (NOW - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def test_untold_request_is_sending_for_the_first_minute():
    assert request_wait_state({"requested_at": _ago(0), "notified_at": None}, now=NOW) == "sending"
    assert request_wait_state({"requested_at": _ago(59), "notified_at": None}, now=NOW) == "sending"


def test_untold_request_is_unreachable_from_one_minute():
    assert request_wait_state({"requested_at": _ago(60), "notified_at": None}, now=NOW) == "unreachable"
    assert request_wait_state({"requested_at": _ago(86400), "notified_at": None}, now=NOW) == "unreachable"


def test_told_request_is_waiting_for_the_first_five_minutes():
    assert request_wait_state({"requested_at": _ago(900), "notified_at": _ago(0)}, now=NOW) == "waiting"
    assert request_wait_state({"requested_at": _ago(900), "notified_at": _ago(299)}, now=NOW) == "waiting"


def test_told_request_has_no_answer_from_five_minutes():
    assert request_wait_state({"requested_at": _ago(900), "notified_at": _ago(300)}, now=NOW) == "no_answer"


def test_time_since_being_told_counts_not_time_since_asking():
    # Asked an hour ago during an outage, delivered a minute ago: still "waiting".
    assert request_wait_state({"requested_at": _ago(3600), "notified_at": _ago(60)}, now=NOW) == "waiting"


def test_unreadable_timestamp_counts_as_just_now():
    assert request_wait_state({"requested_at": "garbage", "notified_at": None}, now=NOW) == "sending"
    assert request_wait_state({"requested_at": None, "notified_at": None}, now=NOW) == "sending"
    assert request_wait_state({"requested_at": _ago(900), "notified_at": "garbage"}, now=NOW) == "waiting"


def test_row_without_the_delivery_columns_is_treated_as_untold():
    assert request_wait_state({"requested_at": _ago(5)}, now=NOW) == "sending"


def test_defaults_to_the_current_time():
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    assert request_wait_state({"requested_at": stamp, "notified_at": None}) == "sending"
    assert request_wait_state({"requested_at": stamp, "notified_at": stamp}) == "waiting"
