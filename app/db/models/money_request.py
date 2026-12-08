"""Money requests: one user asks another (both Anchor-active) to pay them.

Expiry is lazy: a pending row past ``expires_at`` is treated as expired and
flipped by whatever touches it. ``narration`` is never logged.
"""

import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Numeric,
    Text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import MoneyRequestStatus

__all__ = ["MoneyRequest", "MoneyRequestStatus"]


class MoneyRequest(Base, TimestampMixin):
    __tablename__ = "money_requests"
    __table_args__ = (
        CheckConstraint("requester_id <> payee_id", name="ck_money_request_not_self"),
        CheckConstraint("amount > 0", name="ck_money_request_amount_positive"),
        Index("ix_money_requests_payee_status", "payee_id", "status"),
        Index("ix_money_requests_requester_status", "requester_id", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requester_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    payee_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    amount = Column(Numeric(18, 2), nullable=False)
    narration = Column(Text, nullable=True)
    status = Column(
        Enum(MoneyRequestStatus, name="money_request_status_enum"),
        nullable=False,
        default=MoneyRequestStatus.pending,
        server_default=MoneyRequestStatus.pending.value,
    )
    pay_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    paid_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
