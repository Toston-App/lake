"""Add place_classification_usage table for bulk scan gating

Revision ID: a2b4c6d8e0f1
Revises: f1a3b5c7d9e2
Create Date: 2026-12-09 09:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "a2b4c6d8e0f1"
down_revision = "f1a3b5c7d9e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "place_classification_usage",
        sa.Column(
            "owner_id",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "status",
            sa.String(),
            nullable=False,
            server_default="done",
        ),
        sa.Column(
            "scan_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_scan_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("place_classification_usage")
