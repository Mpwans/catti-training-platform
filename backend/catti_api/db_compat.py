from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Callable


_TABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PRAGMA_TABLE_INFO = re.compile(
    r'^\s*PRAGMA\s+table_info\s*\(\s*[\"\']?([A-Za-z_][A-Za-z0-9_]*)[\"\']?\s*\)\s*;?\s*$',
    re.IGNORECASE,
)

# The cloud service is deliberately small: one Python process reuses at most
# four PostgreSQL sessions. SQLite never enters this path.
POSTGRES_POOL_MIN_SIZE = 1
POSTGRES_POOL_MAX_SIZE = 4
POSTGRES_POOL_TIMEOUT_SECONDS = 10.0

_POSTGRES_POOL_LOCK = threading.Lock()
_POSTGRES_POOL: Any | None = None
_POSTGRES_POOL_DATABASE_URL: str | None = None


class CompatRow(Mapping[str, Any]):
    """A DB row that supports both sqlite-style key and index access."""

    def __init__(self, columns: Sequence[str], values: Sequence[Any]):
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._by_name = dict(zip(self._columns, self._values, strict=False))

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._by_name[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._columns)

    def __len__(self) -> int:
        return len(self._columns)


def _replace_question_placeholders(query: str) -> str:
    output: list[str] = []
    index = 0
    quote: str | None = None
    while index < len(query):
        character = query[index]
        if quote:
            output.append(character)
            if character == quote:
                if index + 1 < len(query) and query[index + 1] == quote:
                    output.append(query[index + 1])
                    index += 1
                else:
                    quote = None
        elif character in {"'", '"'}:
            quote = character
            output.append(character)
        elif character == "?":
            output.append("%s")
        else:
            output.append(character)
        index += 1
    return "".join(output)


def translate_postgres_sql(query: str) -> str:
    stripped = query.strip()
    if stripped.upper() == "BEGIN IMMEDIATE":
        return "BEGIN"
    translated = re.sub(
        r"\bGROUP_CONCAT\s*\(\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\)",
        r"STRING_AGG(CAST(\1 AS TEXT), ',')",
        query,
        flags=re.IGNORECASE,
    )
    insert_or_ignore = bool(
        re.match(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", translated, re.IGNORECASE)
    )
    if insert_or_ignore:
        translated = re.sub(
            r"^(\s*)INSERT\s+OR\s+IGNORE\s+INTO\b",
            r"\1INSERT INTO",
            translated,
            count=1,
            flags=re.IGNORECASE,
        ).rstrip().rstrip(";")
        translated += " ON CONFLICT DO NOTHING"
    return _replace_question_placeholders(translated)


def postgres_table_info_query(table: str) -> tuple[str, tuple[str]]:
    if not _TABLE_NAME.fullmatch(table):
        raise ValueError("Invalid table name")
    return (
        """SELECT column_name AS name, data_type AS type,
                  CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull,
                  column_default AS dflt_value,
                  ordinal_position - 1 AS cid
           FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = %s
           ORDER BY ordinal_position""",
        (table,),
    )


def _split_sql_script(script: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(script):
        character = script[index]
        current.append(character)
        if quote:
            if character == quote:
                if index + 1 < len(script) and script[index + 1] == quote:
                    current.append(script[index + 1])
                    index += 1
                else:
                    quote = None
        elif character in {"'", '"'}:
            quote = character
        elif character == ";":
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
        index += 1
    remainder = "".join(current).strip()
    if remainder:
        statements.append(remainder)
    return statements


def _order_schema_statements(statements: list[str]) -> list[str]:
    create_pattern = re.compile(
        r'^\s*CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)',
        re.IGNORECASE,
    )
    reference_pattern = re.compile(
        r'\bREFERENCES\s+([A-Za-z_][A-Za-z0-9_]*)', re.IGNORECASE
    )
    table_statements: dict[str, str] = {}
    remaining: list[str] = []
    for statement in statements:
        match = create_pattern.match(statement)
        if match:
            table_statements[match.group(1).lower()] = statement
        else:
            remaining.append(statement)
    known_tables = set(table_statements)
    ordered: list[str] = []
    created: set[str] = set()
    while table_statements:
        ready = [
            name
            for name, statement in table_statements.items()
            if {
                reference.lower()
                for reference in reference_pattern.findall(statement)
                if reference.lower() != name and reference.lower() in known_tables
            }.issubset(created)
        ]
        if not ready:
            # Cyclic foreign keys are unusual in the legacy schema. Preserve
            # deterministic order so PostgreSQL reports the concrete conflict.
            ready = [next(iter(table_statements))]
        for name in ready:
            ordered.append(table_statements.pop(name))
            created.add(name)
    return ordered + remaining


def prepare_postgres_script(script: str) -> list[str]:
    return [translate_postgres_sql(statement) for statement in _order_schema_statements(_split_sql_script(script))]


class PostgresCursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def _row(self, values: Sequence[Any] | None) -> CompatRow | None:
        if values is None:
            return None
        columns = [item.name for item in self._cursor.description or ()]
        return CompatRow(columns, values)

    def fetchone(self) -> CompatRow | None:
        return self._row(self._cursor.fetchone())

    def fetchall(self) -> list[CompatRow]:
        return [self._row(item) for item in self._cursor.fetchall()]


class PostgresConnection:
    dialect = "postgresql"

    def __init__(
        self,
        database_url: str | None = None,
        value_adapter: Callable[[Any], Any] | None = None,
        *,
        connection: Any | None = None,
        return_connection: Callable[[Any], None] | None = None,
    ):
        if connection is None:
            if not database_url:
                raise ValueError("PostgreSQL database URL is required")
            import psycopg

            connection = psycopg.connect(database_url)
        self._connection = connection
        self._return_connection = return_connection
        self._closed = False
        self._value_adapter = value_adapter or (lambda value: value)

    def _require_open(self) -> Any:
        if self._closed:
            raise RuntimeError("Database connection is closed")
        return self._connection

    def execute(self, query: str, values: Sequence[Any] = ()) -> PostgresCursor:
        connection = self._require_open()
        pragma = _PRAGMA_TABLE_INFO.fullmatch(query)
        if pragma:
            query, values = postgres_table_info_query(pragma.group(1))
        elif query.strip().upper() == "PRAGMA FOREIGN_KEYS = ON":
            cursor = connection.cursor()
            cursor.execute("SELECT 1 WHERE FALSE")
            return PostgresCursor(cursor)
        else:
            query = translate_postgres_sql(query)
        adapted = tuple(self._value_adapter(value) for value in values)
        cursor = connection.cursor()
        cursor.execute(query, adapted)
        return PostgresCursor(cursor)

    def executescript(self, script: str) -> None:
        connection = self._require_open()
        for statement in prepare_postgres_script(script):
            cursor = connection.cursor()
            cursor.execute(statement)

    def acquire_session_advisory_lock(self, lock_id: int) -> None:
        cursor = self._require_open().cursor()
        cursor.execute("SELECT pg_advisory_lock(%s)", (lock_id,))

    def release_session_advisory_lock(self, lock_id: int) -> None:
        cursor = self._require_open().cursor()
        cursor.execute("SELECT pg_advisory_unlock(%s)", (lock_id,))

    def commit(self) -> None:
        self._require_open().commit()

    def rollback(self) -> None:
        self._require_open().rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._return_connection is None:
            self._connection.close()
            return
        try:
            # ``psycopg`` starts a transaction for ordinary reads. Closing a
            # non-pooled connection used to discard that transaction; reset it
            # before returning a pooled borrower to preserve the same contract.
            # A broken connection is still handed to the pool, which detects
            # it and schedules a replacement.
            try:
                self._connection.rollback()
            except Exception:
                pass
            self._return_connection(self._connection)
        except Exception:
            # Do not leave an unreturnable connection alive if a pool is
            # shutting down or rejects it for any reason.
            try:
                self._connection.close()
            except Exception:
                pass
            raise


def _new_postgres_pool(database_url: str) -> Any:
    try:
        from psycopg_pool import ConnectionPool
    except ImportError as error:  # pragma: no cover - guarded by requirements
        raise RuntimeError("psycopg_pool is required for PostgreSQL connections") from error

    pool = ConnectionPool(
        conninfo=database_url,
        min_size=POSTGRES_POOL_MIN_SIZE,
        max_size=POSTGRES_POOL_MAX_SIZE,
        timeout=POSTGRES_POOL_TIMEOUT_SECONDS,
        num_workers=1,
        open=False,
        name="catti-postgres",
    )
    pool.open(wait=False)
    return pool


def postgres_connection_pool(database_url: str) -> Any:
    """Return the process-local pool for the configured PostgreSQL target."""
    global _POSTGRES_POOL, _POSTGRES_POOL_DATABASE_URL

    with _POSTGRES_POOL_LOCK:
        if (
            _POSTGRES_POOL is not None
            and _POSTGRES_POOL_DATABASE_URL == database_url
        ):
            return _POSTGRES_POOL
        previous_pool = _POSTGRES_POOL
        pool = _new_postgres_pool(database_url)
        _POSTGRES_POOL = pool
        _POSTGRES_POOL_DATABASE_URL = database_url

    if previous_pool is not None:
        previous_pool.close()
    return pool


def close_postgres_connection_pool() -> None:
    """Close the current process-local PostgreSQL pool during API shutdown."""
    global _POSTGRES_POOL, _POSTGRES_POOL_DATABASE_URL

    with _POSTGRES_POOL_LOCK:
        pool = _POSTGRES_POOL
        _POSTGRES_POOL = None
        _POSTGRES_POOL_DATABASE_URL = None
    if pool is not None:
        pool.close()


def create_database_connection(
    database_url: str | None,
    sqlite_path: str | Path,
    *,
    value_adapter: Callable[[Any], Any] | None = None,
) -> sqlite3.Connection | PostgresConnection:
    if not database_url or database_url.startswith("sqlite"):
        path = sqlite_path
        if database_url and database_url.startswith("sqlite:///"):
            path = database_url.removeprefix("sqlite:///")
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection
    if database_url.startswith(("postgresql://", "postgres://")):
        pool = postgres_connection_pool(database_url)
        return PostgresConnection(
            value_adapter=value_adapter,
            connection=pool.getconn(),
            return_connection=pool.putconn,
        )
    raise ValueError("DATABASE_URL must use SQLite or PostgreSQL")
