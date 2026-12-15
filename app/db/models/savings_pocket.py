"""Savings pockets on our own ledger (savings pockets plan 4.2, option A).

A pocket is an earmark inside the user's one Anchor account, not an account
at Anchor: money "in" a pocket never leaves ``wallets.balance``. Its balance is
the part of the wallet the user has set aside for a goal, and
``wallets.pockets_total`` is the sum over the user's open pockets. Every write
goes through ``PocketService`` under the per user money lock, then the wallet
row lock, then the pocket row lock, in that order everywhere.

Colour, status and the entry kind are stored as short strings with CHECK
constraints (as ``transaction_facts`` does) rather than Postgres enum types, so
adding a colour later is a constraint swap, not an ``ALTER TYPE``.
"""

import uuid
from decimal import Decimal

from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Numeric, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import PocketColour, PocketStatus

POCKET_NAME_MIN = 2
POCKET_NAME_MAX = 30
# Hard ceiling on a target (₦100,000,000). The floor is a setting
# (``pocket_min_target``), so the database only refuses non positive targets.
POCKET_TARGET_MAX = Decimal("100000000.00")

_COLOURS = ", ".join(f"'{c.value}'" for c in PocketColour)
_STATUSES = ", ".join(f"'{s.value}'" for s in PocketStatus)


class SavingsPocket(Base, TimestampMixin):
    __tablename__ = "savings_pockets"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_savings_pockets_balance_non_negative"),
        CheckConstraint(
            f"target_amount > 0 AND target_amount <= {POCKET_TARGET_MAX}",
            name="ck_savings_pockets_target_range",
        ),
        CheckConstraint(
            f"length(name) >= {POCKET_NAME_MIN} AND length(name) <= {POCKET_NAME_MAX}",
            name="ck_savings_pockets_name_length",
        ),
        CheckConstraint(f"colour IN ({_COLOURS})", name="ck_savings_pockets_colour"),
        CheckConstraint(f"status IN ({_STATUSES})", name="ck_savings_pockets_status"),
        # A break in progress only exists on a pocket that has a lock, and its two
        # timestamps come together (free lock, 2026-12-15).
        CheckConstraint(
            "(lock_break_requested_at IS NULL AND lock_break_effective_at IS NULL) OR "
            "(lock_until IS NOT NULL AND lock_break_requested_at IS NOT NULL "
            "AND lock_break_effective_at IS NOT NULL "
            "AND lock_break_effective_at >= lock_break_requested_at)",
            name="ck_savings_pockets_lock_break",
        ),
        Index("ix_savings_pockets_user_status", "user_id", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # User text: never put it in ops alerts or logs next to the user id.
    name = Column(String(POCKET_NAME_MAX), nullable=False)
    target_amount = Column(Numeric(14, 2), nullable=False)
    colour = Column(String(8), nullable=False, default=PocketColour.violet.value)
    balance = Column(Numeric(14, 2), nullable=False, default=Decimal("0.00"), server_default="0")
    status = Column(
        String(8), nullable=False, default=PocketStatus.open.value, server_default="open"
    )
    # First time the balance reached the target; never cleared (decision P7).
    goal_reached_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    # Display only: the day the customer wants to reach the target by. It never
    # touches money.
    target_date = Column(Date, nullable=True)
    # Free lock (2026-12-15): the first calendar day (Africa/Lagos) on which the
    # money can be moved back. No fee, no penalty. A lock whose day has come, or
    # whose break has run its cooling period, is over (``pocket_lock.lock_state``).
    lock_until = Column(Date, nullable=True)
    # Break in progress: when it was asked and when the money becomes movable.
    lock_break_requested_at = Column(DateTime(timezone=True), nullable=True)
    lock_break_effective_at = Column(DateTime(timezone=True), nullable=True)
    # Pocket gaps (2026-12-15): when the "your money is ready" push for this lock
    # was claimed (one push per lock; cleared when the pocket is locked again),
    # and the earliest moment a new break may be asked after one was cancelled
    # (24 hours after the cancelled request: stops a break, cancel, break loop).
    lock_ready_notified_at = Column(DateTime(timezone=True), nullable=True)
    lock_break_next_at = Column(DateTime(timezone=True), nullable=True)
