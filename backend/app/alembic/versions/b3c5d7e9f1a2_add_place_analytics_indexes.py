"""Add composite and partial indexes for place analytics queries

Revision ID: b3c5d7e9f1a2
Revises: a2b4c6d8e0f1
Create Date: 2026-12-09 09:15:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "b3c5d7e9f1a2"
down_revision = "a2b4c6d8e0f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_expense_owner_place_date "
            "ON expense (owner_id, place_id, date DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_expense_owner_unassigned_date "
            "ON expense (owner_id, date DESC, id DESC) WHERE place_id IS NULL"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_income_owner_place_date "
            "ON income (owner_id, place_id, date DESC)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_income_owner_place_date")
        op.execute(
            "DROP INDEX CONCURRENTLY IF EXISTS ix_expense_owner_unassigned_date"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_expense_owner_place_date")
