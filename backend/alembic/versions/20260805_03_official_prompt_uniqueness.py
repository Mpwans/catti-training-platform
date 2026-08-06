"""Enforce one current official prompt per purpose and language pair.

Revision ID: 20260805_03
Revises: 20260805_02
"""
from alembic import op

from backend.catti_api.migration import ensure_official_prompt_current_uniqueness


revision = "20260805_03"
down_revision = "20260805_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    ensure_official_prompt_current_uniqueness(op.get_bind())


def downgrade() -> None:
    op.drop_index(
        "idx_prompt_templates_official_current",
        table_name="prompt_templates",
    )
