"""Add catalog product page URLs.

Revision ID: 0008
Revises: 0007
"""
from alembic import context, op
import sqlalchemy as sa


revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = [] if context.is_offline_mode() else sa.inspect(op.get_bind()).get_columns("products")
    if "product_url" not in {column["name"] for column in columns}:
        op.add_column("products", sa.Column("product_url", sa.String(500)))


def downgrade() -> None:
    op.drop_column("products", "product_url")
