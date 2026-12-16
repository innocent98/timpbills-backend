"""ePIN packs: one row per purchased pack, image sealed at rest.

The image of a 10-card pack IS the recharge value, so it never sits in
``Transaction.meta`` (which is read on every list query, logged by tooling and
copied to admin views). ``ciphertext`` comes from ``core.sealed_bytes`` with the
transaction reference as associated data.
"""

import uuid

from sqlalchemy import Column, ForeignKey, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.db.base import Base
from app.db.mixins import TimestampMixin


class EpinPack(Base, TimestampMixin):
    __tablename__ = "epin_packs"
    __table_args__ = (
        UniqueConstraint("transaction_id", "idx", name="uq_epin_packs_tx_idx"),
        UniqueConstraint("transaction_id", "sogo_pack_id", name="uq_epin_packs_tx_pack"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    transaction_id = Column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    idx = Column(Integer, nullable=False)  # 0-based position within the order
    sogo_pack_id = Column(String(64), nullable=False)
    network = Column(String(16), nullable=False)
    denomination = Column(Integer, nullable=False)
    content_type = Column(String(32), nullable=False)
    ciphertext = Column(LargeBinary, nullable=False)
