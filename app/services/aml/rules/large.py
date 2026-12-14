"""R07 one large amount. Medium from ``medium_amount``, high from
``high_amount``; the gate holds only a high, outgoing payment to someone this
user has never paid before (N6)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy.orm import Session

from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import Rule, RuleParams, Window, first_paid, naira

# Counterparties that are a person or a business receiving money. Purchases
# (bill keys) and the user's own card are not recipients.
RECIPIENT_PREFIXES = ("user:", "bank:", "business:")


def is_recipient(key: str | None) -> bool:
    return bool(key) and key.startswith(RECIPIENT_PREFIXES)


class LargeParams(RuleParams):
    medium_amount: Decimal = Field(default=Decimal("1000000"), ge=1000, le=1_000_000_000)
    high_amount: Decimal = Field(default=Decimal("3000000"), ge=1000, le=1_000_000_000)

    @model_validator(mode="after")
    def _ordered(self):
        if self.high_amount < self.medium_amount:
            raise ValueError("high_amount cannot be below medium_amount")
        return self


class Large(Rule):
    code = "R07"
    name = "One large amount"
    description = "A single large transfer or credit."
    params_model = LargeParams
    default_action = "hold"
    can_hold = True

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: LargeParams = window.params
        for user_id, events in window.events(timedelta(0)).items():
            big = [
                e
                for e in events
                if window.is_new(e)
                and (e.is_credit or e.is_transfer)
                and e.amount >= p.medium_amount
            ]
            if not big:
                continue
            paid = first_paid(
                db, user_id, [e.counterparty_key for e in big if is_recipient(e.counterparty_key)]
            )
            for e in big:
                high = e.amount >= p.high_amount
                key = e.counterparty_key
                first_time = e.is_transfer and is_recipient(key) and paid.get(key) == e.at
                severity = "high" if high else window.severity
                yield window.candidate(
                    user_id=user_id,
                    subject=f"{user_id}:{e.tx_id.hex}",
                    at=e.at,
                    severity=severity,
                    context={
                        "amount": naira(e.amount),
                        "direction": "in" if e.is_credit else "out",
                        "first_time_recipient": first_time,
                        "would_hold": high and first_time,
                        "references": [e.reference],
                    },
                )

    def hold_finding(
        self,
        db: Session,
        params: LargeParams,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None,
        now: datetime,
    ) -> dict | None:
        if amount < params.high_amount or not is_recipient(counterparty_key):
            return None
        if first_paid(db, user_id, [counterparty_key]):
            return None
        return {"amount": naira(amount), "first_time_recipient": True, "direction": "out"}
