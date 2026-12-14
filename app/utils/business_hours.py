"""Business hours: Monday to Friday, 09:00 to 17:00 Africa/Lagos, no holidays.

Pure (standard library only): the transfer report SLA and the migration that
backfills it both use it.
"""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

_LAGOS = ZoneInfo("Africa/Lagos")
_OPENS = time(9)
_CLOSES = time(17)


def add_business_hours(start: datetime, hours: int) -> datetime:
    """The UTC moment ``hours`` business hours after ``start`` (naive = UTC)."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    at = start.astimezone(_LAGOS)
    left = timedelta(hours=hours)
    while True:
        opens = datetime.combine(at.date(), _OPENS, _LAGOS)
        closes = datetime.combine(at.date(), _CLOSES, _LAGOS)
        if at.weekday() < 5 and at < closes:
            at = max(at, opens)
            if at + left <= closes:
                return (at + left).astimezone(UTC)
            left -= closes - at
        at = opens + timedelta(days=1)
