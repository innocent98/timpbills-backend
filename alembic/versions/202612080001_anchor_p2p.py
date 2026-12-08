"""anchor p2p: transfer direction, counterparty columns, money requests, reports

Revision ID: 202612080001
Revises: 202612040001
Create Date: 2026-12-08 00:01:00.000000

"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "202612080001"
down_revision = "202612040001"
branch_labels = None
depends_on = None

_REQ_STATUS = ("pending", "paid", "declined", "cancelled", "expired")
_REPORT_REASON = ("wrong_person", "wrong_amount", "suspicious", "other")
_REPORT_STATUS = ("open", "resolved")

_ENUMS = (
    ("money_request_status_enum", _REQ_STATUS),
    ("transfer_report_reason_enum", _REPORT_REASON),
    ("transfer_report_status_enum", _REPORT_STATUS),
)

_CK = "ck_book_transfer_counterparty"
_CK_SQL = (
    "(direction <> 'transfer') OR "
    "(counterparty_user_id IS NOT NULL AND counterparty_user_id <> user_id)"
)


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        # ADD VALUE cannot run inside a transaction block on older Postgres,
        # so run it in autocommit.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'p2p_sent'")
            op.execute("ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'p2p_received'")
            op.execute("ALTER TYPE book_direction_enum ADD VALUE IF NOT EXISTS 'transfer'")
            op.execute("ALTER TYPE book_purpose_enum ADD VALUE IF NOT EXISTS 'p2p'")
        for name, values in _ENUMS:
            postgresql.ENUM(*values, name=name, create_type=True).create(bind, checkfirst=True)

    def col_type(name, values):
        if is_pg:
            return postgresql.ENUM(*values, name=name, create_type=False)
        return sa.String()

    uuid_t = postgresql.UUID(as_uuid=True)

    with op.batch_alter_table("anchor_book_transfers") as batch:
        batch.add_column(
            sa.Column(
                "counterparty_user_id",
                uuid_t,
                sa.ForeignKey("users.id", ondelete="RESTRICT"),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column(
                "recipient_transaction_id",
                uuid_t,
                sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
                nullable=True,
            )
        )
        batch.create_index(
            "ix_anchor_book_transfers_counterparty_user_id", ["counterparty_user_id"]
        )
        batch.create_check_constraint(_CK, _CK_SQL)

    op.create_table(
        "money_requests",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column(
            "requester_id",
            uuid_t,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "payee_id", uuid_t, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("narration", sa.Text(), nullable=True),
        sa.Column(
            "status",
            col_type("money_request_status_enum", _REQ_STATUS),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "pay_transaction_id",
            uuid_t,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "paid_transaction_id",
            uuid_t,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("requester_id <> payee_id", name="ck_money_request_not_self"),
        sa.CheckConstraint("amount > 0", name="ck_money_request_amount_positive"),
    )
    op.create_index("ix_money_requests_payee_status", "money_requests", ["payee_id", "status"])
    op.create_index(
        "ix_money_requests_requester_status", "money_requests", ["requester_id", "status"]
    )

    op.create_table(
        "transfer_reports",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column(
            "reporter_user_id",
            uuid_t,
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            uuid_t,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "money_request_id",
            uuid_t,
            sa.ForeignKey("money_requests.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "reason", col_type("transfer_report_reason_enum", _REPORT_REASON), nullable=False
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "status",
            col_type("transfer_report_status_enum", _REPORT_STATUS),
            nullable=False,
            server_default="open",
        ),
        sa.Column(
            "resolved_by",
            uuid_t,
            sa.ForeignKey("admin_users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "(transaction_id IS NOT NULL AND money_request_id IS NULL) OR "
            "(transaction_id IS NULL AND money_request_id IS NOT NULL)",
            name="ck_transfer_report_one_target",
        ),
    )
    open_where = sa.text("status = 'open'")
    op.create_index(
        "uq_transfer_report_open_tx",
        "transfer_reports",
        ["reporter_user_id", "transaction_id"],
        unique=True,
        postgresql_where=open_where,
        sqlite_where=open_where,
    )
    op.create_index(
        "uq_transfer_report_open_request",
        "transfer_reports",
        ["reporter_user_id", "money_request_id"],
        unique=True,
        postgresql_where=open_where,
        sqlite_where=open_where,
    )
    op.create_index("ix_transfer_reports_status", "transfer_reports", ["status"])


def downgrade() -> None:
    bind = op.get_bind()
    op.drop_index("ix_transfer_reports_status", table_name="transfer_reports")
    op.drop_index("uq_transfer_report_open_request", table_name="transfer_reports")
    op.drop_index("uq_transfer_report_open_tx", table_name="transfer_reports")
    op.drop_table("transfer_reports")
    op.drop_index("ix_money_requests_requester_status", table_name="money_requests")
    op.drop_index("ix_money_requests_payee_status", table_name="money_requests")
    op.drop_table("money_requests")
    with op.batch_alter_table("anchor_book_transfers") as batch:
        batch.drop_constraint(_CK, type_="check")
        batch.drop_index("ix_anchor_book_transfers_counterparty_user_id")
        batch.drop_column("recipient_transaction_id")
        batch.drop_column("counterparty_user_id")
    if bind.dialect.name == "postgresql":
        for name, values in _ENUMS:
            postgresql.ENUM(*values, name=name).drop(bind, checkfirst=True)
    # Postgres cannot drop enum values: 'p2p_sent', 'p2p_received', 'transfer' and
    # 'p2p' stay on their enums. Harmless once the app code is rolled back.
