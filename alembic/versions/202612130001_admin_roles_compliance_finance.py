"""admin roles: add compliance and finance

AML plan Task 2 (RBAC). Existing admins keep their role (every one of them is
`superadmin` today). Postgres cannot drop an enum value, so the downgrade only
moves any compliance or finance admin to `support` and leaves the labels.

Revision ID: 202612130001
Revises: 202612120001
Create Date: 2026-12-13 00:01:00.000000

"""
from alembic import op

revision = "202612130001"
down_revision = "202612120001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older Postgres.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE admin_role_enum ADD VALUE IF NOT EXISTS 'compliance'")
        op.execute("ALTER TYPE admin_role_enum ADD VALUE IF NOT EXISTS 'finance'")


def downgrade() -> None:
    # Older code treats every admin row as a full admin. Moving a compliance or
    # finance admin to 'support' (or leaving an existing support row) would hand
    # them that, so a rollback switches off every non-super admin instead.
    op.execute("UPDATE admin_users SET role = 'support' WHERE role IN ('compliance', 'finance')")
    op.execute("UPDATE admin_users SET is_active = false WHERE role <> 'superadmin'")
