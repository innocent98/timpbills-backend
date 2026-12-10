"""Money into a business account (business plan 4.2). Append only, receive only.

``direction`` is ``in`` and nothing else: this framework has no money out path
(B9), and the CHECK makes a payout row impossible rather than merely unused.
One entry per paying transaction (unique ``payer_transaction_id``), so a
replayed completion cannot credit twice. Postgres refuses UPDATE, DELETE and
TRUNCATE (``_append_only``).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Numeric, String, func
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.models._append_only import make_append_only


class BusinessLedgerEntry(Base):
    __tablename__ = "business_ledger_entries"
    __table_args__ = (
        CheckConstraint("direction = 'in'", name="ck_business_ledger_entries_receive_only"),
        CheckConstraint("amount > 0", name="ck_business_ledger_entries_amount_positive"),
        CheckConstraint("source IN ('merchant_qr')", name="ck_business_ledger_entries_source"),
        Index("ix_business_ledger_entries_account", "business_account_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_account_id = Column(
        UUID(as_uuid=True), ForeignKey("business_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    direction = Column(String(4), nullable=False, default="in", server_default="in")
    amount = Column(Numeric(14, 2), nullable=False)
    source = Column(String(16), nullable=False)
    payer_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    payer_transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    anchor_transfer_id = Column(String(64), nullable=True, unique=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )


make_append_only(BusinessLedgerEntry.__table__)
