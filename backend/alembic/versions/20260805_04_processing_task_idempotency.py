"""Enforce owner-scoped processing task idempotency.

Revision ID: 20260805_04
Revises: 20260805_03
"""
from alembic import op

from backend.catti_api.migration import ensure_processing_task_idempotency_uniqueness


revision = "20260805_04"
down_revision = "20260805_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_processing_task_idempotency_uniqueness(op.get_bind())


def downgrade() -> None:
    op.drop_index(
        "idx_processing_tasks_owner_idempotency",
        table_name="processing_tasks",
    )
