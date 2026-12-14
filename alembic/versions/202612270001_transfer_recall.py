"""AML Task 9: erroneous transfer recall

``transfer_reports`` gains two statuses and the recall columns; "one open
report per target" now means "not resolved". New ``transfer_reversals`` with a
partial unique index: one live forced reversal per transfer.

Downgrade refuses while any reversal exists: the rows are the only link between
a returned amount and the transfer it reversed. The new enum values stay
(Postgres cannot drop one).

Revision ID: 202612270001
Revises: 202612250007
Create Date: 2026-12-14
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.utils.business_hours import add_business_hours

revision = "202612270001"
down_revision = "202612250007"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)
_SLA_HOURS = 4
_CODES = (
    "returned_by_recipient",
    "no_action",
    "refunded_by_us",
    "forced_reversal",
    "referred_to_anchor",
    "referred_to_authorities",
    "duplicate",
)
_OPEN_INDEXES = (
    ("uq_transfer_report_open_tx", "transaction_id"),
    ("uq_transfer_report_open_request", "money_request_id"),
)
# (column, type, referenced table)
_COLUMNS = (
    ("disputed_amount", sa.Numeric(14, 2), None),
    ("assigned_to", _UUID, "admin_users"),
    ("sla_due_at", sa.DateTime(timezone=True), None),
    ("first_response_at", sa.DateTime(timezone=True), None),
    ("recipient_contacted_at", sa.DateTime(timezone=True), None),
    ("case_id", _UUID, None),
    ("hold_id", _UUID, "wallet_holds"),
    ("resolution_code", sa.String(32), None),
    ("return_transaction_id", _UUID, "transactions"),
    ("reversal_approval_id", _UUID, "admin_approvals"),
)


def _open_indexes(where: str) -> None:
    for name, column in _OPEN_INDEXES:
        op.create_index(
            name,
            "transfer_reports",
            ["reporter_user_id", column],
            unique=True,
            postgresql_where=sa.text(where),
        )


def _drop_open_indexes() -> None:
    for name, _column in _OPEN_INDEXES:
        op.drop_index(name, table_name="transfer_reports")


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres.
    with op.get_context().autocommit_block():
        for value in ("investigating", "awaiting_recipient"):
            op.execute(f"ALTER TYPE transfer_report_status_enum ADD VALUE IF NOT EXISTS '{value}'")

    for name, type_, target in _COLUMNS:
        refs = [sa.ForeignKey(f"{target}.id", ondelete="RESTRICT")] if target else []
        op.add_column("transfer_reports", sa.Column(name, type_, *refs, nullable=True))
    codes = ", ".join(f"'{c}'" for c in _CODES)
    op.create_check_constraint(
        "ck_transfer_report_resolution_code",
        "transfer_reports",
        f"resolution_code IS NULL OR resolution_code IN ({codes})",
    )
    _drop_open_indexes()
    _open_indexes("status <> 'resolved'")

    op.create_table(
        "transfer_reversals",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column(
            "report_id",
            _UUID,
            sa.ForeignKey("transfer_reports.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "original_transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "reversal_transaction_id",
            _UUID,
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "approval_id",
            _UUID,
            sa.ForeignKey("admin_approvals.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("dead_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_transfer_reversal_live_original",
        "transfer_reversals",
        ["original_transaction_id"],
        unique=True,
        postgresql_where=sa.text("dead_at IS NULL"),
    )
    op.create_index("ix_transfer_reversals_report", "transfer_reversals", ["report_id"])

    bind = op.get_bind()
    reports = sa.table(
        "transfer_reports",
        sa.column("id", _UUID),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("status", sa.String),
        sa.column("sla_due_at", sa.DateTime(timezone=True)),
    )
    pending = bind.execute(
        sa.select(reports.c.id, reports.c.created_at).where(
            sa.cast(reports.c.status, sa.String) != "resolved"
        )
    ).fetchall()
    for report_id, created_at in pending:
        bind.execute(
            reports.update()
            .where(reports.c.id == report_id)
            .values(sla_due_at=add_business_hours(created_at, _SLA_HOURS))
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM transfer_reversals LIMIT 1")).first() is not None:
        raise RuntimeError(
            "202612270001 downgrade refused: transfer_reversals has rows. "
            "They link returned money to the transfers it reversed."
        )
    op.drop_table("transfer_reversals")
    _drop_open_indexes()
    op.execute(
        "UPDATE transfer_reports SET status = 'open' "
        "WHERE status::text IN ('investigating', 'awaiting_recipient')"
    )
    op.drop_constraint("ck_transfer_report_resolution_code", "transfer_reports", type_="check")
    for name, _type, _target in reversed(_COLUMNS):
        op.drop_column("transfer_reports", name)
    _open_indexes("status = 'open'")
