"""Anchor NIP (bank) transfer outbox: one row per wallet-to-bank transfer.

The row is written with the ledger change, then walked through
sending -> pending -> successful / failed / reversed. ``failure_reason`` holds
an outcome code only, never a provider response body.
"""

import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func, text

from app.db.base import Base
from app.db.models._enums import NipStatus

__all__ = ["AnchorNipTransfer", "NipStatus"]


class AnchorNipTransfer(Base):
    __tablename__ = "anchor_nip_transfers"
    __table_args__ = (
        UniqueConstraint("transaction_id", name="uq_anchor_nip_transfers_transaction_id"),
        UniqueConstraint("base_reference", name="uq_anchor_nip_transfers_base_reference"),
        CheckConstraint("amount_kobo > 0", name="ck_nip_amount_positive"),
        CheckConstraint("fee_kobo >= 0", name="ck_nip_fee_non_negative"),
        CheckConstraint("levy_kobo >= 0", name="ck_nip_levy_non_negative"),
        Index("ix_nip_status_next_check", "status", "next_check_at"),
        Index(
            "uq_anchor_nip_transfers_anchor_transfer_id",
            "anchor_transfer_id",
            unique=True,
            postgresql_where=text("anchor_transfer_id IS NOT NULL"),
            sqlite_where=text("anchor_transfer_id IS NOT NULL"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fee_transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    levy_transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    counterparty_id = Column(
        UUID(as_uuid=True),
        ForeignKey("anchor_counterparties.id", ondelete="RESTRICT"),
        nullable=False,
    )
    amount_kobo = Column(BigInteger, nullable=False)
    fee_kobo = Column(BigInteger, nullable=False, default=0, server_default="0")
    levy_kobo = Column(BigInteger, nullable=False, default=0, server_default="0")
    base_reference = Column(String(64), nullable=False)
    last_attempt = Column(Integer, nullable=False, default=0, server_default="0")
    anchor_transfer_id = Column(String, nullable=True)
    status = Column(Enum(NipStatus, name="nip_status_enum"), nullable=False)
    failure_reason = Column(String(60), nullable=True)
    next_check_at = Column(DateTime(timezone=True), nullable=True)
    checks = Column(Integer, nullable=False, default=0, server_default="0")
    stuck_alerted_at = Column(DateTime(timezone=True), nullable=True)
    # NIBSS session id, stored when Anchor reports it (the NIP return guard
    # matches a credit that carries it).
    session_id = Column(String, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    settled_at = Column(DateTime(timezone=True), nullable=True)
