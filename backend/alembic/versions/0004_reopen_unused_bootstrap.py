"""Reopen first-run bootstrap claims that nobody has signed in with.

Revision ID: 0004
Revises: 0003
"""
from alembic import op


revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "DELETE FROM app_settings WHERE key = 'bootstrap_completed' "
        "AND NOT EXISTS (SELECT 1 FROM users) "
        "AND EXISTS (SELECT 1 FROM app_settings WHERE key = 'google_client_id' AND value <> '')"
    )


def downgrade() -> None:
    pass
