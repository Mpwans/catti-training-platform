"""Add account-scoped, server-authoritative training timer storage.

Revision ID: 20260812_08
Revises: 20260810_07
"""

import sqlalchemy as sa
from alembic import op


revision = "20260812_08"
down_revision = "20260810_07"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _columns(table: str) -> set[str]:
    if not _has_table(table):
        return set()
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    user_columns = _columns("users")
    if "timezone" not in user_columns:
        op.add_column(
            "users",
            sa.Column(
                "timezone",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'Asia/Shanghai'"),
            ),
        )
    if "timer_default_seconds" not in user_columns:
        op.add_column(
            "users",
            sa.Column(
                "timer_default_seconds",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("3600"),
            ),
        )
    if "timer_default_initialized_at" not in user_columns:
        op.add_column(
            "users",
            sa.Column("timer_default_initialized_at", sa.Text(), nullable=True),
        )
    op.execute(
        """UPDATE users
        SET timezone = COALESCE(NULLIF(timezone, ''), 'Asia/Shanghai'),
            timer_default_seconds = COALESCE(timer_default_seconds, 3600)"""
    )

    op.execute(
        """CREATE TABLE IF NOT EXISTS training_sessions (
        id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        client_session_id TEXT NOT NULL,
        status TEXT NOT NULL,
        timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
        duration_ms INTEGER NOT NULL,
        elapsed_ms INTEGER NOT NULL DEFAULT 0,
        last_resumed_at TEXT,
        last_heartbeat_at TEXT,
        lease_expires_at TEXT,
        paused_at TEXT,
        completed_at TEXT,
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(owner_id, client_session_id),
        FOREIGN KEY(owner_id) REFERENCES users(id)
        )"""
    )
    session_columns = _columns("training_sessions")
    if "timezone" not in session_columns:
        op.add_column(
            "training_sessions",
            sa.Column(
                "timezone",
                sa.Text(),
                nullable=False,
                server_default=sa.text("'Asia/Shanghai'"),
            ),
        )
    op.execute(
        """UPDATE training_sessions
        SET timezone = COALESCE(NULLIF(timezone, ''), 'Asia/Shanghai')"""
    )
    op.execute(
        """CREATE TABLE IF NOT EXISTS training_daily_summaries (
        owner_id TEXT NOT NULL,
        local_date TEXT NOT NULL,
        elapsed_ms INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(owner_id, local_date),
        FOREIGN KEY(owner_id) REFERENCES users(id)
        )"""
    )
    op.execute(
        """CREATE INDEX IF NOT EXISTS idx_training_sessions_owner_updated
        ON training_sessions(owner_id, updated_at)"""
    )
    op.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_training_sessions_one_open
        ON training_sessions(owner_id) WHERE status IN ('running', 'paused')"""
    )
    op.execute(
        """CREATE INDEX IF NOT EXISTS idx_training_daily_summaries_owner_date
        ON training_daily_summaries(owner_id, local_date)"""
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_training_daily_summaries_owner_date")
    op.execute("DROP INDEX IF EXISTS idx_training_sessions_one_open")
    op.execute("DROP INDEX IF EXISTS idx_training_sessions_owner_updated")
    op.execute("DROP TABLE IF EXISTS training_daily_summaries")
    op.execute("DROP TABLE IF EXISTS training_sessions")
    for name in (
        "timer_default_initialized_at",
        "timer_default_seconds",
        "timezone",
    ):
        if name in _columns("users"):
            op.drop_column("users", name)
