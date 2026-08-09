"""Add frozen public content records and durable translation source snapshots.

Revision ID: 20260810_07
Revises: 20260805_06
"""

import sqlalchemy as sa
from alembic import op


revision = "20260810_07"
down_revision = "20260805_06"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    material_columns = _columns("materials")
    if material_columns and "is_public_snapshot" not in material_columns:
        op.add_column(
            "materials",
            sa.Column("is_public_snapshot", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
    if material_columns and "public_content_id" not in material_columns:
        op.add_column("materials", sa.Column("public_content_id", sa.Text(), nullable=True))

    reference_columns = _columns("reference_translations")
    if reference_columns and "is_public_snapshot" not in reference_columns:
        op.add_column(
            "reference_translations",
            sa.Column("is_public_snapshot", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        )
    if reference_columns and "public_content_id" not in reference_columns:
        op.add_column("reference_translations", sa.Column("public_content_id", sa.Text(), nullable=True))

    translation_columns = _columns("translation_records")
    for name, column in (
        ("source_snapshot", sa.Column("source_snapshot", sa.Text(), nullable=True)),
        ("source_title_snapshot", sa.Column("source_title_snapshot", sa.Text(), nullable=True)),
        ("is_public_snapshot", sa.Column("is_public_snapshot", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
        ("public_content_id", sa.Column("public_content_id", sa.Text(), nullable=True)),
    ):
        if translation_columns and name not in translation_columns:
            op.add_column("translation_records", column)

    if translation_columns and _has_table("material_revisions") and _has_table("materials"):
        op.execute(
            """UPDATE translation_records AS translation
        SET source_snapshot = COALESCE(
                NULLIF(translation.source_snapshot, ''),
                (SELECT revision.text FROM material_revisions AS revision
                 WHERE revision.id = translation.revision_id)
            ),
            source_title_snapshot = COALESCE(
                NULLIF(translation.source_title_snapshot, ''),
                (SELECT material.title FROM materials AS material
                 WHERE material.id = translation.material_id)
            )
            WHERE translation.source_snapshot IS NULL OR translation.source_snapshot = ''
               OR translation.source_title_snapshot IS NULL OR translation.source_title_snapshot = ''"""
        )

    op.execute(
        """CREATE TABLE IF NOT EXISTS public_content_records (
        id TEXT PRIMARY KEY,
        submission_id TEXT NOT NULL UNIQUE REFERENCES submissions(id),
        owner_id TEXT NOT NULL,
        resource_type TEXT NOT NULL,
        resource_id TEXT NOT NULL,
        public_resource_type TEXT NOT NULL,
        public_resource_id TEXT NOT NULL,
        title TEXT NOT NULL,
        topic TEXT,
        language_pair TEXT,
        snapshot_json TEXT NOT NULL,
        visibility TEXT NOT NULL DEFAULT 'private',
        status TEXT NOT NULL DEFAULT 'draft',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        published_at TEXT,
        deleted_at TEXT
        )"""
    )
    if _has_table("extraction_drafts"):
        op.execute(
            """WITH ranked AS (
          SELECT id, row_number() OVER (
            PARTITION BY material_id, asset_id, owner_id
            ORDER BY created_at DESC, id DESC
          ) AS sequence
          FROM extraction_drafts WHERE status = 'ready'
        )
        UPDATE extraction_drafts SET status = 'superseded'
            WHERE id IN (SELECT id FROM ranked WHERE sequence > 1)"""
        )
    op.execute(
        """CREATE INDEX IF NOT EXISTS idx_public_content_inventory
        ON public_content_records(public_resource_type, status, updated_at)"""
    )
    if _has_table("extraction_drafts"):
        op.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_extraction_drafts_ready_per_asset
            ON extraction_drafts(material_id, asset_id, owner_id) WHERE status = 'ready'"""
        )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_extraction_drafts_ready_per_asset")
    op.execute("DROP INDEX IF EXISTS idx_public_content_inventory")
    op.execute("DROP TABLE IF EXISTS public_content_records")
    for table, names in (
        ("translation_records", ("public_content_id", "is_public_snapshot", "source_title_snapshot", "source_snapshot")),
        ("reference_translations", ("public_content_id", "is_public_snapshot")),
        ("materials", ("public_content_id", "is_public_snapshot")),
    ):
        current = _columns(table)
        for name in names:
            if name in current:
                op.drop_column(table, name)
