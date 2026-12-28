"""Add Gmail receipt connections and import ledger.

Revision ID: 0007
Revises: 0006
"""
from alembic import context, op
import sqlalchemy as sa


revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = None if context.is_offline_mode() else sa.inspect(op.get_bind())
    if inspector is None or not inspector.has_table("gmail_receipt_connections"):
        op.create_table(
            "gmail_receipt_connections",
            sa.Column("user_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("refresh_token", sa.Text(), nullable=False),
            sa.Column("granted_scopes", sa.Text()),
            sa.Column("last_synced_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            if_not_exists=True,
        )
    else:
        # The table outlived a restore, so its user IDs may now belong to other accounts.
        op.execute("DELETE FROM gmail_receipt_connections")

    if inspector is None or not inspector.has_table("gmail_imported_receipts"):
        op.create_table(
            "gmail_imported_receipts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("message_id", sa.String(255), nullable=False),
            sa.Column("dedupe_key", sa.String(255), nullable=False),
            sa.Column("provider", sa.String(32), nullable=False),
            sa.Column("order_id", sa.String(120)),
            sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("imported_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("user_id", "dedupe_key"),
            if_not_exists=True,
        )
    else:
        op.execute("DELETE FROM gmail_imported_receipts")
    op.create_index(
        "ix_gmail_imported_receipts_user_id", "gmail_imported_receipts", ["user_id"], if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_gmail_imported_receipts_user_id", table_name="gmail_imported_receipts")
    op.drop_table("gmail_imported_receipts")
    op.drop_table("gmail_receipt_connections")
