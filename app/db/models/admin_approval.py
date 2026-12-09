"""Two-person approval requests (maker-checker, AML plan 4.8 and N8).

A row freezes WHAT was asked (``action_type`` + ``payload`` + its hash) and WHO
asked. Approving executes exactly that payload once. The payload is never edited:
a different payload is a different request (different ``payload_hash``), and the
partial unique index lets only one identical request be pending at a time.
"""
import uuid

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin

APPROVAL_STATUSES = ("pending", "approved", "rejected", "expired", "executed")


class AdminApproval(TimestampMixin, Base):
    __tablename__ = "admin_approvals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    action_type = Column(String(64), nullable=False)
    payload = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    payload_hash = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending", server_default="pending")
    requested_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    requested_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    reason = Column(Text, nullable=False)
    decided_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decision_reason = Column(Text, nullable=True)
    # True when the requester approved their own request (break-glass, N2).
    self_approved = Column(Boolean, nullable=False, default=False, server_default="false")
    executed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_admin_approvals_status_requested_at", "status", "requested_at"),
        Index("ix_admin_approvals_requested_by", "requested_by"),
        # One identical request pending at a time (a double click or a retry).
        Index(
            "uq_admin_approvals_pending_payload",
            "action_type",
            "payload_hash",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )
