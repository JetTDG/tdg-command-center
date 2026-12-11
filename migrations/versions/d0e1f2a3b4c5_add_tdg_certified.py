"""Add opt-in TDG listing certification; never certify historical rows.

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
"""
from alembic import op
import sqlalchemy as sa

revision = 'f2a3b4c5d6e7'
down_revision = 'e1f2a3b4c5d6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('transactions', sa.Column('tdg_certified', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('transactions', sa.Column('tdg_certified_at', sa.DateTime(), nullable=True))
    op.add_column('transactions', sa.Column('tdg_certified_by', sa.String(120), nullable=True))


def downgrade():
    op.drop_column('transactions', 'tdg_certified_by')
    op.drop_column('transactions', 'tdg_certified_at')
    op.drop_column('transactions', 'tdg_certified')
