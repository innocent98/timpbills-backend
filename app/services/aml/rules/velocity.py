"""R01 velocity by count and R02 velocity by value (AML plan 4.3)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from app.db.models.user import User
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import LAGOS, Rule, RuleParams, Window, naira, refs, within
from app.services.outbound_limit_service import OutboundLimitService


class VelocityCountParams(RuleParams):
    per_hour: int = Field(default=10, ge=2, le=1000)
    per_day: int = Field(default=30, ge=2, le=5000)


class VelocityCount(Rule):
    code = "R01"
    name = "Many transfers in a short time"
    description = "Money sent many times within one hour or within 24 hours."
    params_model = VelocityCountParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: VelocityCountParams = window.params
        day = timedelta(hours=24)
        for user_id, events in window.events(day).items():
            transfers = [e for e in events if e.is_transfer]
            for e in (e for e in transfers if window.is_new(e)):
                hour = within(transfers, e.at, timedelta(hours=1))
                last_day = within(transfers, e.at, day)
                if len(hour) >= p.per_hour or len(last_day) >= p.per_day:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=day,
                        context={
                            "last_hour": len(hour),
                            "last_24_hours": len(last_day),
                            "total_24_hours": naira(sum(x.amount for x in last_day)),
                            "references": refs(last_day),
                        },
                    )
                    break


class VelocityValueParams(RuleParams):
    percent_of_daily: int = Field(default=90, ge=1, le=100)
    days: int = Field(default=3, ge=1, le=30)
    window_days: int = Field(default=7, ge=1, le=30)

    @model_validator(mode="after")
    def _days_fit(self):
        if self.days > self.window_days:
            raise ValueError("days cannot be more than window_days")
        return self


class VelocityValue(Rule):
    code = "R02"
    name = "Daily limit nearly used up again and again"
    description = "Sending most of the daily limit on several days within a week."
    params_model = VelocityValueParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: VelocityValueParams = window.params
        span = timedelta(days=p.window_days)
        by_user = window.events(span)
        if not by_user:
            return
        limits = OutboundLimitService(db, now=lambda: window.now)
        users = {u.id: u for u in db.query(User).filter(User.id.in_(list(by_user))).all()}
        for user_id, events in by_user.items():
            transfers = [e for e in events if e.is_transfer]
            new = [e for e in transfers if window.is_new(e)]
            if not new or user_id not in users:
                continue
            _per_tx, daily = limits.limits_for(users[user_id])
            floor = daily * Decimal(p.percent_of_daily) / Decimal(100)
            e = new[-1]
            last = e.at.astimezone(LAGOS).date()
            totals: dict = {}
            for x in transfers:
                day = x.at.astimezone(LAGOS).date()
                if 0 <= (last - day).days < p.window_days and x.at <= e.at:
                    totals[day] = totals.get(day, Decimal(0)) + x.amount
            heavy = sorted(d for d, total in totals.items() if total >= floor)
            if len(heavy) >= p.days:
                yield window.candidate(
                    user_id=user_id,
                    subject=str(user_id),
                    at=e.at,
                    cooldown=span,
                    context={
                        "days": [d.isoformat() for d in heavy],
                        "daily_limit": naira(daily),
                        "totals": [naira(totals[d]) for d in heavy],
                    },
                )
