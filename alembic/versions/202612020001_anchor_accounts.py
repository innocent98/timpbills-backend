"""anchor_accounts table, encrypted BVN/NIN columns, bvn_phone OTP purpose

Revision ID: 202612020001
Revises: 202611270001
Create Date: 2026-12-02 00:01:00.000000

"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612020001"
down_revision = "202611270001"
branch_labels = None
depends_on = None

_STATUS_VALUES = (
    "awaiting_bvn",
    "customer_pending",
    "kyc_pending",
    "phone_reverify",
    "kyc_rejected",
    "kyc_error",
    "account_pending",
    "number_pending",
    "active",
    "frozen",
)
# create_type=True copy is used only for explicit CREATE/DROP TYPE; the
# create_type=False copy is the column type (same pattern as 202607221200).
_STATUS_CREATE = postgresql.ENUM(
    *_STATUS_VALUES, name="anchor_account_status", create_type=True
)
_STATUS_COL = postgresql.ENUM(
    *_STATUS_VALUES, name="anchor_account_status", create_type=False
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _STATUS_CREATE.create(bind, checkfirst=True)
    status_type = _STATUS_COL if bind.dialect.name == "postgresql" else sa.String()

    op.create_table(
        "anchor_accounts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "status",
            status_type,
            nullable=False,
            server_default="awaiting_bvn",
        ),
        sa.Column("customer_id", sa.String(), nullable=True),
        sa.Column("deposit_account_id", sa.String(), nullable=True),
        sa.Column("account_number", sa.String(), nullable=True),
        sa.Column("account_name", sa.String(), nullable=True),
        sa.Column("bank_name", sa.String(), nullable=True),
        sa.Column("bank_code", sa.String(), nullable=True),
        sa.Column("first_name", sa.String(), nullable=True),
        sa.Column("last_name", sa.String(), nullable=True),
        sa.Column("middle_name", sa.String(), nullable=True),
        sa.Column("gender", sa.String(), nullable=True),
        sa.Column("address_line1", sa.String(), nullable=True),
        sa.Column("city", sa.String(), nullable=True),
        sa.Column("state", sa.String(), nullable=True),
        sa.Column("postal_code", sa.String(), nullable=True),
        sa.Column("kyc_phone", sa.String(), nullable=True),
        sa.Column("bvn_phone_ciphertext", sa.Text(), nullable=True),
        sa.Column("bvn_phone_masked", sa.String(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("kyc_submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", name="uq_anchor_accounts_user_id"),
        sa.UniqueConstraint("customer_id", name="uq_anchor_accounts_customer_id"),
        sa.UniqueConstraint(
            "deposit_account_id", name="uq_anchor_accounts_deposit_account_id"
        ),
    )

    op.add_column("users", sa.Column("bvn_ciphertext", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("bvn_bidx", sa.String(64), nullable=True))
    op.add_column("users", sa.Column("nin_ciphertext", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("nin_bidx", sa.String(64), nullable=True))
    op.add_column(
        "users", sa.Column("pii_purge_after", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index("ix_users_bvn_bidx", "users", ["bvn_bidx"], unique=True)
    op.create_index("ix_users_nin_bidx", "users", ["nin_bidx"], unique=True)

    op.add_column("kyc_records", sa.Column("id_ciphertext", sa.Text(), nullable=True))

    if bind.dialect.name == "postgresql":
        # Postgres requires ADD VALUE outside a transaction block.
        with op.get_context().autocommit_block():
            op.execute(
                "ALTER TYPE otp_purpose_enum ADD VALUE IF NOT EXISTS 'bvn_phone'"
            )


def downgrade() -> None:
    # Rows with the new purpose would raise LookupError on load once the enum
    # in the rolled-back code lacks `bvn_phone` (the DB enum value stays).
    op.execute("DELETE FROM otp_codes WHERE purpose = 'bvn_phone'")

    op.drop_column("kyc_records", "id_ciphertext")

    op.drop_index("ix_users_nin_bidx", table_name="users")
    op.drop_index("ix_users_bvn_bidx", table_name="users")
    op.drop_column("users", "pii_purge_after")
    op.drop_column("users", "nin_bidx")
    op.drop_column("users", "nin_ciphertext")
    op.drop_column("users", "bvn_bidx")
    op.drop_column("users", "bvn_ciphertext")

    op.drop_table("anchor_accounts")

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _STATUS_CREATE.drop(bind, checkfirst=True)
    # Note: the 'bvn_phone' value added to otp_purpose_enum stays; Postgres
    # cannot drop an enum value without recreating the type. Harmless once the
    # app code is rolled back.
