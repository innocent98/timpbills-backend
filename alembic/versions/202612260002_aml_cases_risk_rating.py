"""AML Task 8: cases, case timeline, links, attachments, customer risk rating

``aml_case_events``, ``aml_case_attachments`` and ``user_risk_rating_events``
are append only: the trigger function is a frozen copy of
``app/db/models/_append_only.py`` (first created by 202612250001; CREATE OR
REPLACE keeps it identical, and downgrade leaves it to that revision).

Revision ID: 202612260002
Revises: 202612260001
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612260002"
down_revision = "202612260001"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_UUID = postgresql.UUID(as_uuid=True)

_STATUSES = ("open", "investigating", "pending_decision", "closed")
_PRIORITIES = ("low", "medium", "high")
_SOURCES = ("alert", "manual", "transfer_report", "anchor_request", "law_enforcement")
_DECISIONS = (
    "clear",
    "restrict",
    "suspend",
    "close_account",
    "file_str",
    "refer_to_anchor",
    "refer_to_authorities",
)
_LINK_TYPES = ("alert", "transaction", "report", "screening")
_EVENT_KINDS = (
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
_MIMES = ("application/pdf", "image/png", "image/jpeg")
_RATINGS = ("low", "medium", "high")
_RISK_SOURCES = ("manual", "screening", "case", "approval")
_MAX_BYTES = 5 * 1024 * 1024

_APPEND_ONLY = ("aml_case_events", "aml_case_attachments", "user_risk_rating_events")
_FN = "business_append_only_block"
_FN_SQL = f"""
CREATE OR REPLACE FUNCTION {_FN}() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION USING
        MESSAGE = TG_TABLE_NAME || ' is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""


def _in(column: str, values: tuple[str, ...], *, nullable: bool = False) -> str:
    listed = ", ".join(f"'{v}'" for v in values)
    clause = f"{column} IN ({listed})"
    return f"{column} IS NULL OR {clause}" if nullable else clause


def _admin(name: str, *, nullable: bool = True, ondelete: str = "RESTRICT") -> sa.Column:
    return sa.Column(
        name, _UUID, sa.ForeignKey("admin_users.id", ondelete=ondelete), nullable=nullable
    )


def _case_fk(nullable: bool = False) -> sa.Column:
    return sa.Column(
        "case_id", _UUID, sa.ForeignKey("aml_cases.id", ondelete="RESTRICT"), nullable=nullable
    )


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("aml_risk_rating", sa.String(8), nullable=False, server_default="low"),
    )
    op.create_check_constraint(
        "ck_users_aml_risk_rating", "users", _in("aml_risk_rating", _RATINGS)
    )

    op.create_table(
        "aml_cases",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("case_number", sa.String(20), nullable=False, unique=True),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("priority", sa.String(8), nullable=False, server_default="medium"),
        sa.Column("source", sa.String(20), nullable=False),
        _admin("assigned_to", ondelete="SET NULL"),
        _admin("opened_by"),
        sa.Column("sla_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision", sa.String(24), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        _admin("decided_by"),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "decision_approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("suspicion_formed_at", sa.DateTime(timezone=True), nullable=True),
        _admin("suspicion_formed_by"),
        sa.Column("str_reference", sa.String(64), nullable=True),
        sa.Column("str_filed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_aml_cases_status"),
        sa.CheckConstraint(_in("priority", _PRIORITIES), name="ck_aml_cases_priority"),
        sa.CheckConstraint(_in("source", _SOURCES), name="ck_aml_cases_source"),
        sa.CheckConstraint(
            _in("decision", _DECISIONS, nullable=True), name="ck_aml_cases_decision"
        ),
    )
    op.create_index("ix_aml_cases_status_due", "aml_cases", ["status", "sla_due_at"])
    op.create_index("ix_aml_cases_user", "aml_cases", ["user_id", "created_at"])
    op.create_index("ix_aml_cases_assigned", "aml_cases", ["assigned_to", "status"])

    op.create_table(
        "aml_case_events",
        sa.Column("id", _UUID, primary_key=True),
        _case_fk(),
        sa.Column("kind", sa.String(24), nullable=False),
        _admin("actor_id"),
        sa.Column("detail", _JSON, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("kind", _EVENT_KINDS), name="ck_aml_case_events_kind"),
    )
    op.create_index("ix_aml_case_events_case", "aml_case_events", ["case_id", "created_at"])

    op.create_table(
        "aml_case_links",
        sa.Column("id", _UUID, primary_key=True),
        _case_fk(),
        sa.Column("link_type", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=False),
        _admin("added_by"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("link_type", _LINK_TYPES), name="ck_aml_case_links_link_type"),
        sa.UniqueConstraint("case_id", "link_type", "target_id", name="uq_aml_case_links_target"),
    )
    op.create_index(
        "uq_aml_case_links_alert_once",
        "aml_case_links",
        ["target_id"],
        unique=True,
        postgresql_where=sa.text("link_type = 'alert'"),
    )

    op.create_table(
        "aml_case_attachments",
        sa.Column("id", _UUID, primary_key=True),
        _case_fk(),
        sa.Column("filename", sa.String(160), nullable=False),
        sa.Column("mime", sa.String(32), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("file_ciphertext", sa.LargeBinary(), nullable=False),
        _admin("uploaded_by", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("mime", _MIMES), name="ck_aml_case_attachments_mime"),
        sa.CheckConstraint(
            f"size_bytes > 0 AND size_bytes <= {_MAX_BYTES}", name="ck_aml_case_attachments_size"
        ),
    )
    op.create_index(
        "ix_aml_case_attachments_case", "aml_case_attachments", ["case_id", "created_at"]
    )

    op.create_table(
        "user_risk_rating_events",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("from_rating", sa.String(8), nullable=False),
        sa.Column("to_rating", sa.String(8), nullable=False),
        sa.Column("source", sa.String(12), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        _admin("actor_id"),
        _case_fk(nullable=True),
        sa.Column(
            "screening_result_id",
            _UUID,
            sa.ForeignKey("screening_results.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_in("from_rating", _RATINGS), name="ck_user_risk_rating_events_from"),
        sa.CheckConstraint(_in("to_rating", _RATINGS), name="ck_user_risk_rating_events_to"),
        sa.CheckConstraint(_in("source", _RISK_SOURCES), name="ck_user_risk_rating_events_source"),
    )
    op.create_index(
        "ix_user_risk_rating_events_user", "user_risk_rating_events", ["user_id", "created_at"]
    )

    op.execute(_FN_SQL)
    for table in _APPEND_ONLY:
        op.execute(
            f"CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {_FN}();"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {_FN}();"
        )


def downgrade() -> None:
    for table in _APPEND_ONLY:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_update_delete ON {table}")
    op.drop_table("user_risk_rating_events")
    op.drop_table("aml_case_attachments")
    op.drop_table("aml_case_links")
    op.drop_table("aml_case_events")
    op.drop_table("aml_cases")
    op.drop_constraint("ck_users_aml_risk_rating", "users", type_="check")
    op.drop_column("users", "aml_risk_rating")
