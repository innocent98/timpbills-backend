"""A KYB document for a business or one of its officers (business plan 4.2, B16).

The file is sealed with ``app.core.sealed_bytes`` (AES-256-GCM, item key ring)
with the owner ``business_document:<id>`` bound in, so a blob copied onto
another row fails to open. Text documents (``RC_NUMBER``, ``TIN``) keep
``text_value`` instead of a file. Size, type and the download audit are the
services' rules (Tasks B3 and B5).

A replaced document is kept, marked ``superseded_at``, once the business has
left ``draft`` (it may already have been reviewed or sent to Anchor). At most
one current business level document per type (partial unique index).
"""

import uuid

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import BusinessDocumentStatus, values_sql

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024  # B16


def document_seal_owner(document_id: uuid.UUID) -> str:
    return f"business_document:{document_id}"


class BusinessDocument(TimestampMixin, Base):
    __tablename__ = "business_documents"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({values_sql(BusinessDocumentStatus)})",
            name="ck_business_documents_status",
        ),
        CheckConstraint(
            "file_ciphertext IS NULL OR text_value IS NULL",
            name="ck_business_documents_file_or_text",
        ),
        CheckConstraint(
            f"size_bytes IS NULL OR (size_bytes > 0 AND size_bytes <= {MAX_DOCUMENT_BYTES})",
            name="ck_business_documents_size",
        ),
        Index("ix_business_documents_business", "business_id"),
        Index(
            "uq_business_documents_current",
            "business_id",
            "doc_type",
            unique=True,
            postgresql_where=text("officer_id IS NULL AND superseded_at IS NULL"),
            sqlite_where=text("officer_id IS NULL AND superseded_at IS NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    officer_id = Column(
        UUID(as_uuid=True), ForeignKey("business_officers.id", ondelete="RESTRICT"), nullable=True
    )
    doc_type = Column(String(64), nullable=False)  # Anchor's document type
    anchor_document_id = Column(String(64), nullable=True)
    file_ciphertext = Column(LargeBinary, nullable=True)
    text_value = Column(String(64), nullable=True)
    mime = Column(String(64), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    sha256 = Column(String(64), nullable=True)
    status = Column(
        String(16),
        nullable=False,
        default=BusinessDocumentStatus.missing.value,
        server_default="missing",
    )
    rejection_reason = Column(Text, nullable=True)
    superseded_at = Column(DateTime(timezone=True), nullable=True)
    uploaded_by_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )

    def __repr__(self) -> str:  # never the file or its text value
        return f"<BusinessDocument id={self.id} type={self.doc_type} status={self.status}>"
