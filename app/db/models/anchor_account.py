"""Anchor BaaS account-opening state (one row per user).

Holds the Anchor customer and deposit account identifiers plus the state
machine position. The BVN and NIN themselves live encrypted on `users`; the
BVN-record phone returned by Dojah is held encrypted here until the user
re-verifies it.
"""
import enum
import uuid

from sqlalchemy import Column, DateTime, Enum, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.db.base import Base
from app.db.mixins import TimestampMixin


class AnchorAccountStatus(str, enum.Enum):
    awaiting_bvn = "awaiting_bvn"
    customer_pending = "customer_pending"
    kyc_pending = "kyc_pending"
    phone_reverify = "phone_reverify"
    kyc_rejected = "kyc_rejected"
    kyc_error = "kyc_error"
    account_pending = "account_pending"
    number_pending = "number_pending"
    active = "active"
    frozen = "frozen"


class AnchorAccount(Base, TimestampMixin):
    __tablename__ = "anchor_accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    status = Column(
        Enum(AnchorAccountStatus, name="anchor_account_status"),
        nullable=False,
        default=AnchorAccountStatus.awaiting_bvn,
        server_default=AnchorAccountStatus.awaiting_bvn.value,
    )
    customer_id = Column(String, nullable=True, unique=True)
    deposit_account_id = Column(String, nullable=True, unique=True)
    account_number = Column(String, nullable=True)
    account_name = Column(String, nullable=True)
    bank_name = Column(String, nullable=True)
    bank_code = Column(String, nullable=True)

    # Identity sent to Anchor (from the BVN record when known), kept on the row.
    first_name = Column(String, nullable=True)
    last_name = Column(String, nullable=True)
    middle_name = Column(String, nullable=True)
    gender = Column(String, nullable=True)  # "Male" | "Female"

    address_line1 = Column(String, nullable=True)
    city = Column(String, nullable=True)
    state = Column(String, nullable=True)
    postal_code = Column(String, nullable=True)

    # Phone sent to Anchor, local format (0XXXXXXXXXX).
    kyc_phone = Column(String, nullable=True)
    # BVN-record phone from Dojah, encrypted with encrypt_pii.
    bvn_phone_ciphertext = Column(Text, nullable=True)
    bvn_phone_masked = Column(String, nullable=True)

    # Where the user's stored BVN came from: "l5" = retyped at activation (no
    # selfie), null = the phase 2 KYC path. Only "l5" BVNs are released on an
    # Anchor rejection so the user can retry with the right one.
    bvn_source = Column(String, nullable=True)
    l5_reentries = Column(Integer, nullable=False, default=0, server_default="0")

    rejection_reason = Column(Text, nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(Text, nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    # In-flight claim: while in the future, one advance owns the row and every
    # other advance returns it unchanged.
    lease_until = Column(DateTime(timezone=True), nullable=True)
    # When tier-2 verification was last submitted; bounds how long we wait for
    # Anchor to start it.
    kyc_submitted_at = Column(DateTime(timezone=True), nullable=True)

    # When the balance reconciler last compared this account to the mirror.
    reconciled_at = Column(DateTime(timezone=True), nullable=True, index=True)
    # AML Task 5b: set only when WE froze the account because the user was
    # suspended or closed; we only ever unfreeze accounts we froze.
    compliance_frozen_at = Column(DateTime(timezone=True), nullable=True)
    compliance_freeze_error = Column(String(64), nullable=True)

    user = relationship("User", back_populates="anchor_account")
