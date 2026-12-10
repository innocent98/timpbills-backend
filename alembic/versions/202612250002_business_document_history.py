"""business documents: keep replaced documents, one current per type (Task B3 review)

Revision ID: 202612250002
Revises: 202612250001
Create Date: 2026-12-10
"""

import sqlalchemy as sa

from alembic import op

revision = "202612250002"
down_revision = "202612250001"
branch_labels = None
depends_on = None

_WHERE = "officer_id IS NULL AND superseded_at IS NULL"


def upgrade() -> None:
    op.add_column(
        "business_documents",
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_business_documents_current",
        "business_documents",
        ["business_id", "doc_type"],
        unique=True,
        postgresql_where=sa.text(_WHERE),
        sqlite_where=sa.text(_WHERE),
    )


def downgrade() -> None:
    # Without the column, superseded rows look current again (two per type);
    # refuse rather than delete review history.
    bind = op.get_bind()
    kept = bind.execute(
        sa.text("SELECT count(*) FROM business_documents WHERE superseded_at IS NOT NULL")
    ).scalar()
    if kept:
        raise RuntimeError(
            "business_documents holds superseded rows; archive them before downgrading"
        )
    op.drop_index("uq_business_documents_current", table_name="business_documents")
    op.drop_column("business_documents", "superseded_at")
