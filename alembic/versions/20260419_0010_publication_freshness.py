"""
Per-user freshness window + nullable publication.vacancy_created_at

Revision ID: 20260419_0010
Revises: 20251210_0009
Create Date: 2026-04-19 18:30:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20260419_0010"
down_revision = "20251210_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tg_user_subscriptions",
        sa.Column(
            "freshness",
            sa.String(length=16),
            nullable=False,
            server_default="week",
        ),
    )
    op.alter_column(
        "publication",
        "vacancy_created_at",
        existing_type=sa.DateTime(),
        nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "publication",
        "vacancy_created_at",
        existing_type=sa.DateTime(),
        nullable=False,
    )
    op.drop_column("tg_user_subscriptions", "freshness")
