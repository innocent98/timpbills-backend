"""R16 to R19: money into business accounts (business plan 4.7, Task B6).

These read the business ledger, not the engine's user list: the new
transaction belongs to the payer, while the finding is about the business (and
is kept on its owner, because alerts and cases are kept on a person). A high
risk business is held to tighter thresholds (``high_risk_factor``).

All four are alert only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from pydantic import Field
from sqlalchemy.orm import Session

from app.db.models._enums import BusinessRiskRating, BusinessVolumeBand
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.user import User
from app.services.aml.alert_service import AlertCandidate
from app.services.aml.rules.base import LAGOS, Rule, RuleParams, Window, aware, naira

# The top of each declared monthly range; the open ended one cannot be exceeded.
BAND_CEILINGS: dict[str, Decimal] = {
    BusinessVolumeBand.under_1m.value: Decimal("1000000"),
    BusinessVolumeBand.m1_to_10m.value: Decimal("10000000"),
    BusinessVolumeBand.m10_to_50m.value: Decimal("50000000"),
}


@dataclass(frozen=True)
class Inflow:
    at: datetime
    amount: Decimal
    payer_user_id: UUID | None
    payer_joined_at: datetime | None


def inflows(window: Window, lookback: timedelta) -> Iterable[tuple[Business, list[Inflow]]]:
    """Each business paid since the cursor, with its money in from ``lookback``
    before the cursor, oldest first."""
    db = window.db
    paid = (
        db.query(BusinessAccount.business_id)
        .join(BusinessLedgerEntry, BusinessLedgerEntry.business_account_id == BusinessAccount.id)
        .filter(
            BusinessLedgerEntry.created_at >= window.since,
            BusinessLedgerEntry.created_at <= window.now,
        )
        .distinct()
    )
    ids = [r.business_id for r in paid.all()]
    for business_id in ids:
        rows = (
            db.query(
                BusinessLedgerEntry.created_at,
                BusinessLedgerEntry.amount,
                BusinessLedgerEntry.payer_user_id,
                User.created_at.label("joined_at"),
            )
            .join(BusinessAccount, BusinessAccount.id == BusinessLedgerEntry.business_account_id)
            .outerjoin(User, User.id == BusinessLedgerEntry.payer_user_id)
            .filter(
                BusinessAccount.business_id == business_id,
                BusinessLedgerEntry.created_at >= window.since - lookback,
                BusinessLedgerEntry.created_at <= window.now,
            )
            .order_by(BusinessLedgerEntry.created_at)
            .all()
        )
        business = db.get(Business, business_id)
        yield (
            business,
            [
                Inflow(
                    at=aware(r.created_at),
                    amount=Decimal(r.amount),
                    payer_user_id=r.payer_user_id,
                    payer_joined_at=aware(r.joined_at) if r.joined_at else None,
                )
                for r in rows
            ],
        )


def _within(rows: list[Inflow], end: datetime, span: timedelta) -> list[Inflow]:
    return [r for r in rows if end - span < r.at <= end]


def _factor(business: Business, high_risk_factor: Decimal) -> Decimal:
    high = business.risk_rating == BusinessRiskRating.high.value
    return high_risk_factor if high else Decimal(1)


def _count(least: int, business: Business, high_risk_factor: Decimal) -> int:
    return max(2, round(least * _factor(business, high_risk_factor)))


def _finding(
    window: Window, business: Business, at: datetime, span: timedelta, context: dict
) -> AlertCandidate:
    return window.candidate(
        user_id=business.owner_user_id,
        subject=f"business:{business.id.hex}",
        at=at,
        cooldown=span,
        context={"business_id": str(business.id), **context},
    )


class InflowOverDeclaredParams(RuleParams):
    window_days: int = Field(default=30, ge=1, le=90)
    factor: Decimal = Field(default=Decimal("1.0"), gt=0, le=10)
    high_risk_factor: Decimal = Field(default=Decimal("0.8"), gt=0, le=10)


class InflowOverDeclared(Rule):
    code = "R16"
    name = "Business receiving more than it declared"
    description = "Money received by a business in 30 days is above the monthly range it declared."
    params_model = InflowOverDeclaredParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: InflowOverDeclaredParams = window.params
        span = timedelta(days=p.window_days)
        for business, rows in inflows(window, span):
            ceiling = BAND_CEILINGS.get(business.expected_monthly_volume)
            if ceiling is None:
                continue
            high = business.risk_rating == BusinessRiskRating.high.value
            limit = ceiling * (p.high_risk_factor if high else p.factor)
            for row in (r for r in rows if r.at >= window.since):
                total = sum((r.amount for r in _within(rows, row.at, span)), Decimal(0))
                if total > limit:
                    yield _finding(
                        window,
                        business,
                        row.at,
                        span,
                        {
                            "total": naira(total),
                            "declared_band": business.expected_monthly_volume,
                            "window_days": p.window_days,
                        },
                    )
                    break


class NewPayersParams(RuleParams):
    window_hours: int = Field(default=24, ge=1, le=168)
    new_user_days: int = Field(default=7, ge=1, le=90)
    min_new_payers: int = Field(default=10, ge=2, le=500)
    high_risk_factor: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)


class NewPayers(Rule):
    code = "R17"
    name = "Many new payers to a business"
    description = "Many people who only just joined pay the same business within a day."
    params_model = NewPayersParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: NewPayersParams = window.params
        span = timedelta(hours=p.window_hours)
        young = timedelta(days=p.new_user_days)
        for business, rows in inflows(window, span):
            fresh = [r for r in rows if r.payer_joined_at and r.at - r.payer_joined_at <= young]
            least = _count(p.min_new_payers, business, p.high_risk_factor)
            for row in (r for r in fresh if r.at >= window.since):
                payers = {r.payer_user_id for r in _within(fresh, row.at, span)}
                if len(payers) >= least:
                    yield _finding(window, business, row.at, span, {"new_payers": len(payers)})
                    break


class OwnerPaysParams(RuleParams):
    window_hours: int = Field(default=168, ge=1, le=720)
    min_payments: int = Field(default=3, ge=2, le=100)
    high_risk_factor: Decimal = Field(default=Decimal("0.67"), gt=0, le=1)


class OwnerPays(Rule):
    code = "R18"
    name = "Owner paying their own business"
    description = "The owner pays their own business several times within a week."
    params_model = OwnerPaysParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: OwnerPaysParams = window.params
        span = timedelta(hours=p.window_hours)
        for business, rows in inflows(window, span):
            own = [r for r in rows if r.payer_user_id == business.owner_user_id]
            least = _count(p.min_payments, business, p.high_risk_factor)
            for row in (r for r in own if r.at >= window.since):
                group = _within(own, row.at, span)
                if len(group) >= least:
                    total = sum((r.amount for r in group), Decimal(0))
                    yield _finding(
                        window,
                        business,
                        row.at,
                        span,
                        {"payments": len(group), "total": naira(total)},
                    )
                    break


class EarlyInflowParams(RuleParams):
    new_days: int = Field(default=90, ge=1, le=365)
    min_total: Decimal = Field(default=Decimal("1000000"), ge=1000, le=1_000_000_000)
    high_risk_factor: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)


class EarlyInflow(Rule):
    code = "R19"
    name = "Large money soon after registration"
    description = "A business registered recently receives a large total."
    params_model = EarlyInflowParams

    def evaluate(self, db: Session, window: Window) -> Iterable[AlertCandidate]:
        p: EarlyInflowParams = window.params
        span = timedelta(days=p.new_days)
        for business, rows in inflows(window, span):
            limit = p.min_total * _factor(business, p.high_risk_factor)
            for row in (r for r in rows if r.at >= window.since):
                if (
                    row.at.astimezone(LAGOS).date() - business.date_of_registration
                ).days > p.new_days:
                    continue
                total = sum((r.amount for r in _within(rows, row.at, span)), Decimal(0))
                if total >= limit:
                    yield _finding(
                        window,
                        business,
                        row.at,
                        span,
                        {
                            "total": naira(total),
                            "registered_on": business.date_of_registration.isoformat(),
                        },
                    )
                    break
