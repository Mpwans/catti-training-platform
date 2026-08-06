"""Initial cloud account and operations schema.

Revision ID: 20260805_01
Revises:
"""
from alembic import op

from backend.catti_api.models import Base


revision = "20260805_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Uses the same SQLAlchemy metadata for PostgreSQL and migration contract tests.
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
