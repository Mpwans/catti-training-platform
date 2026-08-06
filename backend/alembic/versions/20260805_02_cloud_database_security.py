"""Harden cloud database access and audit immutability.

Revision ID: 20260805_02
Revises: 20260805_01
"""
from alembic import op

from backend.catti_api.migration import secure_business_database


revision = "20260805_02"
down_revision = "20260805_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    secure_business_database(op.get_bind())


def downgrade() -> None:
    # Security controls are intentionally not removed by a schema downgrade.
    pass
