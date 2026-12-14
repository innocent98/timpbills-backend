"""What a broadcast may say, where it may point and when it may go out."""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

TYPES = ("announcement", "promotion")
TITLE_MAX = 65
BODY_MAX = 240
REASON_MIN = 3

LAGOS = ZoneInfo("Africa/Lagos")
PROMO_START_HOUR = 8
PROMO_END_HOUR = 20
PROMOTIONS_PER_WEEK = 2
SCHEDULE_MAX_DAYS = 90
_PAST_SLACK = timedelta(minutes=5)

# The app maps these codes to screens and ignores one it does not know.
DESTINATIONS: dict[str, str] = {
    "home": "Home",
    "add_money": "Add money",
    "send_money": "Send money",
    "airtime": "Airtime",
    "data": "Data",
    "electricity": "Electricity",
    "cable": "Cable TV",
    "gift_cards": "Gift cards",
    "betting": "Betting",
    "epin": "Recharge card pins",
    "savings_pockets": "Savings pockets",
    "cards": "Virtual cards",
    "earn": "Earn",
    "account_limits": "Account limits",
    "verification": "Identity verification",
    "notification_settings": "Notification settings",
}

# Long dashes and the minus sign (house style for anything a customer reads).
_LONG_DASHES = re.compile("[\u2012-\u2015\u2212\u2e3a\u2e3b]")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
# Ten or more digits, allowing single spaces or hyphens between them: phone,
# account, BVN and card numbers. Money amounts use commas and do not match.
_LONG_NUMBER = re.compile(r"(?:\d[ -]?){9}\d")
# Control characters (a newline is allowed in the message) and the bidi
# overrides that can make text read as something else.
_HIDDEN = re.compile("[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class BroadcastError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _clean_text(value: str, *, field: str, label: str, limit: int, one_line: bool) -> str:
    text = (value or "").strip()

    def bad(message: str) -> BroadcastError:
        return BroadcastError("BROADCAST_COPY_INVALID", 422, message, {"field": field})

    if not text:
        raise bad(f"Enter the {label}.")
    if len(text) > limit:
        raise bad(f"The {label} is longer than {limit} characters.")
    if _HIDDEN.search(text) or (one_line and "\n" in text):
        raise bad(f"The {label} has a line break or a hidden character in it.")
    if _LONG_DASHES.search(text):
        raise bad(f"Do not use long dashes in the {label}. Use a comma, a full stop or 'to'.")
    if _EMAIL.search(text) or _LONG_NUMBER.search(text):
        raise bad(
            f"Remove the email address or number from the {label}. "
            "Broadcasts must not carry personal details."
        )
    return text


def clean_copy(title: str, body: str) -> tuple[str, str]:
    return (
        _clean_text(title, field="title", label="title", limit=TITLE_MAX, one_line=True),
        _clean_text(body, field="body", label="message", limit=BODY_MAX, one_line=False),
    )


def clean_destination(value: str | None) -> str | None:
    if not value:
        return None
    if value not in DESTINATIONS:
        raise BroadcastError(
            "BROADCAST_DESTINATION_INVALID", 422, "That screen cannot be opened from a broadcast."
        )
    return value


def in_promotion_window(now: datetime) -> bool:
    return PROMO_START_HOUR <= now.astimezone(LAGOS).hour < PROMO_END_HOUR


def clean_schedule(value: datetime | None, type_: str, now: datetime) -> datetime | None:
    """The send time in UTC, or None for "as soon as it is approved"."""
    if value is None:
        return None

    def bad(message: str) -> BroadcastError:
        return BroadcastError("BROADCAST_SCHEDULE_INVALID", 422, message)

    if value.tzinfo is None:
        raise bad("The send time needs a time zone.")
    value = value.astimezone(UTC)
    if value < now - _PAST_SLACK:
        raise bad("The send time is in the past.")
    if value > now + timedelta(days=SCHEDULE_MAX_DAYS):
        raise bad(f"Schedule within {SCHEDULE_MAX_DAYS} days.")
    if type_ == "promotion" and not in_promotion_window(value):
        raise BroadcastError(
            "BROADCAST_OUTSIDE_HOURS",
            422,
            "Promotions only go out between 8am and 8pm Lagos time.",
        )
    return value
