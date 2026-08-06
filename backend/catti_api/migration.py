from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID


def _dialect_name(connection: Any) -> str:
    dialect = getattr(connection, "dialect", "sqlite")
    return str(getattr(dialect, "name", dialect)).lower()


def _execute(connection: Any, statement: str, values: tuple[Any, ...] = ()) -> Any:
    if hasattr(connection, "exec_driver_sql"):
        return connection.exec_driver_sql(statement, values)
    return connection.execute(statement, values)


def _value(item: Any, name: str, index: int = 0) -> Any:
    if isinstance(item, Mapping):
        return item[name]
    mapping = getattr(item, "_mapping", None)
    if mapping is not None:
        return mapping[name]
    try:
        return item[name]
    except (IndexError, KeyError, TypeError):
        pass
    return item[index]


def _file_manifest(directory: Path) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    if not directory.exists():
        return files
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        relative = path.relative_to(directory).as_posix()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        files[relative] = {"size": path.stat().st_size, "sha256": digest.hexdigest()}
    return files


def _canonical_value(value: Any) -> Any:
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, float):
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["text", value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ["bytes", bytes(value).hex()]
    if isinstance(value, Decimal):
        return ["decimal", str(value)]
    if isinstance(value, (date, datetime)):
        return ["datetime", value.isoformat()]
    if isinstance(value, UUID):
        return ["uuid", str(value)]
    if isinstance(value, Mapping):
        return [
            "mapping",
            [
                [str(key), _canonical_value(item)]
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            ],
        ]
    if isinstance(value, (list, tuple)):
        return ["sequence", [_canonical_value(item) for item in value]]
    return ["repr", str(value)]


def _table_columns(connection: Any, table: str) -> list[str]:
    if _dialect_name(connection) == "postgresql":
        return [
            str(_value(item, "name"))
            for item in _execute(
                connection,
                """SELECT column_name AS name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = %s
                ORDER BY ordinal_position""",
                (table,),
            ).fetchall()
        ]
    quoted = '"' + table.replace('"', '""') + '"'
    return [
        str(_value(item, "name"))
        for item in _execute(connection, f"PRAGMA table_info({quoted})").fetchall()
    ]


def _table_content_hash(connection: Any, table: str, columns: list[str]) -> str:
    quoted_table = '"' + table.replace('"', '""') + '"'
    quoted_columns = ", ".join(
        '"' + column.replace('"', '""') + '"' for column in columns
    )
    serialized_rows = []
    for item in _execute(
        connection, f"SELECT {quoted_columns} FROM {quoted_table}"
    ).fetchall():
        values = [_canonical_value(_value(item, column, index)) for index, column in enumerate(columns)]
        serialized_rows.append(
            json.dumps(values, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        )
    payload = json.dumps(
        {"columns": columns, "rows": sorted(serialized_rows)},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _database_manifest(connection: Any, tables: list[str]) -> dict[str, Any]:
    table_counts: dict[str, int] = {}
    table_hashes: dict[str, str] = {}
    ownership: dict[str, dict[str, int]] = {}
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        table_counts[table] = int(
            _execute(connection, f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
        )
        columns = _table_columns(connection, table)
        table_hashes[table] = _table_content_hash(connection, table, columns)
        if "owner_id" in columns:
            ownership[table] = {
                str(_value(item, "owner_id")): int(_value(item, "count", 1))
                for item in _execute(
                    connection,
                    f"SELECT owner_id, COUNT(*) AS count FROM {quoted} GROUP BY owner_id",
                ).fetchall()
            }
    return {
        "table_counts": table_counts,
        "table_hashes": table_hashes,
        "ownership": ownership,
    }


def build_sqlite_manifest(database_path: Path, asset_directory: Path) -> dict[str, Any]:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        tables = [
            item["name"]
            for item in connection.execute(
                """SELECT name FROM sqlite_schema
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                  AND name != 'alembic_version' ORDER BY name"""
            ).fetchall()
        ]
        return {
            **_database_manifest(connection, tables),
            "files": _file_manifest(asset_directory),
        }
    finally:
        connection.close()


def build_database_manifest(connection: Any) -> dict[str, Any]:
    if _dialect_name(connection) == "postgresql":
        table_rows = _execute(
            connection,
            """SELECT table_name FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'
              AND table_name != 'alembic_version' ORDER BY table_name""",
        ).fetchall()
        tables = [str(_value(item, "table_name")) for item in table_rows]
    else:
        table_rows = _execute(
            connection,
            """SELECT name FROM sqlite_schema WHERE type = 'table'
            AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name""",
        ).fetchall()
        tables = [str(_value(item, "name")) for item in table_rows]
    return _database_manifest(connection, tables)


def _supabase_storage_keys(provider: Any) -> list[str]:
    keys: list[str] = []
    pending = [""]
    while pending:
        prefix = pending.pop()
        offset = 0
        while True:
            response = provider.client.post(
                f"{provider.base_url}/storage/v1/object/list/{provider.bucket}",
                headers=provider.headers,
                json={"prefix": prefix, "limit": 1000, "offset": offset},
            )
            response.raise_for_status()
            items = response.json()
            for item in items:
                name = str(item.get("name") or "").strip("/")
                if not name:
                    continue
                key = f"{prefix}/{name}".strip("/")
                if item.get("metadata") is None and not item.get("id"):
                    pending.append(key)
                else:
                    keys.append(key)
            if len(items) < 1000:
                break
            offset += len(items)
    return sorted(set(keys))


def build_storage_manifest(provider: Any) -> dict[str, dict[str, Any]]:
    base_directory = getattr(provider, "base_directory", None)
    if base_directory is not None:
        return _file_manifest(Path(base_directory))
    if hasattr(provider, "list_keys"):
        keys = list(provider.list_keys())
    else:
        keys = _supabase_storage_keys(provider)
    files: dict[str, dict[str, Any]] = {}
    for key in sorted(keys):
        content = provider.get(key)
        if content is not None:
            files[str(key)] = {
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
    return files


def build_target_manifest(connection: Any, provider: Any) -> dict[str, Any]:
    manifest = build_database_manifest(connection)
    return {**manifest, "files": build_storage_manifest(provider)}


def secure_business_database(connection: Any) -> None:
    dialect = _dialect_name(connection)
    if dialect != "postgresql":
        audit_exists = _execute(
            connection,
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name = 'audit_logs'",
        ).fetchone()
        if not audit_exists:
            return
        _execute(
            connection,
            """CREATE TRIGGER IF NOT EXISTS audit_logs_reject_update
            BEFORE UPDATE ON audit_logs BEGIN
              SELECT RAISE(ABORT, 'audit logs are immutable');
            END""",
        )
        _execute(
            connection,
            """CREATE TRIGGER IF NOT EXISTS audit_logs_reject_delete
            BEFORE DELETE ON audit_logs BEGIN
              SELECT RAISE(ABORT, 'audit logs are immutable');
            END""",
        )
        return

    table_rows = _execute(
        connection,
        """SELECT tablename AS table_name, tableowner AS table_owner,
                  current_user AS connection_role
        FROM pg_tables WHERE schemaname = 'public'
          AND tablename != 'alembic_version' ORDER BY tablename""",
    ).fetchall()
    tables = [str(_value(item, "table_name")) for item in table_rows]
    not_owned = [
        str(_value(item, "table_name"))
        for item in table_rows
        if str(_value(item, "table_owner")) != str(_value(item, "connection_role"))
    ]
    if not_owned:
        raise RuntimeError(
            "PostgreSQL backend connection role must own all business tables; "
            f"not owner of: {', '.join(not_owned)}"
        )
    roles = {
        str(_value(item, "rolname"))
        for item in _execute(
            connection,
            "SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role')",
        ).fetchall()
    }
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        _execute(connection, f"ALTER TABLE {quoted} ENABLE ROW LEVEL SECURITY")
    for role in ("anon", "authenticated"):
        if role in roles:
            _execute(connection, f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {role}")
            _execute(connection, f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {role}")
            _execute(connection, f"ALTER DEFAULT PRIVILEGES REVOKE ALL ON TABLES FROM {role}")
            _execute(connection, f"ALTER DEFAULT PRIVILEGES REVOKE ALL ON SEQUENCES FROM {role}")
    if "audit_logs" in tables:
        _execute(
            connection,
            """CREATE OR REPLACE FUNCTION audit_logs_reject_mutation()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'audit logs are immutable'; END;
            $$""",
        )
        _execute(connection, "DROP TRIGGER IF EXISTS audit_logs_reject_update ON audit_logs")
        _execute(connection, "DROP TRIGGER IF EXISTS audit_logs_reject_delete ON audit_logs")
        _execute(
            connection,
            """CREATE TRIGGER audit_logs_reject_update BEFORE UPDATE ON audit_logs
            FOR EACH ROW EXECUTE FUNCTION audit_logs_reject_mutation()""",
        )
        _execute(
            connection,
            """CREATE TRIGGER audit_logs_reject_delete BEFORE DELETE ON audit_logs
            FOR EACH ROW EXECUTE FUNCTION audit_logs_reject_mutation()""",
        )


def ensure_official_prompt_current_uniqueness(connection: Any) -> None:
    if not _table_columns(connection, "prompt_templates"):
        return
    _execute(
        connection,
        """UPDATE prompt_templates
        SET status = 'history', is_default = 0
        WHERE id IN (
          SELECT id FROM (
            SELECT id, ROW_NUMBER() OVER (
              PARTITION BY purpose, language_pair
              ORDER BY COALESCE(updated_at, created_at, '') DESC,
                       COALESCE(created_at, '') DESC, id DESC
            ) AS current_rank
            FROM prompt_templates
            WHERE scope = 'official' AND status = 'current'
          ) AS ranked_current
          WHERE current_rank > 1
        )""",
    )
    _execute(
        connection,
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_prompt_templates_official_current
        ON prompt_templates (purpose, language_pair)
        WHERE scope = 'official' AND status = 'current'""",
    )


def ensure_processing_task_idempotency_uniqueness(connection: Any) -> None:
    duplicate_ids = """SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
          PARTITION BY owner_id, idempotency_key
          ORDER BY
            CASE
              WHEN status IN ('running', 'queued') THEN 0
              WHEN status = 'completed' THEN 1
              ELSE 2
            END,
            COALESCE(updated_at, created_at, '') DESC,
            COALESCE(created_at, '') DESC,
            id DESC
        ) AS idempotency_rank
        FROM processing_tasks
        WHERE idempotency_key IS NOT NULL
      ) AS ranked_tasks
      WHERE idempotency_rank > 1"""
    _execute(
        connection,
        f"""UPDATE processing_tasks
        SET status = 'cancelled',
            error = COALESCE(error, 'Cancelled duplicate idempotency task during migration'),
            locked_by = NULL, lease_token = NULL, lease_expires_at = NULL,
            next_attempt_at = NULL
        WHERE status IN ('queued', 'running') AND id IN ({duplicate_ids})""",
    )
    _execute(
        connection,
        f"""UPDATE processing_tasks SET idempotency_key = NULL
        WHERE id IN ({duplicate_ids})""",
    )
    _execute(
        connection,
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_processing_tasks_owner_idempotency
        ON processing_tasks (owner_id, idempotency_key)
        WHERE idempotency_key IS NOT NULL""",
    )


def compare_manifests(source: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    differences: list[dict[str, Any]] = []
    for table in sorted(set(source.get("table_counts", {})) | set(target.get("table_counts", {}))):
        expected = source.get("table_counts", {}).get(table, 0)
        actual = target.get("table_counts", {}).get(table, 0)
        if expected != actual:
            differences.append(
                {"kind": "table_count", "name": table, "expected": expected, "actual": actual}
            )
    for table in sorted(set(source.get("table_hashes", {})) | set(target.get("table_hashes", {}))):
        expected = source.get("table_hashes", {}).get(table)
        actual = target.get("table_hashes", {}).get(table)
        if expected != actual:
            differences.append(
                {"kind": "table_hash", "name": table, "expected": expected, "actual": actual}
            )
    for table in sorted(set(source.get("ownership", {})) | set(target.get("ownership", {}))):
        expected = source.get("ownership", {}).get(table, {})
        actual = target.get("ownership", {}).get(table, {})
        if expected != actual:
            differences.append(
                {"kind": "ownership", "name": table, "expected": expected, "actual": actual}
            )
    for name in sorted(set(source.get("files", {})) | set(target.get("files", {}))):
        expected = source.get("files", {}).get(name)
        actual = target.get("files", {}).get(name)
        if expected != actual:
            differences.append(
                {"kind": "file", "name": name, "expected": expected, "actual": actual}
            )
    return {"ready": not differences, "differences": differences}
