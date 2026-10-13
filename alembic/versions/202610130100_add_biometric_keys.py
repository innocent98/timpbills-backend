"""add_biometric_keys

Revision ID: 202610130100
Revises: 202608291200
Create Date: 2026-10-13 01:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '202610130100'
down_revision = '202608291200'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'biometric_keys',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('user_id', sa.UUID(), nullable=False),
        sa.Column('device_id', sa.String(length=64), nullable=False),
        sa.Column('public_key', sa.Text(), nullable=False),
        sa.Column('platform', sa.String(length=16), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        op.f('ix_biometric_keys_user_id'),
        'biometric_keys',
        ['user_id'],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_biometric_keys_user_id'), table_name='biometric_keys')
    op.drop_table('biometric_keys')
