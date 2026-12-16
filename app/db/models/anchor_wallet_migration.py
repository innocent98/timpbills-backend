"""One row per user for the move of a Paystack-era balance to Anchor.

The unique ``user_id`` makes the migration script resumable and idempotent.
``amount_kobo`` is a snapshot of the mirror balance taken at staging.
``book_transfer_id`` is null for zero balances (nothing to move).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.models._enums import MigrationStatus

__all__ = ["AnchorWalletMigration", "MigrationStatus"]


class AnchorWalletMigration(Base):
    __tablename__ = "anchor_wallet_migrations"
    __table_args__ = (
        CheckConstraint("amount_kobo >= 0", name="ck_wallet_migration_amount_non_negative"),
        Index("ix_wallet_migration_status_created", "status", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    amount_kobo = Column(BigInteger, nullable=False)
    book_transfer_id = Column(
        UUID(as_uuid=True),
        ForeignKey("anchor_book_transfers.id", ondelete="RESTRICT"),
        nullable=True,
    )
    status = Column(
        Enum(MigrationStatus, name="migration_status_enum"),
        nullable=False,
        default=MigrationStatus.staged,
        server_default=MigrationStatus.staged.value,
    )
    # Failed balance checks so far (mismatch / negative). At the cap the status
    # becomes needs_ops.
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    notified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)
