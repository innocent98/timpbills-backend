"""Paying a business by merchant QR (business plan 4.6, Task B8).

``business_payments`` is the outbox of one payer's book transfer into a
business account. It is kept apart from ``anchor_book_transfers`` on purpose:
the P2P settle paths credit the recipient's personal wallet, and business
money must never reach one (Review Focus 3). The payer's mirror is debited and
the business ledger credited only when Anchor says COMPLETED, in one commit
keyed by the row.

``business_payment_facts`` is the business side monitoring fact (AML 4.7): one
row per credited payment, direction ``in``, counterparty the payer. The payer's
own fact (direction ``out``, counterparty ``business:<uuid>``) lives in
``transaction_facts`` like every other transaction.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin

PAYMENT_STATUSES = ("pending", "submitted", "completed", "failed")
OPEN_STATUSES = ("pending", "submitted")


class BusinessPayment(Base, TimestampMixin):
    __tablename__ = "business_payments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'submitted', 'completed', 'failed')",
            name="ck_business_payments_status",
        ),
        CheckConstraint("amount_kobo > 0", name="ck_business_payments_amount_positive"),
        UniqueConstraint("reference", name="uq_business_payments_reference"),
        UniqueConstraint("anchor_transfer_id", name="uq_business_payments_anchor_transfer_id"),
        UniqueConstraint("transaction_id", name="uq_business_payments_transaction_id"),
        Index("ix_business_payments_status_next", "status", "next_attempt_at"),
        Index("ix_business_payments_account_status", "business_account_id", "status"),
        Index("ix_business_payments_payer_status", "payer_user_id", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    payer_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    business_account_id = Column(
        UUID(as_uuid=True), ForeignKey("business_accounts.id", ondelete="RESTRICT"), nullable=False
    )
    # The payer's ``p2p_sent`` row (status follows this row).
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False
    )
    qr_request_id = Column(
        UUID(as_uuid=True),
        ForeignKey("qr_payment_requests.id", ondelete="RESTRICT"),
        nullable=True,
    )
    status = Column(String(12), nullable=False, default="pending", server_default="pending")
    amount_kobo = Column(BigInteger, nullable=False)
    # The exact reference sent to Anchor (``<tx ref>-m-a1``, lower case).
    reference = Column(String(64), nullable=False)
    anchor_transfer_id = Column(String(64), nullable=True)
    # The business owner paid their own business (AML 4.7, round tripping):
    # allowed, recorded for the B6 rule and the admin view.
    owner_payment = Column(Boolean, nullable=False, default=False, server_default="false")
    failure_reason = Column(String(60), nullable=True)
    attempts = Column(Integer, nullable=False, default=1, server_default="1")
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(120), nullable=True)
    alerted_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<BusinessPayment id={self.id} status={self.status}>"


class BusinessPaymentFact(Base):
    __tablename__ = "business_payment_facts"
    __table_args__ = (
        CheckConstraint("direction = 'in'", name="ck_business_payment_facts_direction"),
        Index("ix_business_payment_facts_business_created", "business_id", "created_at"),
        Index("ix_business_payment_facts_counterparty_created", "counterparty_key", "created_at"),
    )

    ledger_entry_id = Column(
        UUID(as_uuid=True),
        ForeignKey("business_ledger_entries.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    payer_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False
    )
    direction = Column(String(4), nullable=False, default="in", server_default="in")
    counterparty_key = Column(String(80), nullable=False)
    counterparty_name = Column(String(140), nullable=True)
    owner_payment = Column(Boolean, nullable=False, default=False, server_default="false")
    # Copied from the payer's fact: the payer's phone made the payment.
    device_id = Column(String(64), nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
