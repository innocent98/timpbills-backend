"""Money in / out for a date range (Home "Spent this week", Transactions month strip).

Computed from the user's whole ledger for the range, in one bounded query, never
from a page of the list. The range is whole Africa/Lagos days (UTC+1, no DST),
at most 93 of them, so a heavy user reads a few thousand rows at worst.
"""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.db.models.transaction import Transaction
from app.services.spend_categories import (
    IN_STATUSES,
    IN_TYPES,
    OUT_STATUSES,
    OUT_TYPES,
    money,
    summary_bucket,
)

LAGOS = ZoneInfo("Africa/Lagos")
MAX_DAYS = 93
_ZERO = Decimal("0.00")


class RangeInvalid(ValueError):
    """to before from, or longer than MAX_DAYS."""


def local_day_start_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=LAGOS).astimezone(UTC)


class SpendSummaryService:
    def __init__(self, db: Session) -> None:
        self._db = db

    def summarise(self, user_id, start: date, end: date, *, with_days: bool = True) -> dict:
        n_days = (end - start).days + 1
        if n_days < 1 or n_days > MAX_DAYS:
            raise RangeInvalid()
        lo = local_day_start_utc(start)
        hi = local_day_start_utc(end + timedelta(days=1))
        rows = (
            self._db.query(
                Transaction.created_at,
                Transaction.type,
                Transaction.status,
                Transaction.amount,
                Transaction.category,
            )
            .filter(
                Transaction.user_id == user_id,
                Transaction.created_at >= lo,
                Transaction.created_at < hi,
                Transaction.type.in_(IN_TYPES + OUT_TYPES),
                Transaction.status.in_(set(IN_STATUSES) | set(OUT_STATUSES)),
            )
            .all()
        )
        total_in = total_out = _ZERO
        per_day_in: dict[date, Decimal] = defaultdict(lambda: _ZERO)
        per_day_out: dict[date, Decimal] = defaultdict(lambda: _ZERO)
        by_cat: dict[str, Decimal] = defaultdict(lambda: _ZERO)
        for created_at, type_, status, amount, stored in rows:
            amount = Decimal(amount)
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            day = created_at.astimezone(LAGOS).date()
            if type_ in IN_TYPES and status in IN_STATUSES:
                total_in += amount
                per_day_in[day] += amount
            elif type_ in OUT_TYPES and status in OUT_STATUSES:
                total_out += amount
                per_day_out[day] += amount
                by_cat[summary_bucket(type_, stored)] += amount
        days = None
        if with_days:
            days = []
            for i in range(n_days):
                d = start + timedelta(days=i)
                days.append(
                    {"date": d.isoformat(), "in": money(per_day_in[d]), "out": money(per_day_out[d])}
                )
        return {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "currency": "NGN",
            "money_in": money(total_in),
            "money_out": money(total_out),
            "days": days,
            "by_category": [
                {"category": c, "out": money(v)}
                for c, v in sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
        }

