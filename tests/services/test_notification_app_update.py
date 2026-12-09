"""app_update_required notice (finding h): plain copy, no dashes, always on."""

import re

import pytest

from app.integrations.email.renderer import render_email
from app.services.notification_service import (
    EVENT_CATEGORY,
    NotificationCategory,
    NotificationEvent,
    _email_subject,
    _push_copy,
    _ResolvedPrefs,
    build_app_update_context,
)

DASH = re.compile("[-–—]")  # no hyphens or dashes of any kind in the copy

FIRST = build_app_update_context(date_text="14 January 2027", reminder=False)
REMINDER = build_app_update_context(date_text="14 January 2027", reminder=True)


def test_first_notice_copy():
    copy = _push_copy(NotificationEvent.app_update_required, FIRST)
    assert copy.title == "Update Timpbills before 14 January 2027"
    assert copy.body == (
        "A required update is coming on 14 January 2027. Update Timpbills from the "
        "store now. After that day, money actions will pause until you update. "
        "Your money is safe."
    )
    assert _email_subject(NotificationEvent.app_update_required, FIRST) == (
        "Please update Timpbills before 14 January 2027"
    )


def test_reminder_copy():
    copy = _push_copy(NotificationEvent.app_update_required, REMINDER)
    assert copy.title == "Reminder: update Timpbills by 14 January 2027"
    assert copy.body == (
        "A required update is coming on 14 January 2027. Update Timpbills from the "
        "store now so your money actions do not pause. Your money is safe."
    )
    assert _email_subject(NotificationEvent.app_update_required, REMINDER) == (
        "Reminder: please update Timpbills before 14 January 2027"
    )


@pytest.mark.parametrize("ctx", [FIRST, REMINDER])
def test_no_dashes_and_email_says_what_the_push_says(ctx):
    copy = _push_copy(NotificationEvent.app_update_required, ctx)
    subject = _email_subject(NotificationEvent.app_update_required, ctx)
    html, text = render_email("app_update_required", ctx)
    for part in (copy.title, copy.body, subject, text):
        assert not DASH.search(part.replace("14 January 2027", "")), part
    assert not DASH.search(re.sub(r"<[^>]+>|style=\"[^\"]*\"", "", html)), "html copy has a dash"
    assert copy.body in text
    assert "14 January 2027" in html


def test_always_on_security_category():
    assert EVENT_CATEGORY[NotificationEvent.app_update_required] is NotificationCategory.security
    off = _ResolvedPrefs(
        transaction_alerts=False,
        referral_updates=False,
        promotions=False,
        email_notifications=False,
    )
    assert off.push_allowed(NotificationCategory.security) is True
