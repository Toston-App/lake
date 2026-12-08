"""Add composite and owner_id performance indexes on core financial tables

Revision ID: e9b2c4d6f8a1
Revises: d4e7f1b92a3c
Create Date: 2026-12-08 09:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "e9b2c4d6f8a1"
down_revision = "d4e7f1b92a3c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_expense_owner_date_created "
            "ON expense (owner_id, date DESC, created_at DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_expense_owner_account_date "
            "ON expense (owner_id, account_id, date DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_income_owner_date_created "
            "ON income (owner_id, date DESC, created_at DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_income_owner_account_date "
            "ON income (owner_id, account_id, date DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_transfer_owner_date_created "
            "ON transfer (owner_id, date DESC, created_at DESC)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_account_owner_id ON account (owner_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_category_owner_id ON category (owner_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_subcategory_owner_id ON subcategory (owner_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_subcategory_category_id ON subcategory (category_id)"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_place_owner_id ON place (owner_id)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_place_owner_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_subcategory_category_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_subcategory_owner_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_category_owner_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_account_owner_id")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_transfer_owner_date_created")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_income_owner_account_date")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_income_owner_date_created")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_expense_owner_account_date")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_expense_owner_date_created")
