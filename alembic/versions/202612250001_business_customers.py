"""business customers: profiles, officers, documents, events, accounts, ledger

Business plan 2026-12-10 Task B1 (section 4.2). Every status column is VARCHAR
with a CHECK (not a native enum) so Anchor's lists can grow with one migration.
Three tables are append only (verification events, risk rating events, ledger
entries): a trigger refuses UPDATE, DELETE and TRUNCATE for every role.

The trigger SQL is a frozen copy of ``app/db/models/_append_only.py``.

Revision ID: 202612250001
Revises: 202612200003
Create Date: 2026-12-25 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612250001"
down_revision = "202612200003"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)
_JSONB = postgresql.JSONB()

_STATUSES = (
    "draft",
    "submitted",
    "in_review",
    "changes_requested",
    "rejected",
    "kyb_submitted",
    "awaiting_documents",
    "kyb_manual_review",
    "kyb_rejected",
    "verified",
    "active",
    "suspended",
    "under_review",
    "closed",
)
_REG_TYPES = (
    "Private_Incorporated",
    "Incorporated_Trustees",
    "Business_Name",
    "Free_Zone",
    "Gov",
    "Private_Incorporated_Gov",
    "Cooperative_Society",
    "Public_Incorporated",
)
_RATINGS = ("low", "medium", "high")
_BANDS = ("under_1m", "1m_to_10m", "10m_to_50m", "over_50m")
_ID_TYPES = ("DRIVERS_LICENSE", "VOTERS_CARD", "PASSPORT", "NATIONAL_ID", "NIN_SLIP")
_ID_CHECKS = ("not_run", "pending", "matched", "mismatch", "failed")
_SCREENING = ("not_run", "clear", "possible_match", "confirmed_match", "cleared_by_compliance")
_DOC_STATUSES = ("missing", "uploaded", "sent", "approved", "rejected")
_ACCOUNT_STATUSES = ("active", "frozen", "closed")
_ACTORS = ("user", "admin", "anchor", "system")

_APPEND_ONLY_TABLES = (
    "business_verification_events",
    "business_risk_rating_events",
    "business_ledger_entries",
)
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


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def upgrade() -> None:
    op.create_table(
        "businesses",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "owner_user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("legal_name", sa.String(200), nullable=False),
        sa.Column("trading_name", sa.String(200), nullable=True),
        sa.Column("registration_type", sa.String(32), nullable=False),
        sa.Column("registration_number", sa.String(32), nullable=False),
        sa.Column("date_of_registration", sa.Date(), nullable=False),
        sa.Column("industry", sa.String(64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("website", sa.String(255), nullable=True),
        sa.Column("email_general", sa.String(255), nullable=False),
        sa.Column("email_support", sa.String(255), nullable=False),
        sa.Column("email_dispute", sa.String(255), nullable=False),
        sa.Column("phone", sa.String(20), nullable=False),
        sa.Column("registered_address", _JSONB, nullable=False),
        sa.Column("operating_address", _JSONB, nullable=False),
        sa.Column("tin_ciphertext", sa.Text(), nullable=True),
        sa.Column("expected_monthly_volume", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="draft"),
        sa.Column("risk_rating", sa.String(8), nullable=False, server_default="medium"),
        sa.Column("risk_reasons", _JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("anchor_customer_id", sa.String(64), nullable=True, unique=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_review_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("merchant_epoch", sa.SmallInteger(), nullable=False, server_default="0"),
        *_timestamps(),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_businesses_status"),
        sa.CheckConstraint(
            _in("registration_type", _REG_TYPES), name="ck_businesses_registration_type"
        ),
        sa.CheckConstraint(_in("risk_rating", _RATINGS), name="ck_businesses_risk_rating"),
        sa.CheckConstraint(
            _in("expected_monthly_volume", _BANDS), name="ck_businesses_volume_band"
        ),
        sa.CheckConstraint("merchant_epoch >= 0", name="ck_businesses_merchant_epoch"),
    )
    op.create_index(
        "uq_businesses_one_open_per_owner",
        "businesses",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('closed', 'rejected')"),
    )
    op.create_index("ix_businesses_status", "businesses", ["status"])

    op.create_table(
        "business_officers",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("is_director", sa.Boolean(), nullable=False),
        sa.Column("is_owner", sa.Boolean(), nullable=False),
        sa.Column("first_name", sa.String(100), nullable=False),
        sa.Column("middle_name", sa.String(100), nullable=True),
        sa.Column("last_name", sa.String(100), nullable=False),
        sa.Column("maiden_name", sa.String(100), nullable=True),
        sa.Column("date_of_birth", sa.Date(), nullable=False),
        sa.Column("nationality", sa.String(2), nullable=False),
        sa.Column("title", sa.String(64), nullable=True),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("phone", sa.String(20), nullable=True),
        sa.Column("address", _JSONB, nullable=True),
        sa.Column("bvn_ciphertext", sa.Text(), nullable=False),
        sa.Column("bvn_bidx", sa.String(64), nullable=False),
        sa.Column("bvn_last4", sa.String(4), nullable=False),
        sa.Column("id_type", sa.String(16), nullable=False),
        sa.Column("id_number_ciphertext", sa.Text(), nullable=False),
        sa.Column("id_number_last4", sa.String(4), nullable=False),
        sa.Column("nin_ciphertext", sa.Text(), nullable=True),
        sa.Column("nin_bidx", sa.String(64), nullable=True),
        sa.Column("nin_last4", sa.String(4), nullable=True),
        sa.Column("percentage_owned", sa.Numeric(5, 2), nullable=True),
        sa.Column("anchor_officer_id", sa.String(64), nullable=True),
        sa.Column("identity_check", sa.String(16), nullable=False, server_default="not_run"),
        sa.Column("screening", sa.String(24), nullable=False, server_default="not_run"),
        sa.Column("is_pep", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("is_director OR is_owner", name="ck_business_officers_has_role"),
        sa.CheckConstraint(
            "percentage_owned IS NULL OR (percentage_owned >= 0 AND percentage_owned <= 100)",
            name="ck_business_officers_percentage",
        ),
        sa.CheckConstraint(_in("id_type", _ID_TYPES), name="ck_business_officers_id_type"),
        sa.CheckConstraint(
            _in("identity_check", _ID_CHECKS), name="ck_business_officers_identity_check"
        ),
        sa.CheckConstraint(_in("screening", _SCREENING), name="ck_business_officers_screening"),
    )
    op.create_index("ix_business_officers_business", "business_officers", ["business_id"])
    op.create_index("ix_business_officers_bvn_bidx", "business_officers", ["bvn_bidx"])
    op.create_index("ix_business_officers_nin_bidx", "business_officers", ["nin_bidx"])

    op.create_table(
        "business_documents",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "officer_id",
            _UUID,
            sa.ForeignKey("business_officers.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("doc_type", sa.String(64), nullable=False),
        sa.Column("anchor_document_id", sa.String(64), nullable=True),
        sa.Column("file_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("text_value", sa.String(64), nullable=True),
        sa.Column("mime", sa.String(64), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="missing"),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column(
            "uploaded_by_user_id",
            _UUID,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        *_timestamps(),
        sa.CheckConstraint(_in("status", _DOC_STATUSES), name="ck_business_documents_status"),
        sa.CheckConstraint(
            "file_ciphertext IS NULL OR text_value IS NULL",
            name="ck_business_documents_file_or_text",
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR (size_bytes > 0 AND size_bytes <= 10485760)",
            name="ck_business_documents_size",
        ),
    )
    op.create_index("ix_business_documents_business", "business_documents", ["business_id"])

    op.create_table(
        "business_verification_events",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("actor_type", sa.String(8), nullable=False),
        sa.Column(
            "actor_user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
        ),
        sa.Column(
            "actor_admin_id",
            _UUID,
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("reason_code", sa.String(48), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            _in("from_status", _STATUSES, nullable=True),
            name="ck_business_verification_events_from",
        ),
        sa.CheckConstraint(_in("to_status", _STATUSES), name="ck_business_verification_events_to"),
        sa.CheckConstraint(
            _in("actor_type", _ACTORS), name="ck_business_verification_events_actor"
        ),
    )
    op.create_index(
        "ix_business_verification_events_business",
        "business_verification_events",
        ["business_id", "created_at"],
    )

    op.create_table(
        "business_risk_rating_events",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("from_rating", sa.String(8), nullable=True),
        sa.Column("to_rating", sa.String(8), nullable=False),
        sa.Column("reasons", _JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("actor_type", sa.String(8), nullable=False),
        sa.Column(
            "actor_admin_id",
            _UUID,
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        _created_at(),
        sa.CheckConstraint(
            _in("from_rating", _RATINGS, nullable=True), name="ck_business_risk_rating_events_from"
        ),
        sa.CheckConstraint(_in("to_rating", _RATINGS), name="ck_business_risk_rating_events_to"),
        sa.CheckConstraint(_in("actor_type", _ACTORS), name="ck_business_risk_rating_events_actor"),
    )
    op.create_index(
        "ix_business_risk_rating_events_business",
        "business_risk_rating_events",
        ["business_id", "created_at"],
    )

    op.create_table(
        "business_accounts",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_id",
            _UUID,
            sa.ForeignKey("businesses.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("anchor_deposit_account_id", sa.String(64), nullable=False, unique=True),
        sa.Column("account_number_masked", sa.String(16), nullable=False),
        sa.Column("balance", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("status", sa.String(8), nullable=False, server_default="active"),
        sa.Column("compliance_frozen_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("balance >= 0", name="ck_business_accounts_balance_non_negative"),
        sa.CheckConstraint(_in("status", _ACCOUNT_STATUSES), name="ck_business_accounts_status"),
    )

    op.create_table(
        "business_ledger_entries",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "business_account_id",
            _UUID,
            sa.ForeignKey("business_accounts.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("direction", sa.String(4), nullable=False, server_default="in"),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column(
            "payer_user_id", _UUID, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
        ),
        sa.Column(
            "payer_transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
            unique=True,
        ),
        sa.Column("anchor_transfer_id", sa.String(64), nullable=True, unique=True),
        _created_at(),
        sa.CheckConstraint("direction = 'in'", name="ck_business_ledger_entries_receive_only"),
        sa.CheckConstraint("amount > 0", name="ck_business_ledger_entries_amount_positive"),
        sa.CheckConstraint("source IN ('merchant_qr')", name="ck_business_ledger_entries_source"),
    )
    op.create_index(
        "ix_business_ledger_entries_account",
        "business_ledger_entries",
        ["business_account_id", "created_at"],
    )

    op.execute(_FN_SQL)
    for table in _APPEND_ONLY_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_no_update_delete BEFORE UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {_FN}();"
        )
        op.execute(
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {_FN}();"
        )


def downgrade() -> None:
    # Plan section 9: the downgrade only while no business exists. Dropping the
    # tables would otherwise destroy KYB records and a money ledger.
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM businesses")).scalar()
    if count:
        raise RuntimeError(f"{count} business profile(s) exist; this downgrade would destroy them")
    for table in _APPEND_ONLY_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_update_delete ON {table}")
    op.execute(f"DROP FUNCTION IF EXISTS {_FN}()")
    op.drop_index("ix_business_ledger_entries_account", table_name="business_ledger_entries")
    op.drop_table("business_ledger_entries")
    op.drop_table("business_accounts")
    op.drop_index(
        "ix_business_risk_rating_events_business", table_name="business_risk_rating_events"
    )
    op.drop_table("business_risk_rating_events")
    op.drop_index(
        "ix_business_verification_events_business", table_name="business_verification_events"
    )
    op.drop_table("business_verification_events")
    op.drop_index("ix_business_documents_business", table_name="business_documents")
    op.drop_table("business_documents")
    op.drop_index("ix_business_officers_nin_bidx", table_name="business_officers")
    op.drop_index("ix_business_officers_bvn_bidx", table_name="business_officers")
    op.drop_index("ix_business_officers_business", table_name="business_officers")
    op.drop_table("business_officers")
    op.drop_index("ix_businesses_status", table_name="businesses")
    op.drop_index("uq_businesses_one_open_per_owner", table_name="businesses")
    op.drop_table("businesses")
