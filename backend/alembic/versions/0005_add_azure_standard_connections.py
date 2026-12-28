"""Add per-user Azure Standard connections and imported order line ledger.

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
    inspector = None if context.is_offline_mode() else sa.inspect(op.get_bind())
    if inspector is None or not inspector.has_table("azure_standard_connections"):
        # No foreign key to users: restoring an older backup over this table must be able to replace users.
        op.create_table(
            "azure_standard_connections",
            sa.Column("user_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("session_cookies", sa.Text(), nullable=False),
            sa.Column("session_expired", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("person_id", sa.String(64)),
            sa.Column("account_hint", sa.String(64)),
            sa.Column("history_offset", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_synced_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    else:
        # The table outlived a restore, so its user IDs may now belong to other accounts.
        op.execute("DELETE FROM azure_standard_connections")

    if inspector is None or not inspector.has_table("azure_standard_imported_lines"):
        # No foreign keys to users/pantry_items so restoring an older backup over this table cannot be blocked.
        op.create_table(
            "azure_standard_imported_lines",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("dedupe_key", sa.String(255), nullable=False),
            sa.Column("order_id", sa.String(120), nullable=False),
            sa.Column("line_id", sa.String(120)),
            sa.Column("provider_product_id", sa.String(80)),
            sa.Column("pantry_item_id", sa.Integer()),
            sa.Column("quantity", sa.Numeric(12, 3), nullable=False, server_default="1"),
            sa.Column("imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("user_id", "dedupe_key"),
            if_not_exists=True,
        )
        op.create_index(
            "ix_azure_standard_imported_lines_user_id",
            "azure_standard_imported_lines",
            ["user_id"],
            if_not_exists=True,
        )
    else:
        op.execute("DELETE FROM azure_standard_imported_lines")


def downgrade() -> None:
    op.drop_index("ix_azure_standard_imported_lines_user_id", table_name="azure_standard_imported_lines")
    op.drop_table("azure_standard_imported_lines")
    op.drop_table("azure_standard_connections")
