"""add recipient-level CRE GL tracking and event quality fields

Revision ID: e1f2a3b4c5d6
Revises: d0e1f2a3b4c5
Create Date: 2026-11-12
"""
from alembic import op
import sqlalchemy as sa

revision = "e1f2a3b4c5d6"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "gl_recipients",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("campaign_slug", sa.String(length=80), nullable=False),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("property_id", sa.String(length=50), nullable=False),
        sa.Column("fub_person_id", sa.String(length=50), nullable=False),
        sa.Column("owner_name", sa.String(length=200), nullable=True),
        sa.Column("property_address", sa.String(length=300), nullable=False),
        sa.Column("city", sa.String(length=80), nullable=True),
        sa.Column("vertical", sa.String(length=80), nullable=True),
        sa.Column("campaign_tag", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="ready", nullable=False),
        sa.Column("first_engaged_at", sa.DateTime(), nullable=True),
        sa.Column("last_engaged_at", sa.DateTime(), nullable=True),
        sa.Column("fub_sync_status", sa.String(length=30), server_default="not_started", nullable=False),
        sa.Column("fub_sync_error", sa.Text(), nullable=True),
        sa.Column("fub_synced_at", sa.DateTime(), nullable=True),
        sa.Column("assigned_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_gl_recipients"),
        sa.UniqueConstraint("campaign_slug", "property_id", name="uq_gl_recipient_campaign_property"),
        sa.UniqueConstraint("token_digest", name="uq_gl_recipients_token_digest"),
    )
    op.create_index("ix_gl_recipients_campaign_slug", "gl_recipients", ["campaign_slug"])
    op.create_index("ix_gl_recipients_token_digest", "gl_recipients", ["token_digest"])
    op.create_index("ix_gl_recipients_fub_person_id", "gl_recipients", ["fub_person_id"])
    op.create_index("ix_gl_recipients_status", "gl_recipients", ["status"])
    op.create_index("ix_gl_recipients_first_engaged_at", "gl_recipients", ["first_engaged_at"])
    op.create_index("ix_gl_recipients_fub_sync_status", "gl_recipients", ["fub_sync_status"])

    op.create_table(
        "gl_fub_intents",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=False),
        sa.Column("intent_key", sa.String(length=180), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("state", sa.String(length=20), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=True),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["recipient_id"], ["gl_recipients.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("intent_key"),
    )
    op.create_index("ix_gl_fub_intents_recipient_id", "gl_fub_intents", ["recipient_id"])
    op.create_index("ix_gl_fub_intents_kind", "gl_fub_intents", ["kind"])
    op.create_index("ix_gl_fub_intents_state", "gl_fub_intents", ["state"])

    with op.batch_alter_table("gl_scans", schema=None) as batch_op:
        batch_op.add_column(sa.Column("recipient_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("session_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("payload_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("fub_attempt_id", sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column("fub_claimed_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("quality_status", sa.String(length=20), server_default="unreviewed", nullable=False))
        batch_op.add_column(sa.Column("quality_reason", sa.String(length=80), server_default="pending_review", nullable=False))
        batch_op.add_column(sa.Column("reviewed_at", sa.DateTime(), nullable=True))
        batch_op.create_foreign_key("fk_gl_scans_recipient_id", "gl_recipients", ["recipient_id"], ["id"])
        batch_op.create_unique_constraint(
            "uq_gl_scan_scope_event_session", ["slug", "event_type", "session_hash"]
        )
        batch_op.create_index("ix_gl_scans_recipient_id", ["recipient_id"])
        batch_op.create_index("ix_gl_scans_session_hash", ["session_hash"])
        batch_op.create_index("ix_gl_scans_quality_status", ["quality_status"])


def downgrade():
    with op.batch_alter_table("gl_scans", schema=None) as batch_op:
        batch_op.drop_index("ix_gl_scans_quality_status")
        batch_op.drop_index("ix_gl_scans_session_hash")
        batch_op.drop_index("ix_gl_scans_recipient_id")
        batch_op.drop_constraint("uq_gl_scan_scope_event_session", type_="unique")
        batch_op.drop_constraint("fk_gl_scans_recipient_id", type_="foreignkey")
        batch_op.drop_column("reviewed_at")
        batch_op.drop_column("quality_reason")
        batch_op.drop_column("quality_status")
        batch_op.drop_column("fub_claimed_at")
        batch_op.drop_column("fub_attempt_id")
        batch_op.drop_column("payload_hash")
        batch_op.drop_column("session_hash")
        batch_op.drop_column("recipient_id")

    op.drop_index("ix_gl_fub_intents_state", table_name="gl_fub_intents")
    op.drop_index("ix_gl_fub_intents_kind", table_name="gl_fub_intents")
    op.drop_index("ix_gl_fub_intents_recipient_id", table_name="gl_fub_intents")
    op.drop_table("gl_fub_intents")

    op.drop_index("ix_gl_recipients_fub_sync_status", table_name="gl_recipients")
    op.drop_index("ix_gl_recipients_first_engaged_at", table_name="gl_recipients")
    op.drop_index("ix_gl_recipients_status", table_name="gl_recipients")
    op.drop_index("ix_gl_recipients_fub_person_id", table_name="gl_recipients")
    op.drop_index("ix_gl_recipients_token_digest", table_name="gl_recipients")
    op.drop_index("ix_gl_recipients_campaign_slug", table_name="gl_recipients")
    op.drop_table("gl_recipients")
