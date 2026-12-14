"""Copy, destination and schedule rules for broadcasts (spec C11, section 7)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.services import broadcast_rules as rules

NOW = datetime(2026, 12, 14, 11, 0, tzinfo=UTC)  # 12:00 in Lagos


def test_clean_copy_trims_and_keeps_newlines_in_the_message():
    assert rules.clean_copy("  New cards  ", " Line one\nLine two ") == (
        "New cards",
        "Line one\nLine two",
    )


@pytest.mark.parametrize(
    "title,body,field",
    [
        ("", "hello", "title"),
        ("x" * 66, "hello", "title"),
        ("Hi", "   ", "body"),
        ("Hi", "x" * 241, "body"),
        ("Cards — now", "hello", "title"),
        ("Hi", "8am – 8pm", "body"),
        ("Hi", "Mail help@timpbills.com today", "body"),
        ("Hi", "Call 0803 123 4567 now", "body"),
        ("Hi", "Call +234-803-123-4567 now", "body"),
        ("Hi", "Acct 0123456789", "body"),
        ("Two\nlines", "hello", "title"),
        ("Hi", "bad ‮ direction", "body"),
    ],
)
def test_clean_copy_rejects(title, body, field):
    with pytest.raises(rules.BroadcastError) as exc:
        rules.clean_copy(title, body)
    assert exc.value.code == "BROADCAST_COPY_INVALID"
    assert exc.value.status == 422
    assert exc.value.details == {"field": field}


def test_clean_copy_allows_money_amounts_and_emoji():
    title, body = rules.clean_copy(
        "Win ₦1,000,000 \U0001f389", "Pay 3 bills, get 2% back-up to ₦500."
    )
    assert title.startswith("Win")
    assert body.endswith("₦500.")


def test_clean_destination():
    assert rules.clean_destination(None) is None
    assert rules.clean_destination("") is None
    assert rules.clean_destination("cards") == "cards"
    with pytest.raises(rules.BroadcastError) as exc:
        rules.clean_destination("https://evil.example")
    assert exc.value.code == "BROADCAST_DESTINATION_INVALID"


@pytest.mark.parametrize(
    "hour_utc,inside",
    [(6, False), (7, True), (12, True), (18, True), (19, False), (23, False)],
)
def test_promotion_window_is_8am_to_8pm_lagos(hour_utc, inside):
    assert rules.in_promotion_window(NOW.replace(hour=hour_utc, minute=0)) is inside


def test_clean_schedule():
    later = NOW + timedelta(hours=2)
    assert rules.clean_schedule(None, "promotion", NOW) is None
    assert rules.clean_schedule(later, "promotion", NOW) == later
    for bad in (
        later.replace(tzinfo=None),
        NOW - timedelta(minutes=6),
        NOW + timedelta(days=91),
    ):
        with pytest.raises(rules.BroadcastError) as exc:
            rules.clean_schedule(bad, "announcement", NOW)
        assert exc.value.code == "BROADCAST_SCHEDULE_INVALID"
    night = NOW.replace(hour=22)
    assert rules.clean_schedule(night, "announcement", NOW) == night
    with pytest.raises(rules.BroadcastError) as exc:
        rules.clean_schedule(night, "promotion", NOW)
    assert exc.value.code == "BROADCAST_OUTSIDE_HOURS"
