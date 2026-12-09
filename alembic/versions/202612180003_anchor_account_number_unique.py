"""anchor_accounts: index account_number; one row per (bank_code, account_number)

Money routing decides whether a typed (bank code, account number) is one of our
accounts from these two columns (app/services/own_bank.py), on every bank
resolve and every NIP send. This adds:

* ``ix_anchor_accounts_account_number``: the lookup index (was a scan);
* ``uq_anchor_accounts_bank_code_account_number``: unique where both are set;
* ``uq_anchor_accounts_account_number_no_bank``: unique number where no bank is
  stored (such a row is taken to be at the configured bank).

Rows without a number (pending accounts) are not constrained. Before creating
the unique indexes the upgrade counts duplicates and stops with the counts only
(never an account number) if there are any, so a deploy cannot half-apply.
Downgrade drops the three indexes.

Revision ID: 202612180003
Revises: 202612150001
Create Date: 2026-12-18 00:03:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "202612180003"
down_revision = "202612150001"
branch_labels = None
depends_on = None

_AT_BANK = "bank_code IS NOT NULL AND account_number IS NOT NULL"
_NO_BANK = "bank_code IS NULL AND account_number IS NOT NULL"


def _duplicates(where: str, columns: str) -> int:
    sql = (
        f"SELECT count(*) FROM (SELECT {columns} FROM anchor_accounts "
        f"WHERE {where} GROUP BY {columns} HAVING count(*) > 1) d"
    )
    return int(op.get_bind().execute(sa.text(sql)).scalar() or 0)


def upgrade() -> None:
    at_bank = _duplicates(_AT_BANK, "bank_code, account_number")
    no_bank = _duplicates(_NO_BANK, "account_number")
    if at_bank or no_bank:
        raise RuntimeError(
            "anchor_accounts has duplicate account numbers "
            f"(same bank: {at_bank}, no stored bank: {no_bank}). Resolve them "
            "before applying 202612180003; nothing was changed."
        )
    op.create_index("ix_anchor_accounts_account_number", "anchor_accounts", ["account_number"])
    op.create_index(
        "uq_anchor_accounts_bank_code_account_number",
        "anchor_accounts",
        ["bank_code", "account_number"],
        unique=True,
        postgresql_where=sa.text(_AT_BANK),
    )
    op.create_index(
        "uq_anchor_accounts_account_number_no_bank",
        "anchor_accounts",
        ["account_number"],
        unique=True,
        postgresql_where=sa.text(_NO_BANK),
    )


def downgrade() -> None:
    op.drop_index("uq_anchor_accounts_account_number_no_bank", table_name="anchor_accounts")
    op.drop_index("uq_anchor_accounts_bank_code_account_number", table_name="anchor_accounts")
    op.drop_index("ix_anchor_accounts_account_number", table_name="anchor_accounts")
