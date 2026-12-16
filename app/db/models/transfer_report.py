"""Transfer reports: a sender, recipient or request payee flags a P2P
transfer or money request for ops. Filing a report never moves or holds money;
staff may later hold or reverse it (AML Task 9). ``note`` and
``resolution_note`` are never logged.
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
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import (
    RecallResolution,
    TransferReportReason,
    TransferReportStatus,
    values_sql,
)

__all__ = ["TransferReport", "TransferReportReason", "TransferReportStatus"]

# "Open" for the one-report-per-target rule is anything not yet resolved.
_OPEN = text("status <> 'resolved'")


class TransferReport(Base, TimestampMixin):
    __tablename__ = "transfer_reports"
    __table_args__ = (
        CheckConstraint(
            "(transaction_id IS NOT NULL AND money_request_id IS NULL) OR "
            "(transaction_id IS NULL AND money_request_id IS NOT NULL)",
            name="ck_transfer_report_one_target",
        ),
        CheckConstraint(
            f"resolution_code IS NULL OR resolution_code IN ({values_sql(RecallResolution)})",
            name="ck_transfer_report_resolution_code",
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
    disputed_amount = Column(Numeric(14, 2), nullable=True)
    assigned_to = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    sla_due_at = Column(DateTime(timezone=True), nullable=True)
    first_response_at = Column(DateTime(timezone=True), nullable=True)
    recipient_contacted_at = Column(DateTime(timezone=True), nullable=True)
    # No FK: the cases table is not on this branch yet.
    case_id = Column(UUID(as_uuid=True), nullable=True)
    hold_id = Column(
        UUID(as_uuid=True), ForeignKey("wallet_holds.id", ondelete="RESTRICT"), nullable=True
    )
    resolution_code = Column(String(32), nullable=True)
    return_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    reversal_approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
