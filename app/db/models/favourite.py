"""Favourite: one saved send target of one user (Timpbills person or bank account).

A ``timpbills`` favourite stores only the other user's id; the name and account
number are read live, so they follow the person and vanish when the person can
no longer receive. A ``bank`` favourite stores the account as the owner saw it
(name from the name enquiry, bank name from our bank list). Rows are private to
``user_id``: every query filters on it.
"""

import uuid

from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin

KIND_TIMPBILLS = "timpbills"
KIND_BANK = "bank"
MAX_FAVOURITES = 50


class Favourite(Base, TimestampMixin):
    __tablename__ = "favourites"
    __table_args__ = (
        CheckConstraint("kind IN ('timpbills', 'bank')", name="ck_favourite_kind"),
        CheckConstraint(
            "(kind = 'timpbills' AND counterparty_user_id IS NOT NULL AND bank_code IS NULL "
            "AND account_number IS NULL) OR "
            "(kind = 'bank' AND counterparty_user_id IS NULL AND bank_code IS NOT NULL "
            "AND account_number IS NOT NULL)",
            name="ck_favourite_shape",
        ),
        # One favourite per person / per account per user (idempotent POST).
        Index(
            "uq_favourite_user_person",
            "user_id",
            "counterparty_user_id",
            unique=True,
            postgresql_where=text("kind = 'timpbills'"),
            sqlite_where=text("kind = 'timpbills'"),
        ),
        Index(
            "uq_favourite_user_bank_account",
            "user_id",
            "bank_code",
            "account_number",
            unique=True,
            postgresql_where=text("kind = 'bank'"),
            sqlite_where=text("kind = 'bank'"),
        ),
        Index("ix_favourite_user_created", "user_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind = Column(String(16), nullable=False)
    counterparty_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    name = Column(String(120), nullable=False)
    account_number = Column(String(10), nullable=True)
    bank_code = Column(String(10), nullable=True)
    bank_name = Column(String(120), nullable=True)
