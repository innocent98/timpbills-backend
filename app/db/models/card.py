"""Virtual cards (plan 2026-12-10-virtual-cards, section 4.2).

Four tables:

- ``cards``: one per card we asked Anchor for. A user holds at most one live
  card (partial unique index, decision C4). **There is no column for a card
  number, CVV, expiry or PIN, and there never will be** (decision C7):
  ``test_card_model_has_no_secret_columns`` inspects every table here.
- ``card_transfers``: the outbox for money between the wallet and the card,
  the same shape and claim rules as ``anchor_book_transfers`` (amounts in
  integer kobo, our ``reference`` sent to Anchor as the idempotency key).
- ``card_payments``: a read model of Anchor's card payments. It never moves
  wallet money; amounts are converted from minor units to naira once.
- ``card_payment_reports``: "Report a problem" cases for support (C14).

A user freeze and a compliance freeze are two timestamps, not one state, so
lifting one never lifts the other (Review Focus 3).
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin

__all__ = [
    "CARD_STATUSES",
    "LIVE_CARD_STATUSES",
    "Card",
    "CardPayment",
    "CardPaymentReport",
    "CardTransfer",
]

# Section 4.1. ``terminated`` and ``failed`` are the only end states; every
# other status is a live card (one per user).
CARD_STATUSES = (
    "creating",
    "active",
    "frozen",
    "compliance_frozen",
    "terminating",
    "terminated",
    "failed",
)
LIVE_CARD_STATUSES = tuple(s for s in CARD_STATUSES if s not in ("terminated", "failed"))
CARD_TRANSFER_DIRECTIONS = ("fund", "unfund")
CARD_TRANSFER_STATUSES = ("pending", "submitted", "completed", "failed")
REPORT_REASONS = ("not_recognised", "not_received", "wrong_amount", "charged_twice", "other")
REPORT_STATUSES = ("open", "with_anchor", "resolved", "rejected")
OPEN_REPORT_STATUSES = ("open", "with_anchor")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Card(Base, TimestampMixin):
    __tablename__ = "cards"
    __table_args__ = (
        CheckConstraint(_in("status", CARD_STATUSES), name="ck_cards_status"),
        CheckConstraint("last4 IS NULL OR length(last4) = 4", name="ck_cards_last4"),
        UniqueConstraint("anchor_card_id", name="uq_cards_anchor_card_id"),
        UniqueConstraint("fee_transaction_id", name="uq_cards_fee_transaction_id"),
        UniqueConstraint("fee_refund_transaction_id", name="uq_cards_fee_refund_transaction_id"),
        Index(
            "uq_cards_one_live_per_user",
            "user_id",
            unique=True,
            postgresql_where=text("status NOT IN ('terminated', 'failed')"),
            sqlite_where=text("status NOT IN ('terminated', 'failed')"),
        ),
        Index("ix_cards_status_next_attempt", "status", "next_attempt_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    status = Column(String(20), nullable=False, default="creating")
    anchor_card_id = Column(String(64), nullable=True)
    anchor_customer_id = Column(String(64), nullable=False)
    deposit_account_id = Column(String(64), nullable=False)
    product_name = Column(String(64), nullable=False)
    currency = Column(String(3), nullable=False, default="NGN", server_default="NGN")
    brand = Column(String(20), nullable=True)
    last4 = Column(String(4), nullable=True)
    # BIN and last four at most ("506099******1234"); the client drops anything
    # that looks like a whole number before it gets here.
    masked_pan = Column(String(24), nullable=True)
    user_frozen_at = Column(DateTime(timezone=True), nullable=True)
    compliance_frozen_at = Column(DateTime(timezone=True), nullable=True)
    # ``<ErrorType>:<status>`` of the last failed compliance freeze; never a body.
    compliance_freeze_error = Column(String(120), nullable=True)
    fee_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    # Unique: the creation fee is refunded at most once (Review Focus 4).
    fee_refund_transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=True
    )
    balance_cached = Column(Numeric(14, 2), nullable=False, default=0, server_default="0")
    balance_checked_at = Column(DateTime(timezone=True), nullable=True)
    # Create sweeper bookkeeping (a 5xx or timeout on create is retried after a
    # lookup by description).
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(120), nullable=True)
    failure_reason = Column(String(60), nullable=True)
    activated_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    terminated_at = Column(DateTime(timezone=True), nullable=True)
    # Terminate (plan 4.3 path 5, Task C6): when the close began and why
    # (``user_request``, ``account_closed``, ``account_deletion``). The sweeper
    # retries the move back daily and alerts ops after 30 days.
    terminate_requested_at = Column(DateTime(timezone=True), nullable=True)
    terminate_reason = Column(String(40), nullable=True)
    # Task C8: a compliance freeze placed by an admin. The converge holds the
    # card while this is set, whatever the user's access state, so the daily
    # reconcile never lifts it. The reason is shown only to ``cards.freeze``.
    admin_hold_at = Column(DateTime(timezone=True), nullable=True)
    admin_hold_reason = Column(String(500), nullable=True)
    admin_hold_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    # An approved admin unfund waiting for the worker (cleared when it ran).
    admin_unfund_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def anchor_description(self) -> str:
        """What we send Anchor as the card description: our id, no personal data."""
        return f"tb:{self.id}"


class CardTransfer(Base, TimestampMixin):
    __tablename__ = "card_transfers"
    __table_args__ = (
        CheckConstraint(
            _in("direction", CARD_TRANSFER_DIRECTIONS), name="ck_card_transfers_direction"
        ),
        CheckConstraint(_in("status", CARD_TRANSFER_STATUSES), name="ck_card_transfers_status"),
        CheckConstraint("amount_kobo > 0", name="ck_card_transfers_amount_positive"),
        UniqueConstraint("reference", name="uq_card_transfers_reference"),
        UniqueConstraint("anchor_transfer_id", name="uq_card_transfers_anchor_transfer_id"),
        UniqueConstraint("transaction_id", name="uq_card_transfers_transaction_id"),
        Index("ix_card_transfers_status_next", "status", "next_attempt_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    card_id = Column(
        UUID(as_uuid=True), ForeignKey("cards.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    transaction_id = Column(
        UUID(as_uuid=True), ForeignKey("transactions.id", ondelete="RESTRICT"), nullable=False
    )
    direction = Column(String(8), nullable=False)
    status = Column(String(12), nullable=False, default="pending")
    amount_kobo = Column(BigInteger, nullable=False)
    reference = Column(String(64), nullable=False)
    anchor_transfer_id = Column(String(64), nullable=True)
    failure_reason = Column(String(60), nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(120), nullable=True)
    alerted_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class CardPayment(Base, TimestampMixin):
    __tablename__ = "card_payments"
    __table_args__ = (
        UniqueConstraint("anchor_payment_id", name="uq_card_payments_anchor_payment_id"),
        Index("ix_card_payments_card_date", "card_id", "transaction_date"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    card_id = Column(
        UUID(as_uuid=True), ForeignKey("cards.id", ondelete="RESTRICT"), nullable=False
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    anchor_payment_id = Column(String(64), nullable=False)
    # Anchor's own value, upper case (AUTHORIZED, SETTLED, VOIDED, REVERSED,
    # REFUND_REQUESTED, REFUNDED, DECLINED). Not constrained: a status Anchor
    # adds later must still be recorded, not rejected.
    status = Column(String(24), nullable=False)
    currency = Column(String(3), nullable=True)
    amount_authorized = Column(Numeric(14, 2), nullable=False)
    amount_settled = Column(Numeric(14, 2), nullable=True)
    amount_refunded = Column(Numeric(14, 2), nullable=True)
    amount_reversed = Column(Numeric(14, 2), nullable=True)
    merchant_name = Column(String(140), nullable=True)
    merchant_category_code = Column(String(8), nullable=True)
    merchant_country = Column(String(56), nullable=True)
    decline_reason = Column(String(60), nullable=True)
    transaction_date = Column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    last_event = Column(String(40), nullable=True)


class CardPaymentReport(Base, TimestampMixin):
    __tablename__ = "card_payment_reports"
    __table_args__ = (
        CheckConstraint(_in("reason", REPORT_REASONS), name="ck_card_reports_reason"),
        CheckConstraint(_in("status", REPORT_STATUSES), name="ck_card_reports_status"),
        # One open case per payment; a closed one can be reopened as a new row.
        Index(
            "uq_card_reports_one_open_per_payment",
            "card_payment_id",
            unique=True,
            postgresql_where=text("status IN ('open', 'with_anchor')"),
            sqlite_where=text("status IN ('open', 'with_anchor')"),
        ),
        Index("ix_card_reports_status_created", "status", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    card_payment_id = Column(
        UUID(as_uuid=True), ForeignKey("card_payments.id", ondelete="RESTRICT"), nullable=False
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reason = Column(String(20), nullable=False)
    note = Column(String(500), nullable=True)
    status = Column(String(12), nullable=False, default="open")
    resolution_note = Column(String(500), nullable=True)
    admin_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    resolved_at = Column(DateTime(timezone=True), nullable=True)
