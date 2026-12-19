"""Add asset_daily_close and usd_mxn_daily_rate tables.

Revision ID: c8f2a6d4e913
Revises: a7d41f0c9e52
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql

revision = "c8f2a6d4e913"
down_revision = "a7d41f0c9e52"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    if "asset_daily_close" in inspector.get_table_names():
        return

    op.create_table(
        "asset_daily_close",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("close", sa.Numeric(38, 8), nullable=False),
        sa.Column(
            "currency",
            postgresql.ENUM("MXN", "USD", name="currency", create_type=False),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["asset_id"], ["asset.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("asset_id", "day", name="uq_asset_daily_close_asset_day"),
        sa.CheckConstraint(
            "close > 0 AND close <= 1e15", name="ck_asset_daily_close_range"
        ),
    )
    op.create_index("ix_asset_daily_close_id", "asset_daily_close", ["id"])
    op.create_index("ix_asset_daily_close_asset_id", "asset_daily_close", ["asset_id"])

    op.create_table(
        "usd_mxn_daily_rate",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("rate", sa.Numeric(20, 12), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("day"),
        sa.CheckConstraint(
            "rate > 0 AND rate <= 1e6", name="ck_usd_mxn_daily_rate_range"
        ),
    )
    op.create_index("ix_usd_mxn_daily_rate_id", "usd_mxn_daily_rate", ["id"])


def downgrade() -> None:
    op.drop_index("ix_usd_mxn_daily_rate_id", table_name="usd_mxn_daily_rate")
    op.drop_table("usd_mxn_daily_rate")
    op.drop_index("ix_asset_daily_close_asset_id", table_name="asset_daily_close")
    op.drop_index("ix_asset_daily_close_id", table_name="asset_daily_close")
    op.drop_table("asset_daily_close")
