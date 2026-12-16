"""R06 quiet for months then big movement, and R12 new account, big money."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from pydantic import Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import (
    NOT_MONEY,
    Rule,
    RuleParams,
    Window,
    aware,
    naira,
    refs,
    within,
)
from app.services.recall_reference import not_return


class DormantParams(RuleParams):
    dormant_days: int = Field(default=90, ge=7, le=3650)
    min_amount: Decimal = Field(default=Decimal("100000"), ge=1000, le=100_000_000)
    window_hours: int = Field(default=24, ge=1, le=168)


class Dormant(Rule):
    code = "R06"
    name = "Quiet account suddenly active"
    description = "No transaction for months, then a large amount within a day."
    params_model = DormantParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: DormantParams = window.params
        span = timedelta(hours=p.window_hours)
        gap = timedelta(days=p.dormant_days)
        for user_id, events in window.events(span).items():
            previous: dict = {}
            for e in (e for e in events if window.is_new(e)):
                group = within(events, e.at, span)
                first = group[0]
                if first.tx_id not in previous:
                    before = (
                        db.query(func.max(Transaction.created_at))
                        .filter(
                            Transaction.user_id == user_id,
                            Transaction.created_at < first.at,
                            Transaction.status.notin_(NOT_MONEY),
                            not_return(Transaction.reference),
                        )
                        .scalar()
                    )
                    previous[first.tx_id] = aware(before) if before else None
                before = previous[first.tx_id]
                if before is None or first.at - before < gap:
                    continue
                money_in = sum((x.amount for x in group if x.is_credit), Decimal(0))
                money_out = sum((x.amount for x in group if x.is_spend), Decimal(0))
                if max(money_in, money_out) >= p.min_amount:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=span,
                        context={
                            "quiet_days": (first.at - before).days,
                            "money_in": naira(money_in),
                            "money_out": naira(money_out),
                            "references": refs(group),
                        },
                    )
                    break


class NewAccountParams(RuleParams):
    max_age_days: int = Field(default=7, ge=1, le=90)
    min_out: Decimal = Field(default=Decimal("50000"), ge=1000, le=100_000_000)
    window_hours: int = Field(default=24, ge=1, le=168)


class NewAccount(Rule):
    code = "R12"
    name = "New account sending a lot"
    description = "An account a few days old spending a large amount within a day."
    params_model = NewAccountParams
    default_severity = "low"

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: NewAccountParams = window.params
        span = timedelta(hours=p.window_hours)
        by_user = window.events(span)
        if not by_user:
            return
        created = dict(db.query(User.id, User.created_at).filter(User.id.in_(list(by_user))).all())
        for user_id, events in by_user.items():
            if user_id not in created:
                continue
            born = aware(created[user_id])
            spends = [e for e in events if e.is_spend]
            for e in (e for e in spends if window.is_new(e)):
                if e.at - born >= timedelta(days=p.max_age_days):
                    continue
                group = within(spends, e.at, span)
                total = sum((x.amount for x in group), Decimal(0))
                if total >= p.min_out:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=timedelta(days=p.max_age_days),
                        context={
                            "account_age_days": (e.at - born).days,
                            "money_out": naira(total),
                            "references": refs(group),
                        },
                    )
                    break
