"""Add domain and logo_url columns to place table

Revision ID: f1a3b5c7d9e2
Revises: e9b2c4d6f8a1
Create Date: 2026-12-08 20:30:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "f1a3b5c7d9e2"
down_revision = "e9b2c4d6f8a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("place", sa.Column("domain", sa.String(length=255), nullable=True))
    op.add_column("place", sa.Column("logo_url", sa.String(length=512), nullable=True))


def downgrade() -> None:
    op.drop_column("place", "logo_url")
    op.drop_column("place", "domain")
