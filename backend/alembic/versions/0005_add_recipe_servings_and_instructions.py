"""Store optional servings and instructions on recipes.

Revision ID: 0005
Revises: 0004
"""
from alembic import context, op
import sqlalchemy as sa


revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = [] if context.is_offline_mode() else sa.inspect(op.get_bind()).get_columns("recipes")
    existing = {column["name"] for column in columns}
    if "servings" not in existing:
        op.add_column("recipes", sa.Column("servings", sa.String(100)))
    if "instructions" not in existing:
        op.add_column("recipes", sa.Column("instructions", sa.JSON()))


def downgrade() -> None:
    op.drop_column("recipes", "instructions")
    op.drop_column("recipes", "servings")
