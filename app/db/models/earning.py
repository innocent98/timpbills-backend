"""Earn ledger: cashback rules and the earnings a user collects before moving them.

Plan section 8.4. Every amount a user earns (cashback on a bill, a referral
reward, a milestone or a weekly task bonus) is one ``earnings`` row. Nothing
touches the wallet until the user moves the pot to balance, which pays the sum
out as one ``reward`` transaction.

``cashback_rules`` holds one row per eligible service. The app's rule lines are
generated from these rows, so the app never promises a rate the engine does not
pay.
"""

import enum
import uuid

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


class CashbackMode(str, enum.Enum):
    percent = "percent"  # rate is a percentage of the bill value (2 means 2%)
    flat = "flat"  # rate is naira per qualifying bill


class EarningKind(str, enum.Enum):
    cashback = "cashback"
    referral = "referral"
    milestone = "milestone"
    task = "task"


class EarningStatus(str, enum.Enum):
    accrued = "accrued"  # in the Earn pot, not yet moved
    moved = "moved"  # paid out inside one reward transaction
    void = "void"  # cancelled (the bill was refunded before the move)


class CashbackRule(Base, TimestampMixin):
    __tablename__ = "cashback_rules"
    __table_args__ = (
        CheckConstraint("mode in ('percent', 'flat')", name="ck_cashback_rules_mode"),
        CheckConstraint("rate >= 0", name="ck_cashback_rules_rate"),
        CheckConstraint(
            "max_commission_share >= 0 and max_commission_share <= 1",
            name="ck_cashback_rules_share",
        ),
    )

    service_key = Column(String(32), primary_key=True)
    mode = Column(String(16), nullable=False)
    rate = Column(Numeric(10, 4), nullable=False)
    # Bill value (what the provider delivered, our fee excluded) below which
    # the rule pays nothing. 0 means no minimum.
    min_amount = Column(Numeric(14, 2), nullable=False, default=0)
    # Services sharing a cap group share its daily and monthly caps.
    cap_group = Column(String(32), nullable=False)
    daily_cap = Column(Numeric(14, 2), nullable=True)
    monthly_cap = Column(Numeric(14, 2), nullable=True)
    max_commission_share = Column(Numeric(5, 4), nullable=False, default=0.5)
    enabled = Column(Boolean, nullable=False, default=False)


class Earning(Base, TimestampMixin):
    __tablename__ = "earnings"
    __table_args__ = (
        # A repeated webhook, requery or sweep can never accrue twice.
        UniqueConstraint(
            "user_id", "kind", "source_reference", "period_key", name="uq_earnings_source"
        ),
        # 0 only on a void marker: a bill checked for cashback that earned none.
        CheckConstraint(
            "amount > 0 or (amount = 0 and status = 'void')", name="ck_earnings_amount"
        ),
        CheckConstraint(
            "kind in ('cashback', 'referral', 'milestone', 'task')", name="ck_earnings_kind"
        ),
        CheckConstraint("status in ('accrued', 'moved', 'void')", name="ck_earnings_status"),
        Index("ix_earnings_user_status", "user_id", "status"),
        Index("ix_earnings_user_group_day", "user_id", "cap_group", "lagos_day"),
        CheckConstraint(
            "clawback_status is null or clawback_status in ('pending', 'done')",
            name="ck_earnings_clawback_status",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    kind = Column(String(16), nullable=False)
    amount = Column(Numeric(14, 2), nullable=False)
    status = Column(String(16), nullable=False, default=EarningStatus.accrued.value)
    # What earned it: the bill reference for cashback, the referral id, the
    # task id. ``period_key`` separates repeats of the same source (a task's
    # Lagos week); empty when the source can only ever earn once.
    source_reference = Column(String(64), nullable=False)
    period_key = Column(String(16), nullable=False, default="")
    # Cashback only: which rule paid it, and the Lagos day of the bill, so the
    # daily and monthly caps sum one indexed range.
    service_key = Column(String(32), nullable=True)
    cap_group = Column(String(32), nullable=True)
    lagos_day = Column(String(10), nullable=True)  # YYYY-MM-DD
    # How the amount was worked out (rule rate, bill value, commission), for
    # support and audit. Never holds secrets.
    detail = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict)
    moved_at = Column(DateTime(timezone=True), nullable=True)
    moved_tx_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    void_reason = Column(String(64), nullable=True)
    # A moved cashback whose bill was refunded afterwards: ``pending`` until a
    # ``reward_clawback`` takes it back from the wallet, then ``done``.
    clawback_status = Column(String(16), nullable=True)
    clawback_tx_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )


class ClawbackStatus(str, enum.Enum):
    pending = "pending"
    done = "done"
