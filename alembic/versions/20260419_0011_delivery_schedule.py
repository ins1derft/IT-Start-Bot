"""
Per-user delivery schedule: notify_mode/notify_time + publication_delivery

Revision ID: 20260419_0011
Revises: 20260419_0010
Create Date: 2026-04-19 19:00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20260419_0011"
down_revision = "20260419_0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tg_user_subscriptions",
        sa.Column(
            "notify_mode",
            sa.String(length=16),
            nullable=False,
            server_default="immediate",
        ),
    )
    op.add_column(
        "tg_user_subscriptions",
        sa.Column("notify_time", sa.Time(), nullable=True),
    )

    op.create_table(
        "publication_delivery",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column(
            "queued_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["publication_id"], ["publication.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["tg_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "publication_id"),
    )
    op.create_index(
        "idx_publication_delivery_pending",
        "publication_delivery",
        ["sent_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_publication_delivery_pending", table_name="publication_delivery")
    op.drop_table("publication_delivery")
    op.drop_column("tg_user_subscriptions", "notify_time")
    op.drop_column("tg_user_subscriptions", "notify_mode")
