"""AML cases (AML plan 4.4, Task 8).

``alert -> case -> investigate -> decision``. A case is about one customer.
Notes live in ``admin_notes`` (``target_type='case'``, append only). The case
timeline (``aml_case_events``), the attachments and the customer risk rating
history are append only too: Postgres refuses UPDATE, DELETE and TRUNCATE
(``_append_only``). Attachments are stored sealed (AES-GCM, owner bound).

Everything here is internal and never shown to the customer (tipping off).
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.db.base import Base
from app.db.models._append_only import make_append_only

_JSON = JSON().with_variant(JSONB(), "postgresql")

CASE_STATUSES = ("open", "investigating", "pending_decision", "closed")
CASE_OPEN_STATUSES = ("open", "investigating", "pending_decision")
CASE_PRIORITIES = ("low", "medium", "high")
CASE_SOURCES = ("alert", "manual", "transfer_report", "anchor_request", "law_enforcement")
CASE_DECISIONS = (
    "clear",
    "restrict",
    "suspend",
    "close_account",
    "file_str",
    "refer_to_anchor",
    "refer_to_authorities",
)
CASE_LINK_TYPES = ("alert", "transaction", "report", "screening")
CASE_EVENT_KINDS = (
    "opened",
    "updated",
    "linked",
    "note",
    "attachment",
    "attachment_download",
    "suspicion_formed",
    "decision",
    "str_filed",
)
RISK_RATINGS = ("low", "medium", "high")
RISK_SOURCES = ("manual", "screening", "case", "approval")

ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024
ATTACHMENT_MIMES = ("application/pdf", "image/png", "image/jpeg")
RETENTION_YEARS = 7  # N11


def _now() -> datetime:
    return datetime.now(UTC)


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def attachment_seal_owner(attachment_id) -> str:
    """Bound into the AES-GCM associated data: a blob copied onto another
    attachment row fails to open."""
    return f"aml_case_attachment:{attachment_id}"


class AmlCase(Base):
    __tablename__ = "aml_cases"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(CASE_STATUSES)})", name="ck_aml_cases_status"),
        CheckConstraint(f"priority IN ({_in(CASE_PRIORITIES)})", name="ck_aml_cases_priority"),
        CheckConstraint(f"source IN ({_in(CASE_SOURCES)})", name="ck_aml_cases_source"),
        CheckConstraint(
            f"decision IS NULL OR decision IN ({_in(CASE_DECISIONS)})",
            name="ck_aml_cases_decision",
        ),
        Index("ix_aml_cases_status_due", "status", "sla_due_at"),
        Index("ix_aml_cases_user", "user_id", "created_at"),
        Index("ix_aml_cases_assigned", "assigned_to", "status"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    case_number = Column(String(20), nullable=False, unique=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    status = Column(String(20), nullable=False, default="open", server_default="open")
    priority = Column(String(8), nullable=False, default="medium", server_default="medium")
    source = Column(String(20), nullable=False)
    assigned_to = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True
    )
    opened_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    sla_due_at = Column(DateTime(timezone=True), nullable=True)
    decision = Column(String(24), nullable=True)
    decision_reason = Column(Text, nullable=True)
    decided_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    decided_at = Column(DateTime(timezone=True), nullable=True)
    # ``close_account`` goes through the 4.1 approval: the approval it opened.
    decision_approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="SET NULL"), nullable=True
    )
    # The STR clock (24 hours, plan 4.5) starts here.
    suspicion_formed_at = Column(DateTime(timezone=True), nullable=True)
    suspicion_formed_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    str_reference = Column(String(64), nullable=True)
    str_filed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    retain_until = Column(DateTime(timezone=True), nullable=True)


class AmlCaseEvent(Base):
    """The case timeline. Append only: decisions and state changes are never
    rewritten (plan 4.4, Audit)."""

    __tablename__ = "aml_case_events"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_in(CASE_EVENT_KINDS)})", name="ck_aml_case_events_kind"),
        Index("ix_aml_case_events_case", "case_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    case_id = Column(
        UUID(as_uuid=True), ForeignKey("aml_cases.id", ondelete="RESTRICT"), nullable=False
    )
    kind = Column(String(24), nullable=False)
    actor_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    detail = Column(_JSON, nullable=False, default=dict, server_default=text("'{}'"))
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class AmlCaseLink(Base):
    """Alerts, transactions, transfer reports and screening rows linked to a
    case. An alert belongs to one case only."""

    __tablename__ = "aml_case_links"
    __table_args__ = (
        CheckConstraint(
            f"link_type IN ({_in(CASE_LINK_TYPES)})", name="ck_aml_case_links_link_type"
        ),
        UniqueConstraint("case_id", "link_type", "target_id", name="uq_aml_case_links_target"),
        Index(
            "uq_aml_case_links_alert_once",
            "target_id",
            unique=True,
            postgresql_where=text("link_type = 'alert'"),
            sqlite_where=text("link_type = 'alert'"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    case_id = Column(
        UUID(as_uuid=True), ForeignKey("aml_cases.id", ondelete="RESTRICT"), nullable=False
    )
    link_type = Column(String(16), nullable=False)
    target_id = Column(String(64), nullable=False)
    added_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class AmlCaseAttachment(Base):
    """A file for a case: PDF, PNG or JPG, 5 MB at most, sealed at rest
    (N13). Append only; a download is an audited action."""

    __tablename__ = "aml_case_attachments"
    __table_args__ = (
        CheckConstraint(f"mime IN ({_in(ATTACHMENT_MIMES)})", name="ck_aml_case_attachments_mime"),
        CheckConstraint(
            f"size_bytes > 0 AND size_bytes <= {ATTACHMENT_MAX_BYTES}",
            name="ck_aml_case_attachments_size",
        ),
        Index("ix_aml_case_attachments_case", "case_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    case_id = Column(
        UUID(as_uuid=True), ForeignKey("aml_cases.id", ondelete="RESTRICT"), nullable=False
    )
    filename = Column(String(160), nullable=False)
    mime = Column(String(32), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    sha256 = Column(String(64), nullable=False)
    file_ciphertext = Column(LargeBinary, nullable=False)
    uploaded_by = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class UserRiskRatingEvent(Base):
    """Every change of a customer's AML risk rating (Baseline 5.4). Append
    only. ``approval_id`` is set when lowering a high rating went through a
    second person."""

    __tablename__ = "user_risk_rating_events"
    __table_args__ = (
        CheckConstraint(
            f"from_rating IN ({_in(RISK_RATINGS)})", name="ck_user_risk_rating_events_from"
        ),
        CheckConstraint(
            f"to_rating IN ({_in(RISK_RATINGS)})", name="ck_user_risk_rating_events_to"
        ),
        CheckConstraint(
            f"source IN ({_in(RISK_SOURCES)})", name="ck_user_risk_rating_events_source"
        ),
        Index("ix_user_risk_rating_events_user", "user_id", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    from_rating = Column(String(8), nullable=False)
    to_rating = Column(String(8), nullable=False)
    source = Column(String(12), nullable=False)
    reason = Column(Text, nullable=False)
    actor_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="RESTRICT"), nullable=True
    )
    # RESTRICT, never SET NULL: a SET NULL would be an UPDATE of an append
    # only row, which the trigger refuses.
    case_id = Column(
        UUID(as_uuid=True), ForeignKey("aml_cases.id", ondelete="RESTRICT"), nullable=True
    )
    screening_result_id = Column(
        UUID(as_uuid=True), ForeignKey("screening_results.id", ondelete="RESTRICT"), nullable=True
    )
    approval_id = Column(
        UUID(as_uuid=True), ForeignKey("admin_approvals.id", ondelete="RESTRICT"), nullable=True
    )
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)


make_append_only(AmlCaseEvent.__table__)
make_append_only(AmlCaseAttachment.__table__)
make_append_only(UserRiskRatingEvent.__table__)
