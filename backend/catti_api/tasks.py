from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any
import uuid


def _now() -> datetime:
    return datetime.now(timezone.utc)


def claim_select_query(dialect: str) -> str:
    locking = " FOR UPDATE SKIP LOCKED" if dialect == "postgresql" else ""
    if dialect == "postgresql":
        next_attempt_due = "CAST(next_attempt_at AS TIMESTAMPTZ) <= CURRENT_TIMESTAMP"
        lease_expired = "CAST(lease_expires_at AS TIMESTAMPTZ) <= CURRENT_TIMESTAMP"
    else:
        next_attempt_due = "julianday(next_attempt_at) <= julianday('now')"
        lease_expired = "julianday(lease_expires_at) <= julianday('now')"
    return (
        f"""SELECT * FROM processing_tasks
        WHERE attempt_count < max_attempts
          AND (
            (status = 'queued' AND (next_attempt_at IS NULL OR {next_attempt_due}))
            OR (status = 'running' AND lease_expires_at IS NOT NULL AND {lease_expired})
          )
        ORDER BY created_at, id LIMIT 1"""
        + locking
    )


def _lease_active_clause(dialect: str) -> str:
    if dialect == "postgresql":
        return "CAST(lease_expires_at AS TIMESTAMPTZ) > CURRENT_TIMESTAMP"
    return "julianday(lease_expires_at) > julianday('now')"


def _database_timestamp_expression(dialect: str) -> str:
    if dialect == "postgresql":
        return "CAST(CURRENT_TIMESTAMP AS TEXT)"
    return "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"


def _lease_expiry_expression(dialect: str) -> str:
    if dialect == "postgresql":
        return "CAST(CURRENT_TIMESTAMP + (? * INTERVAL '1 second') AS TEXT)"
    return "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', ?)"


def _lease_duration_value(dialect: str, lease_seconds: float) -> float | str:
    duration = max(10, lease_seconds)
    return duration if dialect == "postgresql" else f"+{duration} seconds"


def _retry_timestamp_expression(dialect: str) -> str:
    if dialect == "postgresql":
        return "CAST(CURRENT_TIMESTAMP + (? * INTERVAL '1 second') AS TEXT)"
    return "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', ?)"


def _retry_delay_value(dialect: str, retry_delay_seconds: int) -> int | str:
    duration = max(0, retry_delay_seconds)
    return duration if dialect == "postgresql" else f"+{duration} seconds"


def claim_next_task(
    connection: sqlite3.Connection,
    worker_id: str,
    *,
    lease_seconds: float = 120,
) -> dict[str, Any] | None:
    """Atomically lease one runnable task to a local worker."""
    dialect = getattr(connection, "dialect", "sqlite")
    lease_token = uuid.uuid4().hex
    connection.execute("BEGIN IMMEDIATE")
    try:
        task = connection.execute(
            claim_select_query(dialect),
        ).fetchone()
        if not task:
            connection.commit()
            return None
        task_id = task["id"]
        connection.execute(
            f"""UPDATE processing_tasks
            SET status = 'running', locked_by = ?, lease_token = ?,
                lease_expires_at = {_lease_expiry_expression(dialect)},
                attempt_count = COALESCE(attempt_count, 0) + 1,
                updated_at = {_database_timestamp_expression(dialect)}
            WHERE id = ?""",
            (
                worker_id,
                lease_token,
                _lease_duration_value(dialect, lease_seconds),
                task_id,
            ),
        )
        claimed = connection.execute(
            "SELECT * FROM processing_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        connection.commit()
        return dict(claimed) if claimed else None
    except Exception:
        connection.rollback()
        raise


def renew_lease(
    connection: sqlite3.Connection,
    task_id: str,
    worker_id: str,
    lease_token: str,
    *,
    lease_seconds: float = 120,
) -> bool:
    dialect = getattr(connection, "dialect", "sqlite")
    cursor = connection.execute(
        f"""UPDATE processing_tasks
        SET lease_expires_at = {_lease_expiry_expression(dialect)},
            updated_at = {_database_timestamp_expression(dialect)}
        WHERE id = ? AND status = 'running' AND locked_by = ?
          AND lease_token = ? AND {_lease_active_clause(dialect)}""",
        (
            _lease_duration_value(dialect, lease_seconds),
            task_id,
            worker_id,
            lease_token,
        ),
    )
    connection.commit()
    return cursor.rowcount == 1


def has_active_lease(
    connection: sqlite3.Connection,
    task_id: str,
    worker_id: str,
    lease_token: str,
) -> bool:
    dialect = getattr(connection, "dialect", "sqlite")
    task = connection.execute(
        f"""SELECT 1 FROM processing_tasks
        WHERE id = ? AND status = 'running' AND locked_by = ?
          AND lease_token = ? AND {_lease_active_clause(dialect)}""",
        (task_id, worker_id, lease_token),
    ).fetchone()
    return task is not None


def finish_task(
    connection: sqlite3.Connection,
    task_id: str,
    worker_id: str,
    lease_token: str,
    *,
    result_json: str | None = None,
    error: str | None = None,
) -> bool:
    status = "failed" if error else "completed"
    dialect = getattr(connection, "dialect", "sqlite")
    cursor = connection.execute(
        f"""UPDATE processing_tasks
        SET status = ?, result_json = ?, error = ?, locked_by = NULL,
            lease_token = NULL, lease_expires_at = NULL,
            updated_at = {_database_timestamp_expression(dialect)}
        WHERE id = ? AND status = 'running' AND locked_by = ?
          AND lease_token = ? AND {_lease_active_clause(dialect)}""",
        (
            status,
            result_json,
            error,
            task_id,
            worker_id,
            lease_token,
        ),
    )
    connection.commit()
    return cursor.rowcount == 1


def fail_task(
    connection: sqlite3.Connection,
    task_id: str,
    worker_id: str,
    lease_token: str,
    error: str,
    *,
    retry_delay_seconds: int = 30,
    permanent: bool = False,
) -> dict[str, Any] | None:
    dialect = getattr(connection, "dialect", "sqlite")
    task = connection.execute(
        f"""SELECT * FROM processing_tasks
        WHERE id = ? AND status = 'running' AND locked_by = ?
          AND lease_token = ? AND {_lease_active_clause(dialect)}""",
        (task_id, worker_id, lease_token),
    ).fetchone()
    if not task:
        return None
    exhausted = permanent or int(task["attempt_count"] or 0) >= int(task["max_attempts"] or 0)
    status = "failed" if exhausted else "queued"
    next_attempt_expression = (
        "NULL" if exhausted else _retry_timestamp_expression(dialect)
    )
    next_attempt_values = () if exhausted else (
        _retry_delay_value(dialect, retry_delay_seconds),
    )
    cursor = connection.execute(
        f"""UPDATE processing_tasks SET status = ?, error = ?, locked_by = NULL,
        lease_token = NULL, lease_expires_at = NULL,
        next_attempt_at = {next_attempt_expression},
        updated_at = {_database_timestamp_expression(dialect)}
        WHERE id = ? AND status = 'running' AND locked_by = ?
          AND lease_token = ? AND {_lease_active_clause(dialect)}""",
        (
            status,
            error[:4000],
            *next_attempt_values,
            task_id,
            worker_id,
            lease_token,
        ),
    )
    connection.commit()
    if cursor.rowcount != 1:
        return None
    updated = connection.execute(
        "SELECT * FROM processing_tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return dict(updated) if updated else None
