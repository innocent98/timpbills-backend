"""A business profile owned by one Timpbills user (business plan 4.2).

Receive only (B9): a verified business gets a ``business_accounts`` row and its
own ledger; nothing here ever touches ``wallets``. One open profile per owner
(B3): a partial unique index ignores ``closed`` and ``rejected`` rows, and the
30 day wait after a rejection is the service's rule (Task B3).

``tin_ciphertext`` is ``encrypt_pii`` output. ``industry`` is our own spelling;
the Anchor client maps it at the edge (Anchor's examples disagree with its enum).
"""

import uuid

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import (
    BusinessRegistrationType,
    BusinessRiskRating,
    BusinessStatus,
    BusinessVolumeBand,
    values_sql,
)

_JSON = JSON().with_variant(JSONB(), "postgresql")

# Statuses that free the owner to start another profile (B3).
FINISHED_STATUSES = (BusinessStatus.closed.value, BusinessStatus.rejected.value)
_OPEN_WHERE = "status NOT IN ('closed', 'rejected')"
# Kept in step with business_state.KYB_IN_FLIGHT (the sweeper's states).
_KYB_WHERE = "status IN ('kyb_submitted', 'awaiting_documents', 'kyb_manual_review')"


class Business(TimestampMixin, Base):
    __tablename__ = "businesses"
    __table_args__ = (
        CheckConstraint(f"status IN ({values_sql(BusinessStatus)})", name="ck_businesses_status"),
        CheckConstraint(
            f"registration_type IN ({values_sql(BusinessRegistrationType)})",
            name="ck_businesses_registration_type",
        ),
        CheckConstraint(
            f"risk_rating IN ({values_sql(BusinessRiskRating)})", name="ck_businesses_risk_rating"
        ),
        CheckConstraint(
            f"expected_monthly_volume IN ({values_sql(BusinessVolumeBand)})",
            name="ck_businesses_volume_band",
        ),
        CheckConstraint("merchant_epoch >= 0", name="ck_businesses_merchant_epoch"),
        Index(
            "uq_businesses_one_open_per_owner",
            "owner_user_id",
            unique=True,
            postgresql_where=text(_OPEN_WHERE),
            sqlite_where=text(_OPEN_WHERE),
        ),
        Index("ix_businesses_status", "status"),
        Index(
            "ix_businesses_kyb_sweep",
            "kyb_checked_at",
            postgresql_where=text(_KYB_WHERE),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    legal_name = Column(String(200), nullable=False)
    trading_name = Column(String(200), nullable=True)
    registration_type = Column(String(32), nullable=False)
    registration_number = Column(String(32), nullable=False)
    date_of_registration = Column(Date, nullable=False)
    industry = Column(String(64), nullable=False)
    description = Column(Text, nullable=False)
    website = Column(String(255), nullable=True)
    email_general = Column(String(255), nullable=False)
    email_support = Column(String(255), nullable=False)
    email_dispute = Column(String(255), nullable=False)
    phone = Column(String(20), nullable=False)
    registered_address = Column(_JSON, nullable=False)
    operating_address = Column(_JSON, nullable=False)
    tin_ciphertext = Column(Text, nullable=True)
    expected_monthly_volume = Column(String(16), nullable=False)
    status = Column(
        String(32), nullable=False, default=BusinessStatus.draft.value, server_default="draft"
    )
    risk_rating = Column(
        String(8), nullable=False, default=BusinessRiskRating.medium.value, server_default="medium"
    )
    risk_reasons = Column(_JSON, nullable=False, default=list, server_default=text("'[]'"))
    anchor_customer_id = Column(String(64), nullable=True, unique=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    # Task B4. Last time the KYB status was read from Anchor (webhook or sweep),
    # and what it said (``KybStatus``); a stale read older than the stamp is
    # never applied.
    kyb_checked_at = Column(DateTime(timezone=True), nullable=True)
    kyb_last_status = Column(String(32), nullable=True)
    # A send to Anchor in progress (a claim, never a lock held across calls).
    kyb_send_started_at = Column(DateTime(timezone=True), nullable=True)
    # Set before asking Anchor to create the customer: if it is set and there
    # is still no ``anchor_customer_id``, Anchor may hold a customer we never
    # heard back about, and nothing creates another until someone checks.
    anchor_create_attempted_at = Column(DateTime(timezone=True), nullable=True)
    next_review_at = Column(DateTime(timezone=True), nullable=True)
    # Task B5. Why the customer is asked for changes: codes from the neutral
    # list in ``business_review_reasons`` only (no screening or AML words).
    # Set by compliance or Anchor's "re-enter information", cleared on submit.
    review_reason_codes = Column(_JSON, nullable=False, default=list, server_default=text("'[]'"))
    # Task B7. Claim for opening the business account: set and committed
    # before the Anchor call, cleared after; a stale claim may be taken over.
    account_open_started_at = Column(DateTime(timezone=True), nullable=True)
    # Task B6. A suspension placed by compliance (only an admin lifts it; the
    # owner being suspended or closed is read live from ``users``).
    compliance_suspended_at = Column(DateTime(timezone=True), nullable=True)
    compliance_suspend_reason = Column(String(40), nullable=True)
    # The state to go back to when the last suspension ends.
    suspended_from = Column(String(32), nullable=True)
    # Bumped by a merchant QR reset (Task B8); old codes then resolve inactive.
    merchant_epoch = Column(SmallInteger, nullable=False, default=0, server_default="0")

    def __repr__(self) -> str:  # no contact details or TIN in logs
        return f"<Business id={self.id} status={self.status}>"
