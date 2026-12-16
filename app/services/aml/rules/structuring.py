"""R03 structuring: several transfers just under the per transfer limit."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from app.db.models.user import User
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window, naira, refs, within
from app.services.outbound_limit_service import OutboundLimitService


class StructuringParams(RuleParams):
    min_transfers: int = Field(default=3, ge=2, le=100)
    low_percent: int = Field(default=90, ge=1, le=100)
    high_percent: int = Field(default=100, ge=1, le=100)
    window_hours: int = Field(default=24, ge=1, le=168)

    @model_validator(mode="after")
    def _band(self):
        if self.low_percent > self.high_percent:
            raise ValueError("low_percent cannot be above high_percent")
        return self


class Structuring(Rule):
    code = "R03"
    name = "Transfers just under the limit"
    description = "Several transfers in a day, each just under the per transfer limit."
    params_model = StructuringParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: StructuringParams = window.params
        span = timedelta(hours=p.window_hours)
        by_user = window.events(span)
        if not by_user:
            return
        limits = OutboundLimitService(db, now=lambda: window.now)
        users = {u.id: u for u in db.query(User).filter(User.id.in_(list(by_user))).all()}
        for user_id, events in by_user.items():
            if user_id not in users:
                continue
            per_tx, _daily = limits.limits_for(users[user_id])
            low = per_tx * Decimal(p.low_percent) / Decimal(100)
            high = per_tx * Decimal(p.high_percent) / Decimal(100)
            near = [e for e in events if e.is_transfer and low <= e.amount <= high]
            for e in (e for e in near if window.is_new(e)):
                group = within(near, e.at, span)
                if len(group) >= p.min_transfers:
                    yield window.candidate(
                        user_id=user_id,
                        subject=str(user_id),
                        at=e.at,
                        cooldown=span,
                        context={
                            "count": len(group),
                            "per_transfer_limit": naira(per_tx),
                            "total": naira(sum(x.amount for x in group)),
                            "references": refs(group),
                        },
                    )
                    break
