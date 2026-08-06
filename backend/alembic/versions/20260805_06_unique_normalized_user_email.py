"""Enforce case-insensitive unique user emails.

Revision ID: 20260805_06
Revises: 20260805_05
"""
from alembic import op


revision = "20260805_06"
down_revision = "20260805_05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_normalized
        ON users(lower(email)) WHERE email IS NOT NULL"""
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_users_email_normalized")
