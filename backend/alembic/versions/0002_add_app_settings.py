"""Add application settings.

Revision ID: 0002
Revises: 0001
"""
from alembic import context, op
import sqlalchemy as sa


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode() or not sa.inspect(op.get_bind()).has_table("app_settings"):
        op.create_table(
            "app_settings",
            sa.Column("key", sa.String(120), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False),
            sa.Column("is_secret", sa.Boolean(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    op.execute(
        "INSERT INTO app_settings (key, value, is_secret) "
        "SELECT 'bootstrap_completed', 'true', false WHERE EXISTS (SELECT 1 FROM users) "
        "ON CONFLICT (key) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table("app_settings")
