"""Add per-user Google Tasks connections.

Revision ID: 0003
Revises: 0002
"""
from alembic import context, op
import sqlalchemy as sa


revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = [] if context.is_offline_mode() else sa.inspect(op.get_bind()).get_columns("grocery_items")
    if "created_at" not in {column["name"] for column in columns}:
        op.add_column("grocery_items", sa.Column("created_at", sa.DateTime(timezone=True)))
        op.execute("UPDATE grocery_items SET created_at = updated_at")
    if context.is_offline_mode() or not sa.inspect(op.get_bind()).has_table("google_tasks_connections"):
        # No foreign key to users: restoring an older backup over this table must be able to replace users.
        op.create_table(
            "google_tasks_connections",
            sa.Column("user_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("refresh_token", sa.Text(), nullable=False),
            sa.Column("tasklist_id", sa.String(255)),
            sa.Column("tasklist_title", sa.String(1024)),
            sa.Column("snapshot", sa.JSON(), nullable=False),
            sa.Column("last_synced_at", sa.DateTime(timezone=True)),
            if_not_exists=True,
        )
    else:
        # The table outlived a restore, so its user IDs may now belong to other accounts.
        op.execute("DELETE FROM google_tasks_connections")


def downgrade() -> None:
    op.drop_table("google_tasks_connections")
    op.drop_column("grocery_items", "created_at")
