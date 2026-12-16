"""The free lock on a savings pocket (approved 2026-12-15): pure rules, no I/O.

A pocket may carry a display only ``target_date`` and, separately, an opt in
``lock_until``. A lock costs nothing: no fee, no penalty, no share of the saved
money. It only stops the money moving back to the balance until a day the
customer chose, unless they break it, which takes a 48 hour cooling period
that they can cancel.

All days are Africa/Lagos calendar days. The lock ends at the start of
``lock_until`` (00:00 Lagos), so on that day the money can be moved back.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

LAGOS = ZoneInfo("Africa/Lagos")

LOCK_MIN_DAYS = 7  # a lock must run at least a week
LOCK_MAX_MONTHS = 24  # and at most two years
LOCK_COOLING = timedelta(hours=48)
BREAK_COOLDOWN = timedelta(hours=24)  # after a cancelled break, before the next request
READY_PUSH_STALE = timedelta(hours=24)  # an older "ready" moment is marked, never pushed
TARGET_DATE_MAX_YEARS = 10

_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class LockState(StrEnum):
    none = "none"  # no lock, or it is over (date reached, or a break finished)
    locked = "locked"  # money cannot move back
    breaking = "breaking"  # still locked, with a break cooling down


def today_lagos(now: datetime) -> date:
    return aware(now).astimezone(LAGOS).date()


def aware(value: datetime) -> datetime:
    """SQLite hands back naive datetimes (UTC); Postgres hands back aware ones."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def lock_end_instant(until: date) -> datetime:
    """The moment the lock on ``until`` ends: 00:00 that day in Lagos, in UTC
    (stored times are always UTC: SQLite would keep a zone's wall clock)."""
    return datetime.combine(until, time.min, tzinfo=LAGOS).astimezone(UTC)


def lock_state(until: date | None, break_effective_at: datetime | None, now: datetime) -> LockState:
    if until is None or today_lagos(now) >= until:
        return LockState.none
    if break_effective_at is not None:
        return LockState.none if aware(now) >= aware(break_effective_at) else LockState.breaking
    return LockState.locked


def add_months(day: date, months: int) -> date:
    index = day.month - 1 + months
    year, month = day.year + index // 12, index % 12 + 1
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(day.day, last))


def parse_day(raw: Any) -> date | None:
    """A strict ``YYYY-MM-DD`` (a ``date`` object is accepted too); ``None`` if
    it is anything else, so the caller can answer with its own error code."""
    if isinstance(raw, datetime):
        return None
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str) or not _ISO_DAY.match(raw.strip()):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def break_ready_at(now: datetime, until: date) -> datetime:
    """48 hours from now, but never later than the lock's own end."""
    return min(aware(now) + LOCK_COOLING, lock_end_instant(until))


def format_day(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def format_moment(moment: datetime) -> str:
    local = aware(moment).astimezone(LAGOS)
    hour = local.hour % 12 or 12
    return f"{local.day} {local:%B %Y} at {hour}:{local:%M} {'am' if local.hour < 12 else 'pm'}"
