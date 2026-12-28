"""Durable inbound photo jobs.

Revision ID: 35a8b6d2f901
Revises: 0178740628f3
"""
from alembic import op
import sqlalchemy as sa

revision = "35a8b6d2f901"
down_revision = "0178740628f3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("photo_quote_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("conversation_id", sa.String(), sa.ForeignKey("conversations.id"), nullable=False),
        sa.Column("organization_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("trade", sa.String(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("photos", sa.JSON(), nullable=False),
        sa.Column("quote_id", sa.String(), sa.ForeignKey("quotes.quote_id")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("closed_at", sa.DateTime()))
    op.create_index("ix_photo_quote_jobs_conversation_id", "photo_quote_jobs", ["conversation_id"])


def downgrade():
    op.drop_index("ix_photo_quote_jobs_conversation_id", table_name="photo_quote_jobs")
    op.drop_table("photo_quote_jobs")
