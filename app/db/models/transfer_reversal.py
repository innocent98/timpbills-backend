"""One forced reversal attempt of a user to user transfer (AML Task 9).

The partial unique index is the database level "one reversal per transfer":
at most one attempt that is not ``dead_at`` may exist for a sender transaction.
An attempt is marked dead only when it is certain no money moved.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, Numeric, func, text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base

_LIVE = text("dead_at IS NULL")


class TransferReversal(Base):
    __tablename__ = "transfer_reversals"
    __table_args__ = (
        Index(
            "uq_transfer_reversal_live_original",
            "original_transaction_id",
            unique=True,
            postgresql_where=_LIVE,
            sqlite_where=_LIVE,
        ),
        Index("ix_transfer_reversals_report", "report_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id = Column(
        UUID(as_uuid=True), ForeignKey("transfer_reports.id", ondelete="RESTRICT"), nullable=False
    )
    # The SENDER side transaction of the transfer being reversed.
    original_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False
    )
    # The recipient's ``TMRV`` debit that sends the money back.
    reversal_transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=False
    )
    amount = Column(Numeric(14, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    dead_at = Column(DateTime(timezone=True), nullable=True)
