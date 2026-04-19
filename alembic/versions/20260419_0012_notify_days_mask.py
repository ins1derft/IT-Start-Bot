"""
Per-subscription weekday mask for scheduled deliveries.

Revision ID: 20260419_0012
Revises: 20260419_0011
Create Date: 2026-04-19 21:00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20260419_0012"
down_revision = "20260419_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tg_user_subscriptions",
        sa.Column(
            "notify_days_mask",
            sa.Integer(),
            nullable=False,
            server_default="127",
        ),
    )


def downgrade() -> None:
    op.drop_column("tg_user_subscriptions", "notify_days_mask")
