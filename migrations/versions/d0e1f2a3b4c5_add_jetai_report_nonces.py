"""Add shared JetAI report replay nonce ledger.

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
"""
from alembic import op
import sqlalchemy as sa

revision = 'd0e1f2a3b4c5'
down_revision = 'c9d0e1f2a3b4'
branch_labels = None
depends_on = None

TABLE = 'jetai_report_nonces'
INDEX = 'ix_jetai_report_nonces_expires_at'


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if TABLE in inspector.get_table_names():
        columns = {column['name']: column for column in inspector.get_columns(TABLE)}
        pk = inspector.get_pk_constraint(TABLE)['constrained_columns']
        if (set(columns) != {'tenant', 'nonce', 'expires_at'}
                or set(pk) != {'tenant', 'nonce'}
                or any(columns[name]['nullable'] for name in columns)
                or not isinstance(columns['expires_at']['type'], sa.DateTime)
                or not isinstance(columns['tenant']['type'], sa.String)
                or not isinstance(columns['nonce']['type'], sa.String)
                or columns['tenant']['type'].length != 128
                or columns['nonce']['type'].length != 32):
            raise RuntimeError(TABLE + ' exists with incompatible schema')
        if INDEX not in {index['name'] for index in inspector.get_indexes(TABLE)}:
            op.create_index(INDEX, TABLE, ['expires_at'])
        return
    op.create_table(
        TABLE,
        sa.Column('tenant', sa.String(length=128), nullable=False),
        sa.Column('nonce', sa.String(length=32), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint('tenant', 'nonce'),
    )
    op.create_index(INDEX, TABLE, ['expires_at'])


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if TABLE not in inspector.get_table_names():
        return
    if INDEX in {index['name'] for index in inspector.get_indexes(TABLE)}:
        op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
