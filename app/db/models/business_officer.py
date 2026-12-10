"""A director or owner of a business (business plan 4.2 and 4.3).

Identity numbers (BVN, ID number, NIN) are stored only as ``encrypt_pii``
ciphertext, a ``blind_index`` where we need to compare, and the last four for
display. The ID document number has no blind index on purpose: nothing looks an
officer up by it (BVN and NIN are the match keys). Nothing on this model returns
or logs a full number: ``__repr__`` and ``audit_view`` show masks only (Review Focus 4). Write them with ``set_bvn``,
``set_id_number`` and ``set_nin``; never assign the columns directly.
"""

import uuid
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.pii_crypto import blind_index, encrypt_pii
from app.db.base import Base
from app.db.mixins import TimestampMixin
from app.db.models._enums import (
    OfficerIdentityCheck,
    OfficerIdType,
    OfficerScreening,
    values_sql,
)

_JSON = JSON().with_variant(JSONB(), "postgresql")
_MASK = "****"


def mask_last4(last4: str | None) -> str | None:
    return f"{_MASK}{last4}" if last4 else None


def _required(value: str, *, field: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field} is empty")
    return cleaned


class BusinessOfficer(TimestampMixin, Base):
    __tablename__ = "business_officers"
    __table_args__ = (
        CheckConstraint("is_director OR is_owner", name="ck_business_officers_has_role"),
        CheckConstraint(
            "percentage_owned IS NULL OR (percentage_owned >= 0 AND percentage_owned <= 100)",
            name="ck_business_officers_percentage",
        ),
        CheckConstraint(
            f"id_type IN ({values_sql(OfficerIdType)})", name="ck_business_officers_id_type"
        ),
        CheckConstraint(
            f"identity_check IN ({values_sql(OfficerIdentityCheck)})",
            name="ck_business_officers_identity_check",
        ),
        CheckConstraint(
            f"screening IN ({values_sql(OfficerScreening)})", name="ck_business_officers_screening"
        ),
        Index("ix_business_officers_business", "business_id"),
        Index("ix_business_officers_bvn_bidx", "bvn_bidx"),
        Index("ix_business_officers_nin_bidx", "nin_bidx"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id = Column(
        UUID(as_uuid=True), ForeignKey("businesses.id", ondelete="RESTRICT"), nullable=False
    )
    # Set when the officer is a Timpbills user; always set for the owner (B4).
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    is_director = Column(Boolean, nullable=False, default=False)
    is_owner = Column(Boolean, nullable=False, default=False)
    first_name = Column(String(100), nullable=False)
    middle_name = Column(String(100), nullable=True)
    last_name = Column(String(100), nullable=False)
    maiden_name = Column(String(100), nullable=True)
    date_of_birth = Column(Date, nullable=False)
    nationality = Column(String(2), nullable=False)  # ISO 3166 alpha 2
    title = Column(String(64), nullable=True)
    email = Column(String(255), nullable=True)
    phone = Column(String(20), nullable=True)
    address = Column(_JSON, nullable=True)
    bvn_ciphertext = Column(Text, nullable=False)
    bvn_bidx = Column(String(64), nullable=False)
    bvn_last4 = Column(String(4), nullable=False)
    id_type = Column(String(16), nullable=False)
    id_number_ciphertext = Column(Text, nullable=False)
    id_number_last4 = Column(String(4), nullable=False)
    nin_ciphertext = Column(Text, nullable=True)
    nin_bidx = Column(String(64), nullable=True)
    nin_last4 = Column(String(4), nullable=True)
    percentage_owned = Column(Numeric(5, 2), nullable=True)
    # Anchor takes one role per officer entry, so a person who is both a
    # director and an owner is sent twice (Task B4, K2 open). One column per
    # role: ``anchor_officer_id`` is always the DIRECTOR entry and
    # ``anchor_owner_officer_id`` always the OWNER entry; a role change is a
    # remove plus an add, never an update across roles.
    anchor_officer_id = Column(String(64), nullable=True)
    anchor_owner_officer_id = Column(String(64), nullable=True)
    identity_check = Column(
        String(16),
        nullable=False,
        default=OfficerIdentityCheck.not_run.value,
        server_default="not_run",
    )
    screening = Column(
        String(24), nullable=False, default=OfficerScreening.not_run.value, server_default="not_run"
    )
    is_pep = Column(Boolean, nullable=False, default=False, server_default=false())
    removed_at = Column(DateTime(timezone=True), nullable=True)

    # ── identity numbers: write only ───────────────────────────────────

    def set_bvn(self, bvn: str) -> None:
        value = _required(bvn, field="bvn")
        self.bvn_ciphertext = encrypt_pii(value)
        self.bvn_bidx = blind_index(value)
        self.bvn_last4 = value[-4:]

    def set_id_number(self, id_type: OfficerIdType | str, number: str) -> None:
        value = _required(number, field="id_number")
        self.id_type = OfficerIdType(id_type).value
        self.id_number_ciphertext = encrypt_pii(value)
        self.id_number_last4 = value[-4:]

    def set_nin(self, nin: str | None) -> None:
        if nin is None:
            self.nin_ciphertext = None
            self.nin_bidx = None
            self.nin_last4 = None
            return
        value = _required(nin, field="nin")
        self.nin_ciphertext = encrypt_pii(value)
        self.nin_bidx = blind_index(value)
        self.nin_last4 = value[-4:]

    # ── safe views ─────────────────────────────────────────────────────

    @property
    def roles(self) -> list[str]:
        return [r for r, on in (("director", self.is_director), ("owner", self.is_owner)) if on]

    def audit_view(self) -> dict[str, Any]:
        """What an audit ``before``/``after`` or an admin screen may hold: masks only."""
        return {
            "id": str(self.id) if self.id else None,
            "roles": self.roles,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "nationality": self.nationality,
            "percentage_owned": (
                str(self.percentage_owned) if self.percentage_owned is not None else None
            ),
            "bvn": mask_last4(self.bvn_last4),
            "id_type": self.id_type,
            "id_number": mask_last4(self.id_number_last4),
            "nin": mask_last4(self.nin_last4),
            "identity_check": self.identity_check,
            "screening": self.screening,
            "is_pep": bool(self.is_pep),
            "removed": self.removed_at is not None,
        }

    def __repr__(self) -> str:
        return f"<BusinessOfficer id={self.id} business_id={self.business_id} roles={self.roles}>"
