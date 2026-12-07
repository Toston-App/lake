"""Add is_opening flag to investmenttransaction and backfill opening positions.

Revision ID: d4e7f1b92a3c
Revises: c8f2a6d4e913
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "d4e7f1b92a3c"
down_revision = "c8f2a6d4e913"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("investmenttransaction")}
    if "is_opening" not in columns:
        op.add_column(
            "investmenttransaction",
            sa.Column(
                "is_opening",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )
    op.execute(
        sa.text(
            """
            UPDATE investmenttransaction
            SET is_opening = true
            WHERE transaction_type = 'TRANSFER_IN'
              AND affects_cash_balance = false
              AND (
                  idempotency_key LIKE 'opening:%'
                  OR notes = 'Opening position'
              )
            """
        )
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("investmenttransaction")}
    if "is_opening" in columns:
        op.drop_column("investmenttransaction", "is_opening")
