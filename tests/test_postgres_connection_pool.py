from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.catti_api import db_compat


class FakeCursor:
    def __init__(self, connection: "FakeRawConnection"):
        self.connection = connection
        self.rowcount = 1
        self.description = ()

    def execute(self, query: str, values: tuple[object, ...] = ()) -> None:
        self.connection.executed.append((query, values))
        self.connection.in_transaction = True

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class FakeRawConnection:
    def __init__(self, identifier: int):
        self.identifier = identifier
        self.closed = False
        self.in_transaction = False
        self.rollback_count = 0
        self.commit_count = 0
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    def cursor(self) -> FakeCursor:
        if self.closed:
            raise RuntimeError("raw connection is closed")
        return FakeCursor(self)

    def commit(self) -> None:
        self.commit_count += 1
        self.in_transaction = False

    def rollback(self) -> None:
        self.rollback_count += 1
        self.in_transaction = False

    def close(self) -> None:
        self.closed = True


class FakeConnectionPool:
    """Small synchronous stand-in for psycopg_pool's borrower semantics."""

    def __init__(self, *, max_size: int = 2):
        self.max_size = max_size
        self._next_identifier = 0
        self._available: list[FakeRawConnection] = []
        self._in_use: set[FakeRawConnection] = set()
        self._lock = threading.Lock()
        self.discarded: list[FakeRawConnection] = []
        self.closed = False

    def getconn(self) -> FakeRawConnection:
        with self._lock:
            if self.closed:
                raise RuntimeError("pool is closed")
            if self._available:
                connection = self._available.pop()
            elif len(self._in_use) < self.max_size:
                self._next_identifier += 1
                connection = FakeRawConnection(self._next_identifier)
            else:
                raise TimeoutError("pool exhausted")
            self._in_use.add(connection)
            return connection

    def putconn(self, connection: FakeRawConnection) -> None:
        with self._lock:
            assert connection in self._in_use
            self._in_use.remove(connection)
            if connection.closed:
                self.discarded.append(connection)
                return
            # This is the reset guarantee provided by psycopg_pool when a
            # borrower returns an active transaction.
            if connection.in_transaction:
                connection.rollback()
            self._available.append(connection)

    def close(self) -> None:
        with self._lock:
            self.closed = True


@pytest.fixture
def fake_postgres_pool(monkeypatch):
    db_compat.close_postgres_connection_pool()
    pools: list[FakeConnectionPool] = []

    def create_pool(_: str) -> FakeConnectionPool:
        pool = FakeConnectionPool()
        pools.append(pool)
        return pool

    monkeypatch.setattr(db_compat, "_new_postgres_pool", create_pool)
    try:
        yield pools
    finally:
        db_compat.close_postgres_connection_pool()


def postgres_connection() -> db_compat.PostgresConnection:
    connection = db_compat.create_database_connection(
        "postgresql://pool-test.invalid/catti",
        Path("ignored.db"),
    )
    assert isinstance(connection, db_compat.PostgresConnection)
    return connection


def test_postgres_pool_reuses_returned_connection(fake_postgres_pool):
    first = postgres_connection()
    first_raw = first._connection
    first.close()

    second = postgres_connection()
    try:
        assert second._connection is first_raw
        assert len(fake_postgres_pool) == 1
    finally:
        second.close()


def test_postgres_pool_concurrent_borrowers_are_distinct(fake_postgres_pool):
    barrier = threading.Barrier(2)
    raw_identifiers: list[int] = []
    errors: list[BaseException] = []

    def borrow_until_peer_arrives() -> None:
        try:
            connection = postgres_connection()
            try:
                raw_identifiers.append(connection._connection.identifier)
                barrier.wait(timeout=2)
            finally:
                connection.close()
        except BaseException as error:  # pragma: no cover - assertion below
            errors.append(error)

    first = threading.Thread(target=borrow_until_peer_arrives)
    second = threading.Thread(target=borrow_until_peer_arrives)
    first.start()
    second.start()
    first.join(timeout=3)
    second.join(timeout=3)

    assert not errors
    assert len(raw_identifiers) == 2
    assert len(set(raw_identifiers)) == 2


def test_postgres_pool_exhaustion_does_not_share_an_active_connection(
    fake_postgres_pool,
):
    first = postgres_connection()
    second = postgres_connection()
    try:
        with pytest.raises(TimeoutError, match="pool exhausted"):
            postgres_connection()
        assert first._connection is not second._connection
    finally:
        first.close()
        second.close()


def test_postgres_pool_discards_broken_connection_and_recovers(fake_postgres_pool):
    first = postgres_connection()
    broken = first._connection
    broken.close()
    first.close()

    second = postgres_connection()
    try:
        assert second._connection is not broken
        assert fake_postgres_pool[0].discarded == [broken]
    finally:
        second.close()


def test_postgres_pool_rolls_back_before_reusing_borrower(fake_postgres_pool):
    first = postgres_connection()
    raw = first._connection
    first.execute("UPDATE example SET value = ?", ("uncommitted",))
    first.close()

    second = postgres_connection()
    try:
        assert second._connection is raw
        assert raw.rollback_count == 1
        assert raw.in_transaction is False
    finally:
        second.close()


def test_postgres_connection_cannot_be_used_after_returning_to_pool(fake_postgres_pool):
    connection = postgres_connection()
    connection.close()

    with pytest.raises(RuntimeError, match="closed"):
        connection.execute("SELECT 1")


def test_sqlite_database_factory_does_not_create_a_postgres_pool(
    tmp_path, monkeypatch
):
    db_compat.close_postgres_connection_pool()
    created = False

    def unexpected_pool(_: str):
        nonlocal created
        created = True
        raise AssertionError("SQLite must not create a PostgreSQL pool")

    monkeypatch.setattr(db_compat, "_new_postgres_pool", unexpected_pool)
    connection = db_compat.create_database_connection(None, tmp_path / "local.db")
    try:
        assert isinstance(connection, sqlite3.Connection)
        connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
    finally:
        connection.close()
    assert created is False


def test_postgres_pool_factory_uses_the_small_process_local_configuration(
    monkeypatch,
):
    captured: dict[str, object] = {}

    class CapturingPool:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def open(self, *, wait: bool) -> None:
            captured["open_wait"] = wait

    monkeypatch.setitem(
        __import__("sys").modules,
        "psycopg_pool",
        SimpleNamespace(ConnectionPool=CapturingPool),
    )

    db_compat._new_postgres_pool("postgresql://pool-test.invalid/catti")

    assert captured["min_size"] == 1
    assert captured["max_size"] == 2
    assert captured["num_workers"] == 1
    assert captured["open"] is False
    assert captured["open_wait"] is False
