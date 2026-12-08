"""Cached Anchor counterparty: one per (bank code, account number).

Created at Anchor once, on the first bank transfer to that account, then reused.
The account number and name are the beneficiary's data: never log them.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base

__all__ = ["AnchorCounterparty"]


class AnchorCounterparty(Base):
    __tablename__ = "anchor_counterparties"
    __table_args__ = (
        UniqueConstraint("bank_code", "account_number", name="uq_anchor_counterparty_bank_account"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    bank_code = Column(String(10), nullable=False)
    account_number = Column(String(10), nullable=False)
    account_name = Column(String(255), nullable=False)
    anchor_counterparty_id = Column(String, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
