"""R04 rapid in and out: money arrives and almost all of it leaves quickly.

An EPISODE is one credit of at least ``min_inbound`` with at least
``out_percent`` of it spent within ``within_minutes``. Each naira spent counts
for one episode only, so one large payment cannot answer for two credits.

* ``min_times`` episodes within ``window_days``: medium alert.
* ``high_times`` episodes, each with a credit of at least ``high_min_inbound``:
  high, and (N6) the gate holds the payment that completes the third one, and
  any payment that takes from a completed one. That stops, for that one episode,
  once a payment a reviewer released is part of it: an episode can also be
  completed where the gate is not asked (card spend, shadow mode, a rule error). The plan says "3 or more times and ₦500,000 or more"; read per credit, because a
  total would always be met by three ₦200,000 credits.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from app.db.models.transaction import Transaction
from app.db.models.transaction_hold import TransactionHold
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import (
    CREDIT_TYPES,
    NOT_MONEY,
    Event,
    Rule,
    RuleParams,
    Window,
    aware,
    load_events,
    naira,
    refs,
)


# The released payment's row is written in the request that used the release.
_SENT_WITHIN = timedelta(minutes=5)


class PassThroughParams(RuleParams):
    min_inbound: Decimal = Field(default=Decimal("200000"), ge=1000, le=100_000_000)
    out_percent: int = Field(default=80, ge=1, le=100)
    within_minutes: int = Field(default=60, ge=1, le=1440)
    min_times: int = Field(default=2, ge=1, le=50)
    window_days: int = Field(default=7, ge=1, le=30)
    high_times: int = Field(default=3, ge=1, le=50)
    high_min_inbound: Decimal = Field(default=Decimal("500000"), ge=1000, le=100_000_000)

    @model_validator(mode="after")
    def _high_is_stricter(self):
        if self.high_times < self.min_times:
            raise ValueError("high_times cannot be below min_times")
        if self.high_min_inbound < self.min_inbound:
            raise ValueError("high_min_inbound cannot be below min_inbound")
        return self


@dataclass(frozen=True)
class Episode:
    credit: Event
    passed: Decimal
    spends: tuple[Event, ...]

    @property
    def completed_at(self) -> datetime:
        return self.spends[-1].at


def episodes(events: list[Event], p: PassThroughParams) -> list[Episode]:
    """Qualifying episodes in ``events`` (one user, oldest first)."""
    spends = [e for e in events if e.is_spend]
    left = [e.amount for e in spends]
    reach = timedelta(minutes=p.within_minutes)
    found: list[Episode] = []
    for credit in (e for e in events if e.is_credit and e.amount >= p.min_inbound):
        room, used = credit.amount, []
        for i, spend in enumerate(spends):
            if room <= 0:
                break
            if spend.at < credit.at or spend.at > credit.at + reach:
                continue
            take = min(left[i], room)
            if take > 0:
                left[i] -= take
                room -= take
                used.append(spend)
        passed = credit.amount - room
        if used and passed * 100 >= credit.amount * p.out_percent:
            found.append(Episode(credit, passed, tuple(used)))
    return found


def _recent(found: list[Episode], at: datetime, p: PassThroughParams) -> list[Episode]:
    start = at - timedelta(days=p.window_days)
    return [e for e in found if start < e.credit.at <= at]


def _reviewed_credits(db: Session, user_id: UUID, done: list[Episode]) -> set[UUID | None]:
    """Credits whose completed episode contains a payment this rule held, a
    reviewer released and that went through. Only those were looked at."""
    if not done:
        return set()
    released = [
        (Decimal(amount), aware(used_at))
        for amount, used_at in db.query(TransactionHold.amount, TransactionHold.release_used_at)
        .filter(
            TransactionHold.user_id == user_id,
            TransactionHold.rule_code == PassThrough.code,
            TransactionHold.status == "released",
            TransactionHold.release_used_at >= min(e.credit.at for e in done),
        )
        .all()
    ]
    return {
        episode.credit.tx_id
        for episode in done
        for spend in episode.spends
        for amount, used_at in released
        if spend.amount == amount and abs(spend.at - used_at) <= _SENT_WITHIN
    }


def _context(group: list[Episode]) -> dict:
    return {
        "times": len(group),
        "received": [naira(e.credit.amount) for e in group],
        "passed_on": naira(sum(e.passed for e in group)),
        "references": refs([x for e in group for x in (e.credit, *e.spends)]),
    }


class PassThrough(Rule):
    code = "R04"
    name = "Money in and straight out again"
    description = "Large credits mostly sent on within an hour, repeatedly in a week."
    params_model = PassThroughParams
    default_action = "hold"
    can_hold = True

    def _lookback(self, p: PassThroughParams) -> timedelta:
        return timedelta(days=p.window_days, minutes=p.within_minutes)

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: PassThroughParams = window.params
        span = timedelta(days=p.window_days)
        for user_id, events in window.events(self._lookback(p)).items():
            found = episodes(events, p)
            fresh = [e for e in found if window.is_new(e.spends[-1])]
            if not fresh:
                continue
            at = max(e.completed_at for e in fresh)
            group = _recent(found, at, p)
            big = [e for e in group if e.credit.amount >= p.high_min_inbound]
            high = len(big) >= p.high_times
            if not high and len(group) < p.min_times:
                continue
            severity = "high" if high else window.severity
            yield window.candidate(
                user_id=user_id,
                subject=f"{user_id}:{severity}",
                at=at,
                severity=severity,
                cooldown=span,
                context={**_context(group), "would_hold": high},
            )

    def hold_finding(
        self,
        db: Session,
        params: PassThroughParams,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None,
        now: datetime,
    ) -> dict | None:
        p = params
        # This runs inside every gated payment, so ask the cheap question first:
        # did a large credit arrive recently enough for this payment to pass it on?
        if (
            db.query(Transaction.id)
            .filter(
                Transaction.user_id == user_id,
                Transaction.created_at >= now - timedelta(minutes=p.within_minutes),
                Transaction.type.in_(CREDIT_TYPES),
                Transaction.amount >= p.high_min_inbound,
                Transaction.status.notin_(NOT_MONEY),
            )
            .first()
            is None
        ):
            return None
        events = load_events(db, [user_id], now - self._lookback(p), now).get(user_id, [])
        pending = Event(
            tx_id=None, user_id=user_id, at=now, type=None, amount=amount, is_spend=True
        )
        found = episodes([*events, pending], p)
        current = [
            e for e in found if pending in e.spends and e.credit.amount >= p.high_min_inbound
        ]
        if current:
            reviewed = _reviewed_credits(db, user_id, episodes(events, p))
            current = [e for e in current if e.credit.tx_id not in reviewed]
        if not current:
            return None
        big = [e for e in _recent(found, now, p) if e.credit.amount >= p.high_min_inbound]
        if len(big) < p.high_times:
            return None
        return _context(big)
