"""Transfer reports: a sender, recipient or request payee flags a P2P
transfer or money request for ops. A report never moves or holds money.
``note`` and ``resolution_note`` are never logged.
"""

import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, Enum, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import TransferReportReason, TransferReportStatus

__all__ = ["TransferReport", "TransferReportReason", "TransferReportStatus"]

_OPEN = text("status = 'open'")


class TransferReport(Base, TimestampMixin):
    __tablename__ = "transfer_reports"
    __table_args__ = (
        CheckConstraint(
            "(transaction_id IS NOT NULL AND money_request_id IS NULL) OR "
            "(transaction_id IS NULL AND money_request_id IS NOT NULL)",
            name="ck_transfer_report_one_target",
        ),
        Index(
            "uq_transfer_report_open_tx",
            "reporter_user_id",
            "transaction_id",
            unique=True,
            postgresql_where=_OPEN,
            sqlite_where=_OPEN,
        ),
        Index(
            "uq_transfer_report_open_request",
            "reporter_user_id",
            "money_request_id",
            unique=True,
            postgresql_where=_OPEN,
            sqlite_where=_OPEN,
        ),
        Index("ix_transfer_reports_status", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reporter_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    money_request_id = Column(
        UUID(as_uuid=True), ForeignKey("money_requests.id", ondelete="RESTRICT"), nullable=True
    )
    reason = Column(Enum(TransferReportReason, name="transfer_report_reason_enum"), nullable=False)
    note = Column(Text, nullable=True)
    status = Column(
        Enum(TransferReportStatus, name="transfer_report_status_enum"),
        nullable=False,
        default=TransferReportStatus.open,
        server_default=TransferReportStatus.open.value,
    )
    resolved_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    resolution_note = Column(Text, nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
