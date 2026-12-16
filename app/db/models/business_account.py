"""A verified business's own Anchor CURRENT account mirror (business plan 4.2, B8).

Kept apart from ``wallets`` on purpose: no path credits business money to the
owner's personal wallet (Review Focus 3). ``balance`` only rises from
``business_ledger_entries`` (receive only, B9) and can never go negative.
``compliance_frozen_at`` marks a freeze WE placed at Anchor, so reactivation
lifts only our own freeze (Task B6).
"""

import uuid
from decimal import Decimal

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Numeric, String
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import BusinessAccountStatus, values_sql


class BusinessAccount(TimestampMixin, Base):
    __tablename__ = "business_accounts"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_business_accounts_balance_non_negative"),
        CheckConstraint(
            f"status IN ({values_sql(BusinessAccountStatus)})", name="ck_business_accounts_status"
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id = Column(
        UUID(as_uuid=True),
        ForeignKey("businesses.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    anchor_deposit_account_id = Column(String(64), nullable=False, unique=True)
    account_number_masked = Column(String(16), nullable=False)
    balance = Column(Numeric(14, 2), nullable=False, default=Decimal("0.00"), server_default="0")
    status = Column(
        String(8),
        nullable=False,
        default=BusinessAccountStatus.active.value,
        server_default="active",
    )
    compliance_frozen_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<BusinessAccount id={self.id} business_id={self.business_id} status={self.status}>"
