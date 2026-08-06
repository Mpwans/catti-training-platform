"""Add processing task lease fencing tokens.

Revision ID: 20260805_05
Revises: 20260805_04
"""
import sqlalchemy as sa
from alembic import op


revision = "20260805_05"
down_revision = "20260805_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("processing_tasks")
    }
    if "lease_token" not in columns:
        op.add_column(
            "processing_tasks",
            sa.Column("lease_token", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("processing_tasks")
    }
    if "lease_token" in columns:
        op.drop_column("processing_tasks", "lease_token")
