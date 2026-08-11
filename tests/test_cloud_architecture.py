import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "catti-cloud-test.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email, name):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": "test-password-123", "display_name": name},
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client, response.json()["user"]


def test_registration_and_submission_platform_switches_are_enforced(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    changed = owner.patch(
        "/api/v1/admin/settings",
        json={
            "registration_enabled": False,
            "submissions_enabled": False,
            "anonymous_library_enabled": True,
            "reason": "temporarily closed",
        },
    )
    assert changed.status_code == 200

    blocked_registration = TestClient(app_module.app).post(
        "/api/auth/register",
        json={
            "email": "closed@example.test",
            "password": "test-password-456",
            "display_name": "Closed",
        },
    )
    assert blocked_registration.status_code == 403

    connection = app_module.connect()
    connection.execute(
        "UPDATE users SET role = 'contributor' WHERE id = ?",
        (app_module.DEFAULT_OWNER_ID,),
    )
    connection.commit()
    connection.close()
    blocked_submission = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": "missing"},
    )
    assert blocked_submission.status_code == 403


def test_health_endpoint_is_anonymous_and_reports_backend_mode(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    response = TestClient(app_module.app).get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["database"] == "sqlite"
    assert "supabase_service_role_key" not in response.text


def test_unverified_account_can_edit_profile_but_cannot_write_learning_data(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "owner@example.test", "Owner")
    connection = app_module.connect()
    connection.execute("UPDATE users SET email_verified = 0 WHERE id = ?", (user["id"],))
    connection.commit()
    connection.close()

    profile = client.patch(
        "/api/v1/me",
        json={"username": "owner_user", "display_name": "Owner User"},
    )
    assert profile.status_code == 200
    avatar = client.post(
        "/api/v1/me/avatar",
        files={"file": ("avatar.png", b"small-avatar", "image/png")},
    )
    assert avatar.status_code == 200
    denied = client.post(
        "/api/materials",
        json={"title": "No", "text": "本文", "language_pair": "ja-zh"},
    )
    assert denied.status_code == 403


def test_reviewer_can_publish_content_with_reason_and_audit(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    reviewer, reviewer_user = register(app_module, "reviewer@example.test", "Reviewer")
    owner.patch(
        f"/api/v1/admin/users/{reviewer_user['id']}",
        json={"role": "reviewer", "status": "active", "reason": "review duty"},
    )
    material = owner.post(
        "/api/materials",
        json={"title": "Public", "text": "本文", "language_pair": "ja-zh"},
    ).json()
    submitted = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    ).json()
    approved = reviewer.post(
        f"/api/v1/admin/submissions/{submitted['id']}/decision",
        json={"decision": "approved", "reason": "snapshot verified"},
    )
    assert approved.status_code == 200

    content = reviewer.get("/api/v1/admin/content")
    assert content.status_code == 200
    listed = next(
        item
        for item in content.json()["items"]
        if item["resource_id"] == material["id"]
    )
    assert content.json()["materials"][0]["id"] == listed["id"]
    assert set(content.json()) >= {"materials", "translations", "references", "sources"}
    assert listed["resource_type"] == "materials"
    assert listed["origin_resource_type"] == "material"
    assert listed["approved_submission"] is True
    assert "text" not in listed
    assert "current_text" not in listed

    published = reviewer.post(
        f"/api/v1/admin/content/materials/{material['id']}/publish",
        json={"reason": "source verified"},
    )
    assert published.status_code == 200
    assert published.json()["visibility"] == "public"
    audit = owner.get("/api/v1/admin/audit").json()["items"]
    assert any(item["action"] == "content.published" for item in audit)

    unsubmitted = owner.post(
        "/api/materials",
        json={"title": "Not reviewed", "text": "本文", "language_pair": "ja-zh"},
    ).json()
    denied = reviewer.post(
        f"/api/v1/admin/content/materials/{unsubmitted['id']}/publish",
        json={"reason": "should not bypass review"},
    )
    assert denied.status_code == 409

    legacy = reviewer.post(f"/api/admin/materials/{material['id']}/publish", json={})
    assert legacy.status_code == 410
    assert "api/v1/admin/content" in legacy.json()["detail"]


def test_task_claim_uses_lease_and_recovers_expired_work(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.tasks import claim_next_task

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('task-one', ?, 'ocr', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    first = claim_next_task(connection, "worker-a", lease_seconds=60)
    second = claim_next_task(connection, "worker-b", lease_seconds=60)
    assert first["id"] == "task-one"
    assert second is None
    connection.execute(
        "UPDATE processing_tasks SET lease_expires_at = ? WHERE id = 'task-one'",
        ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),),
    )
    connection.commit()
    recovered = claim_next_task(connection, "worker-b", lease_seconds=60)
    assert recovered["id"] == "task-one"
    assert recovered["locked_by"] == "worker-b"
    connection.close()


def test_expired_lease_rejects_renew_finish_and_fail(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.tasks import (
        claim_next_task,
        fail_task,
        finish_task,
        renew_lease,
    )

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('expired-fence-task', ?, 'import', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    claimed = claim_next_task(connection, "worker-a", lease_seconds=60)
    lease_token = claimed["lease_token"]
    connection.execute(
        "UPDATE processing_tasks SET lease_expires_at = ? WHERE id = ?",
        (
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            "expired-fence-task",
        ),
    )
    connection.commit()

    assert renew_lease(
        connection, "expired-fence-task", "worker-a", lease_token
    ) is False
    assert finish_task(
        connection,
        "expired-fence-task",
        "worker-a",
        lease_token,
        result_json='{"stale": true}',
    ) is False
    assert fail_task(
        connection,
        "expired-fence-task",
        "worker-a",
        lease_token,
        "stale failure",
    ) is None
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'expired-fence-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "running"
    assert task["result_json"] is None
    assert task["error"] is None


def test_fencing_token_blocks_old_handler_after_same_worker_reclaims(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.tasks import claim_next_task, fail_task, finish_task, renew_lease

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('same-worker-fence', ?, 'import', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    first = claim_next_task(connection, "same-worker", lease_seconds=60)
    connection.execute(
        "UPDATE processing_tasks SET lease_expires_at = ? WHERE id = ?",
        (
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            "same-worker-fence",
        ),
    )
    connection.commit()
    second = claim_next_task(connection, "same-worker", lease_seconds=60)

    assert first["lease_token"] != second["lease_token"]
    assert renew_lease(
        connection, "same-worker-fence", "same-worker", first["lease_token"]
    ) is False
    assert finish_task(
        connection,
        "same-worker-fence",
        "same-worker",
        first["lease_token"],
        result_json='{"stale": true}',
    ) is False
    assert fail_task(
        connection,
        "same-worker-fence",
        "same-worker",
        first["lease_token"],
        "stale failure",
    ) is None
    current = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'same-worker-fence'"
        ).fetchone()
    )
    connection.close()
    assert current["status"] == "running"
    assert current["lease_token"] == second["lease_token"]
    assert current["result_json"] is None
    assert current["error"] is None


def test_postgres_task_claim_uses_skip_locked():
    from backend.catti_api.tasks import claim_select_query

    sqlite_query = claim_select_query("sqlite")
    postgres_query = claim_select_query("postgresql")

    assert "FOR UPDATE SKIP LOCKED" not in sqlite_query
    assert "FOR UPDATE SKIP LOCKED" in postgres_query
    assert postgres_query.rstrip().endswith("LIMIT 1 FOR UPDATE SKIP LOCKED")
    assert "julianday('now')" in sqlite_query
    assert "CURRENT_TIMESTAMP" in postgres_query


def test_sqlite_claim_uses_database_clock_when_worker_clock_is_skewed(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.catti_api.tasks as tasks

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('clock-skew-task', ?, 'import', 'queued', '{}', ?, ?, 0, 3,
                datetime('now', '-1 minute'))""",
        (app_module.DEFAULT_OWNER_ID, created, created),
    )
    connection.commit()
    monkeypatch.setattr(
        tasks,
        "_now",
        lambda: datetime(2000, 1, 1, tzinfo=timezone.utc),
    )

    claimed = tasks.claim_next_task(connection, "worker-clock", lease_seconds=60)
    connection.close()

    assert claimed["id"] == "clock-skew-task"
    assert claimed["lease_expires_at"].startswith(str(datetime.now().year))


def test_failed_task_is_requeued_until_attempt_budget_is_exhausted(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.tasks import claim_next_task, fail_task

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('retry-task', ?, 'import', 'queued', '{}', ?, ?, 0, 2, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    first = claim_next_task(connection, "worker-a")
    assert first["attempt_count"] == 1
    assert fail_task(
        connection,
        "retry-task",
        "worker-a",
        first["lease_token"],
        "temporary",
        retry_delay_seconds=0,
    )["status"] == "queued"
    second = claim_next_task(connection, "worker-a")
    assert second["attempt_count"] == 2
    assert fail_task(
        connection,
        "retry-task",
        "worker-a",
        second["lease_token"],
        "permanent",
        retry_delay_seconds=0,
    )["status"] == "failed"
    connection.close()


@pytest.mark.parametrize(
    ("dialect", "clock_sql", "duration_value"),
    [
        (
            "sqlite",
            "next_attempt_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', ?)",
            "+45 seconds",
        ),
        (
            "postgresql",
            "next_attempt_at = CAST(CURRENT_TIMESTAMP + (? * INTERVAL '1 second') AS TEXT)",
            45,
        ),
    ],
)
def test_fail_task_retry_uses_database_clock_sql(
    monkeypatch, dialect, clock_sql, duration_value
):
    import backend.catti_api.tasks as tasks

    statements = []

    class Cursor:
        rowcount = 1

        def __init__(self, value=None):
            self.value = value

        def fetchone(self):
            return self.value

    class Connection:
        def __init__(self):
            self.dialect = dialect
            self.select_count = 0

        def execute(self, query, values=()):
            statements.append((query, values))
            if query.lstrip().startswith("SELECT"):
                self.select_count += 1
                if self.select_count == 1:
                    return Cursor({"attempt_count": 1, "max_attempts": 3})
                return Cursor({"id": "retry-clock", "status": "queued"})
            return Cursor()

        def commit(self):
            pass

    monkeypatch.setattr(
        tasks,
        "_now",
        lambda: (_ for _ in ()).throw(AssertionError("local clock was used")),
    )
    result = tasks.fail_task(
        Connection(),
        "retry-clock",
        "worker-a",
        "lease-token",
        "temporary",
        retry_delay_seconds=45,
    )

    update_query, update_values = next(
        item for item in statements if item[0].lstrip().startswith("UPDATE")
    )
    assert result["status"] == "queued"
    assert clock_sql in update_query
    assert duration_value in update_values


@pytest.mark.parametrize(
    ("racing_update", "expected_status", "expected_owner"),
    [
        (
            """UPDATE processing_tasks SET status = 'cancelled', locked_by = NULL,
            lease_expires_at = NULL WHERE id = 'failure-race-task'""",
            "cancelled",
            None,
        ),
        (
            """UPDATE processing_tasks SET status = 'running', locked_by = 'worker-b'
            WHERE id = 'failure-race-task'""",
            "running",
            "worker-b",
        ),
    ],
)
def test_fail_task_does_not_overwrite_cancel_or_new_owner(
    tmp_path, monkeypatch, racing_update, expected_status, expected_owner
):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.tasks import fail_task

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, locked_by, lease_token, lease_expires_at,
         next_attempt_at)
        VALUES ('failure-race-task', ?, 'import', 'running', '{}', ?, ?, 1, 3,
                'worker-a', 'race-token', ?, ?)""",
        (
            app_module.DEFAULT_OWNER_ID,
            created,
            created,
            (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
            created,
        ),
    )
    connection.commit()

    class RacingConnection:
        def __init__(self, inner):
            self.inner = inner
            self.raced = False

        def execute(self, query, values=()):
            if not self.raced and query.lstrip().startswith(
                "UPDATE processing_tasks SET status = ?"
            ):
                self.raced = True
                racing_connection = app_module.connect()
                racing_connection.execute(racing_update)
                racing_connection.commit()
                racing_connection.close()
            return self.inner.execute(query, values)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    result = fail_task(
        RacingConnection(connection),
        "failure-race-task",
        "worker-a",
        "race-token",
        "handler failed",
        retry_delay_seconds=0,
    )
    actual = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'failure-race-task'"
        ).fetchone()
    )
    connection.close()
    assert result is None
    assert actual["status"] == expected_status
    assert actual["locked_by"] == expected_owner
    assert actual["error"] is None


def test_lease_heartbeat_renews_on_an_independent_connection_without_sleep(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker
    from backend.catti_api.tasks import claim_next_task

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('heartbeat-task', ?, 'import', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    claimed = claim_next_task(connection, "worker-a", lease_seconds=60)
    original_expiry = claimed["lease_expires_at"]
    heartbeat_connections = []
    waits = iter([False, True])

    def connect_for_heartbeat():
        heartbeat_connection = app_module.connect()
        heartbeat_connections.append(heartbeat_connection)
        return heartbeat_connection

    heartbeat = worker.LeaseHeartbeat(
        "heartbeat-task",
        "worker-a",
        claimed["lease_token"],
        lease_seconds=120,
        interval_seconds=20,
        connect_factory=connect_for_heartbeat,
        wait_for_interval=lambda _seconds: next(waits),
    )
    heartbeat.run()

    renewed = connection.execute(
        "SELECT lease_expires_at FROM processing_tasks WHERE id = 'heartbeat-task'"
    ).fetchone()[0]
    connection.close()
    assert len(heartbeat_connections) == 1
    assert renewed > original_expiry
    assert heartbeat.lease_lost is False


def test_lease_heartbeat_retries_transient_database_error(monkeypatch):
    import backend.worker as worker

    attempts = 0
    waits = iter([False, False, True])

    class Connection:
        def close(self):
            pass

    def connect_for_heartbeat():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return Connection()

    monkeypatch.setattr(worker, "renew_lease", lambda *_args, **_kwargs: True)
    heartbeat = worker.LeaseHeartbeat(
        "transient-heartbeat",
        "worker-a",
        "lease-token",
        lease_seconds=120,
        interval_seconds=20,
        connect_factory=connect_for_heartbeat,
        wait_for_interval=lambda _seconds: next(waits),
    )

    heartbeat.run()

    assert attempts == 2
    assert heartbeat.lease_lost is False


def test_lease_heartbeat_success_refreshes_transient_error_safety_deadline(
    monkeypatch
):
    import backend.worker as worker

    attempts = 0
    waits = iter([False, False, False, True])

    class Connection:
        def close(self):
            pass

    def renew(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise sqlite3.OperationalError("database is locked")
        return True

    def monotonic():
        return {0: 0.0, 1: 30.0, 2: 90.0, 3: 100.0}[attempts]

    monkeypatch.setattr(worker, "renew_lease", renew)
    heartbeat = worker.LeaseHeartbeat(
        "refresh-heartbeat",
        "worker-a",
        "lease-token",
        lease_seconds=120,
        interval_seconds=40,
        connect_factory=Connection,
        wait_for_interval=lambda _seconds: next(waits),
        monotonic=monotonic,
    )

    heartbeat.run()

    assert attempts == 3
    assert heartbeat.lease_lost is False
    assert heartbeat._renewal_deadline == 180.0


def test_lease_heartbeat_marks_lost_after_transient_errors_cross_safety_deadline():
    import backend.worker as worker

    clock = iter([0.0, 81.0])
    heartbeat = worker.LeaseHeartbeat(
        "expired-heartbeat",
        "worker-a",
        "lease-token",
        lease_seconds=120,
        interval_seconds=40,
        connect_factory=lambda: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
        wait_for_interval=lambda _seconds: False,
        monotonic=lambda: next(clock),
    )

    heartbeat.run()

    assert heartbeat.lease_lost is True


def test_worker_stops_and_joins_heartbeat_after_handler(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    events = []

    class FakeHeartbeat:
        lease_lost = False

        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

        def join(self):
            events.append("join")

    heartbeat_arguments = {}

    def heartbeat_factory(**kwargs):
        heartbeat_arguments.update(kwargs)
        return FakeHeartbeat()

    def handler(_payload):
        events.append("handler")
        return {"ok": True}

    worker.register_handler("heartbeat_success", handler)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('heartbeat-success', ?, 'heartbeat_success', 'queued', '{}',
                ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once(
        "worker-a",
        lease_seconds=120,
        heartbeat_interval_seconds=20,
        heartbeat_factory=heartbeat_factory,
    ) is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'heartbeat-success'"
        ).fetchone()
    )
    connection.close()
    assert events == ["start", "handler", "stop", "join"]
    assert heartbeat_arguments["lease_token"]
    assert task["lease_token"] is None
    assert task["status"] == "completed"


def test_worker_discards_handler_result_after_lease_is_lost(
    tmp_path, monkeypatch, caplog
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    class LostHeartbeat:
        lease_lost = True

        def start(self):
            pass

        def stop(self):
            pass

        def join(self):
            pass

    def handler(_payload):
        connection = app_module.connect()
        connection.execute(
            """UPDATE processing_tasks SET locked_by = 'worker-b'
            WHERE id = 'lost-lease-task'"""
        )
        connection.commit()
        connection.close()
        return {"must_not_be_stored": True}

    worker.register_handler("lost_lease", handler)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('lost-lease-task', ?, 'lost_lease', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once(
        "worker-a", heartbeat_factory=lambda **_kwargs: LostHeartbeat()
    ) is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'lost-lease-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "running"
    assert task["locked_by"] == "worker-b"
    assert task["result_json"] is None
    assert "discard" in caplog.text.lower()


def test_worker_sets_processing_task_context_and_independent_lease_guard(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    real_connect = worker.connect
    opened_connections = []

    def tracked_connect():
        connection = real_connect()
        opened_connections.append(connection)
        return connection

    observed = {}

    def handler(_payload):
        observed["task_id"] = app_module.CURRENT_PROCESSING_TASK_ID.get()
        app_module.assert_processing_lease()
        return {"ok": True}

    monkeypatch.setattr(worker, "connect", tracked_connect)
    worker.register_handler("guard_context", handler)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('guard-context-task', ?, 'guard_context', 'queued', '{}',
                ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once("worker-a") is True
    assert observed["task_id"] == "guard-context-task"
    assert len(opened_connections) >= 2
    assert app_module.CURRENT_PROCESSING_TASK_ID.get() is None


def test_processing_lease_loss_is_discarded_without_failing_task(
    tmp_path, monkeypatch, caplog
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    def handler(_payload):
        connection = app_module.connect()
        connection.execute(
            """UPDATE processing_tasks
            SET locked_by = 'worker-b', lease_token = 'replacement-token'
            WHERE id = 'guard-lost-task'"""
        )
        connection.commit()
        connection.close()
        app_module.assert_processing_lease()

    worker.register_handler("guard_lost", handler)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('guard-lost-task', ?, 'guard_lost', 'queued', '{}',
                ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once("worker-a") is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'guard-lost-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "running"
    assert task["locked_by"] == "worker-b"
    assert task["lease_token"] == "replacement-token"
    assert task["error"] is None
    assert "lease" in caplog.text.lower()


def test_worker_finishes_existing_result_without_invoking_handler(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    def handler(_payload):
        raise AssertionError("cached result must skip the handler")

    worker.register_handler("cached_result", handler)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, result_json, created_at,
         updated_at, attempt_count, max_attempts, next_attempt_at)
        VALUES ('cached-result-task', ?, 'cached_result', 'queued', '{}',
                '{"draft_id":"draft-stable"}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once("worker-a") is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'cached-result-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "completed"
    assert json.loads(task["result_json"]) == {"draft_id": "draft-stable"}


def test_worker_timing_is_configurable_and_rejects_slow_heartbeat(monkeypatch):
    import backend.worker as worker

    monkeypatch.setenv("CATTI_WORKER_LEASE_SECONDS", "90")
    monkeypatch.setenv("CATTI_WORKER_HEARTBEAT_SECONDS", "20")
    assert worker.worker_timing_from_env() == (90.0, 20.0)

    monkeypatch.setenv("CATTI_WORKER_HEARTBEAT_SECONDS", "45")
    with pytest.raises(ValueError, match="less than half"):
        worker.worker_timing_from_env()


def test_worker_closes_connection_when_claim_raises(monkeypatch):
    import backend.worker as worker

    class FailingConnection:
        closed = False

        def close(self):
            self.closed = True

    connection = FailingConnection()
    monkeypatch.setattr(worker, "connect", lambda: connection)
    monkeypatch.setattr(
        worker,
        "claim_next_task",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked")
        ),
    )

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        worker.run_once("worker-a")
    assert connection.closed is True


def test_worker_main_retries_transient_database_error(monkeypatch, capsys):
    import backend.worker as worker

    attempts = iter(
        [sqlite3.OperationalError("database is locked"), KeyboardInterrupt()]
    )
    sleeps = []
    monkeypatch.setattr(worker, "initialize", lambda: None)
    monkeypatch.setattr(
        worker,
        "run_once",
        lambda *_args, **_kwargs: (
            (_ for _ in ()).throw(error)
            if isinstance((error := next(attempts)), BaseException)
            else error
        ),
    )
    monkeypatch.setattr(worker.time, "sleep", sleeps.append)
    monkeypatch.setenv("CATTI_WORKER_POLL_SECONDS", "0.2")

    with pytest.raises(KeyboardInterrupt):
        worker.main()

    assert sleeps == [0.2]
    stderr = capsys.readouterr().err
    assert "database is locked" in stderr
    assert "Traceback" not in stderr


def test_worker_marks_unknown_task_kind_as_permanent_failure(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker

    worker.HANDLERS.pop("unknown_kind", None)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('unknown-task', ?, 'unknown_kind', 'queued', '{}', ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once("test-worker") is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'unknown-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "failed"
    assert task["attempt_count"] == 1
    assert "No worker handler" in task["error"]


def test_worker_keeps_http_4xx_as_permanent_failure(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    import backend.worker as worker
    from fastapi import HTTPException

    def reject(_payload):
        raise HTTPException(status_code=422, detail="invalid task payload")

    worker.register_handler("permanent_rejection", reject)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         attempt_count, max_attempts, next_attempt_at)
        VALUES ('permanent-task', ?, 'permanent_rejection', 'queued', '{}',
                ?, ?, 0, 3, ?)""",
        (app_module.DEFAULT_OWNER_ID, created, created, created),
    )
    connection.commit()
    connection.close()

    assert worker.run_once("worker-a") is True
    connection = app_module.connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'permanent-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "failed"
    assert task["attempt_count"] == 1
    assert task["error"] == "invalid task payload"


def test_enqueue_reuses_completed_task_for_same_owner_and_idempotency_key(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)

    first = app_module.enqueue_processing_task(
        "evaluation", {"request": 1}, idempotency_key="same-request"
    )
    connection = app_module.connect()
    connection.execute(
        "UPDATE processing_tasks SET status = 'completed' WHERE id = ?",
        (first["id"],),
    )
    connection.commit()
    connection.close()

    repeated = app_module.enqueue_processing_task(
        "evaluation", {"request": 1}, idempotency_key="same-request"
    )
    assert repeated["id"] == first["id"]
    assert repeated["status"] == "completed"


def test_enqueue_replaces_completed_evaluation_when_its_report_failed(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)

    first = app_module.enqueue_processing_task(
        "evaluation", {"request": 1}, idempotency_key="failed-evaluation"
    )
    connection = app_module.connect()
    connection.execute(
        """UPDATE processing_tasks
        SET status = 'completed', result_json = ? WHERE id = ?""",
        (json.dumps({"report": {"status": "failed"}}), first["id"]),
    )
    connection.commit()
    connection.close()

    repeated = app_module.enqueue_processing_task(
        "evaluation", {"request": 1}, idempotency_key="failed-evaluation"
    )

    assert repeated["id"] != first["id"]
    assert repeated["status"] == "queued"
    connection = app_module.connect()
    original = dict(
        connection.execute(
            "SELECT idempotency_key FROM processing_tasks WHERE id = ?", (first["id"],)
        ).fetchone()
    )
    connection.close()
    assert original["idempotency_key"].endswith(f":superseded:{first['id']}")


def test_enqueue_allows_repeated_null_idempotency_keys(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)

    first = app_module.enqueue_processing_task("evaluation", {"request": 1})
    second = app_module.enqueue_processing_task("evaluation", {"request": 1})

    assert first["id"] != second["id"]
    connection = app_module.connect()
    count = connection.execute(
        "SELECT COUNT(*) FROM processing_tasks WHERE idempotency_key IS NULL"
    ).fetchone()[0]
    connection.close()
    assert count == 2


def test_enqueue_allows_same_idempotency_key_for_different_owners(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)

    first_owner = app_module.CURRENT_OWNER_ID.set("owner-a")
    try:
        first = app_module.enqueue_processing_task(
            "evaluation", {"request": 1}, idempotency_key="shared-key"
        )
    finally:
        app_module.CURRENT_OWNER_ID.reset(first_owner)
    second_owner = app_module.CURRENT_OWNER_ID.set("owner-b")
    try:
        second = app_module.enqueue_processing_task(
            "evaluation", {"request": 1}, idempotency_key="shared-key"
        )
    finally:
        app_module.CURRENT_OWNER_ID.reset(second_owner)

    assert first["id"] != second["id"]
    assert first["owner_id"] == "owner-a"
    assert second["owner_id"] == "owner-b"


def test_enqueue_is_atomic_for_concurrent_owner_idempotency_key(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    barrier = threading.Barrier(2)

    def synchronized_identifier(prefix):
        barrier.wait(timeout=5)
        return f"{prefix}_{threading.get_ident()}"

    monkeypatch.setattr(app_module, "identifier", synchronized_identifier)

    def enqueue():
        return app_module.enqueue_processing_task(
            "evaluation", {"request": 1}, idempotency_key="concurrent-request"
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(enqueue)
        second_future = executor.submit(enqueue)
        first = first_future.result(timeout=10)
        second = second_future.result(timeout=10)

    connection = app_module.connect()
    count = connection.execute(
        """SELECT COUNT(*) FROM processing_tasks
        WHERE owner_id = ? AND idempotency_key = 'concurrent-request'""",
        (app_module.DEFAULT_OWNER_ID,),
    ).fetchone()[0]
    connection.close()
    assert first["id"] == second["id"]
    assert count == 1


def test_processing_task_idempotency_migration_deduplicates_and_adds_unique_index(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        "DROP INDEX IF EXISTS idx_processing_tasks_owner_idempotency"
    )
    connection.execute("DELETE FROM schema_migrations WHERE version = 16")
    for task_id, status, task_created in (
        ("old-task", "completed", "2026-08-05T00:00:00+00:00"),
        ("new-task", "queued", "2026-08-05T00:00:01+00:00"),
    ):
        connection.execute(
            """INSERT INTO processing_tasks
            (id, owner_id, kind, status, payload_json, created_at, updated_at,
             attempt_count, max_attempts, idempotency_key, next_attempt_at)
            VALUES (?, ?, 'evaluation', ?, '{}', ?, ?, 0, 3,
                    'migration-request', ?)""",
            (
                task_id,
                app_module.DEFAULT_OWNER_ID,
                status,
                task_created,
                task_created,
                created,
            ),
        )
    connection.commit()
    connection.close()

    app_module.initialize()
    connection = app_module.connect()
    keyed = connection.execute(
        """SELECT id FROM processing_tasks
        WHERE owner_id = ? AND idempotency_key = 'migration-request'""",
        (app_module.DEFAULT_OWNER_ID,),
    ).fetchall()
    index_sql = connection.execute(
        """SELECT sql FROM sqlite_schema
        WHERE type = 'index'
          AND name = 'idx_processing_tasks_owner_idempotency'"""
    ).fetchone()
    connection.close()
    assert [item[0] for item in keyed] == ["new-task"]
    assert "UNIQUE INDEX" in index_sql[0].upper()
    assert "idempotency_key IS NOT NULL" in index_sql[0]


def test_idempotency_migration_prefers_latest_active_and_cancels_active_duplicates(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.migration import ensure_processing_task_idempotency_uniqueness

    connection = app_module.connect()
    connection.execute("DROP INDEX idx_processing_tasks_owner_idempotency")
    fixtures = [
        ("running-old", "running", "2026-08-05T00:00:01+00:00"),
        ("queued-old", "queued", "2026-08-05T00:00:02+00:00"),
        ("running-new", "running", "2026-08-05T00:00:03+00:00"),
        ("completed-newer", "completed", "2026-08-05T00:00:04+00:00"),
        ("failed-newest", "failed", "2026-08-05T00:00:05+00:00"),
    ]
    for task_id, status, updated_at in fixtures:
        active = status in {"queued", "running"}
        connection.execute(
            """INSERT INTO processing_tasks
            (id, owner_id, kind, status, payload_json, created_at, updated_at,
             attempt_count, max_attempts, idempotency_key, locked_by,
             lease_token, lease_expires_at, next_attempt_at)
            VALUES (?, ?, 'evaluation', ?, '{}', ?, ?, 0, 3, 'priority-key',
                    ?, ?, ?, ?)""",
            (
                task_id,
                app_module.DEFAULT_OWNER_ID,
                status,
                updated_at,
                updated_at,
                "worker-old" if active else None,
                f"token-{task_id}" if active else None,
                "2099-01-01T00:00:00+00:00" if active else None,
                updated_at,
            ),
        )
    ensure_processing_task_idempotency_uniqueness(connection)
    connection.commit()
    migrated = {
        item["id"]: dict(item)
        for item in connection.execute(
            "SELECT * FROM processing_tasks WHERE id LIKE '%-old' OR id LIKE '%-new%'"
        ).fetchall()
    }
    connection.close()

    assert migrated["running-new"]["idempotency_key"] == "priority-key"
    for task_id in ("running-old", "queued-old"):
        assert migrated[task_id]["status"] == "cancelled"
        assert migrated[task_id]["locked_by"] is None
        assert migrated[task_id]["lease_token"] is None
        assert migrated[task_id]["lease_expires_at"] is None
        assert migrated[task_id]["idempotency_key"] is None
    assert migrated["completed-newer"]["status"] == "completed"
    assert migrated["completed-newer"]["idempotency_key"] is None
    assert migrated["failed-newest"]["status"] == "failed"
    assert migrated["failed-newest"]["idempotency_key"] is None


def test_enqueue_does_not_reread_or_swallow_non_integrity_error(monkeypatch):
    app_module = importlib.import_module("backend.app")

    class Cursor:
        def __init__(self, item=None):
            self.item = item

        def fetchone(self):
            return self.item

    class FailingConnection:
        def __init__(self):
            self.selects = 0
            self.closed = False

        def execute(self, query, _values=()):
            if query.lstrip().startswith("SELECT * FROM processing_tasks"):
                self.selects += 1
                return Cursor(
                    None
                    if self.selects == 1
                    else {
                        "id": "unrelated-existing",
                        "owner_id": app_module.DEFAULT_OWNER_ID,
                    }
                )
            if query.lstrip().startswith("INSERT INTO processing_tasks"):
                raise RuntimeError("network transport failed")
            raise AssertionError(query)

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    connection = FailingConnection()
    monkeypatch.setattr(app_module, "connect", lambda: connection)

    with pytest.raises(RuntimeError, match="network transport failed"):
        app_module.enqueue_processing_task(
            "evaluation", {}, idempotency_key="same-key"
        )

    assert connection.selects == 1
    assert connection.closed is True


def test_alembic_fresh_upgrade_reaches_current_security_head(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    from backend.catti_api.models import Base

    database_path = tmp_path / "alembic-fencing.db"
    database_url = f"sqlite:///{database_path.as_posix()}"
    Base.metadata.create_all(create_engine(database_url))
    config = Config(str(Path(__file__).parents[1] / "backend" / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)

    command.stamp(config, "20260805_04")
    command.upgrade(config, "head")

    connection = sqlite3.connect(database_path)
    columns = {
        item[1] for item in connection.execute("PRAGMA table_info(processing_tasks)")
    }
    revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    indexes = {
        item[1] for item in connection.execute("PRAGMA index_list(users)")
    }
    tables = {
        item[0]
        for item in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    connection.close()
    assert "lease_token" in columns
    assert "idx_users_email_normalized" in indexes
    assert {"training_sessions", "training_daily_summaries"} <= tables
    assert revision == "20260812_08"


def test_pdf_reprocess_worker_handler_creates_recoverable_draft(tmp_path, monkeypatch):
    from contextlib import contextmanager

    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "owner@example.test", "Owner")
    uploaded = client.post(
        "/api/materials/upload",
        data={"title": "PDF task", "language_pair": "ja-zh"},
        files={"file": ("material.txt", "本文", "text/plain")},
    ).json()
    connection = app_module.connect()
    asset = dict(
        connection.execute(
            "SELECT * FROM material_assets WHERE material_id = ?", (uploaded["id"],)
        ).fetchone()
    )
    connection.execute(
        "UPDATE material_assets SET original_name = 'material.pdf' WHERE id = ?",
        (asset["id"],),
    )
    connection.commit()
    connection.close()

    @contextmanager
    def fake_asset_path(_asset):
        yield tmp_path / "material.pdf"

    monkeypatch.setattr(app_module, "material_asset_local_path", fake_asset_path)
    monkeypatch.setattr(
        app_module,
        "classify_blocks",
        lambda _path: (
            [
                {
                    "page_number": 1,
                    "sort_order": 1,
                    "x0": 0,
                    "y0": 0,
                    "x1": 100,
                    "y1": 20,
                    "text": "本文",
                    "role": "body",
                    "included": True,
                    "confidence": 0.9,
                }
            ],
            0.9,
            "native-layout",
        ),
    )

    result = app_module.process_pdf_reprocess(
        {"material_id": uploaded["id"], "asset_id": asset["id"], "owner_id": user["id"]}
    )
    assert result["draft"]["status"] == "ready"
    assert result["blocks"][0]["text"] == "本文"


def test_pdf_reprocess_lost_lease_after_extraction_writes_nothing(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager

    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "pdf-guard@example.test", "PDF Guard")
    uploaded = client.post(
        "/api/materials/upload",
        data={"title": "Guarded PDF", "language_pair": "ja-zh"},
        files={"file": ("material.txt", "source", "text/plain")},
    ).json()
    connection = app_module.connect()
    asset = dict(
        connection.execute(
            "SELECT * FROM material_assets WHERE material_id = ?", (uploaded["id"],)
        ).fetchone()
    )
    connection.execute(
        "UPDATE material_assets SET original_name = 'material.pdf' WHERE id = ?",
        (asset["id"],),
    )
    connection.commit()
    connection.close()

    @contextmanager
    def fake_asset_path(_asset):
        yield tmp_path / "material.pdf"

    classify_calls = []

    def fake_classify(_path):
        classify_calls.append(True)
        return ([{
            "page_number": 1,
            "x0": 0,
            "y0": 0,
            "x1": 100,
            "y1": 20,
            "text": "source",
            "role": "body",
            "included": True,
            "confidence": 0.9,
        }], 0.9, "native-layout")

    guard_calls = []

    def guard():
        guard_calls.append(True)
        return len(guard_calls) == 1

    monkeypatch.setattr(app_module, "material_asset_local_path", fake_asset_path)
    monkeypatch.setattr(app_module, "classify_blocks", fake_classify)
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("pdf-guard-task")
    guard_token = app_module.LEASE_GUARD.set(guard)
    try:
        with pytest.raises(app_module.ProcessingLeaseLost):
            app_module.process_pdf_reprocess({
                "material_id": uploaded["id"],
                "asset_id": asset["id"],
                "owner_id": user["id"],
            })
    finally:
        app_module.LEASE_GUARD.reset(guard_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)

    connection = app_module.connect()
    draft_count = connection.execute(
        "SELECT COUNT(*) FROM extraction_drafts WHERE material_id = ?",
        (uploaded["id"],),
    ).fetchone()[0]
    block_count = connection.execute(
        """SELECT COUNT(*) FROM extraction_blocks
        WHERE draft_id IN (SELECT id FROM extraction_drafts WHERE material_id = ?)""",
        (uploaded["id"],),
    ).fetchone()[0]
    connection.close()
    assert classify_calls == [True]
    assert len(guard_calls) == 2
    assert draft_count == 0
    assert block_count == 0


def test_pdf_reprocess_same_task_reuses_ready_draft(tmp_path, monkeypatch):
    from contextlib import contextmanager

    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "pdf-repeat@example.test", "PDF Repeat")
    uploaded = client.post(
        "/api/materials/upload",
        data={"title": "Repeated PDF", "language_pair": "ja-zh"},
        files={"file": ("material.txt", "source", "text/plain")},
    ).json()
    connection = app_module.connect()
    asset = dict(
        connection.execute(
            "SELECT * FROM material_assets WHERE material_id = ?", (uploaded["id"],)
        ).fetchone()
    )
    connection.execute(
        "UPDATE material_assets SET original_name = 'material.pdf' WHERE id = ?",
        (asset["id"],),
    )
    connection.commit()
    connection.close()

    @contextmanager
    def fake_asset_path(_asset):
        yield tmp_path / "material.pdf"

    classify_calls = []

    def fake_classify(_path):
        classify_calls.append(True)
        return ([{
            "page_number": 1,
            "x0": 0,
            "y0": 0,
            "x1": 100,
            "y1": 20,
            "text": "source",
            "role": "body",
            "included": True,
            "confidence": 0.9,
        }], 0.9, "native-layout")

    monkeypatch.setattr(app_module, "material_asset_local_path", fake_asset_path)
    monkeypatch.setattr(app_module, "classify_blocks", fake_classify)
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("pdf-repeat-task")
    guard_token = app_module.LEASE_GUARD.set(lambda: True)
    payload = {
        "material_id": uploaded["id"],
        "asset_id": asset["id"],
        "owner_id": user["id"],
    }
    try:
        first = app_module.process_pdf_reprocess(payload)
        second = app_module.process_pdf_reprocess(payload)
    finally:
        app_module.LEASE_GUARD.reset(guard_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)

    connection = app_module.connect()
    draft_count = connection.execute(
        "SELECT COUNT(*) FROM extraction_drafts WHERE material_id = ?",
        (uploaded["id"],),
    ).fetchone()[0]
    block_count = connection.execute(
        "SELECT COUNT(*) FROM extraction_blocks WHERE draft_id = ?",
        (first["draft"]["id"],),
    ).fetchone()[0]
    connection.close()
    assert second["draft"]["id"] == first["draft"]["id"]
    assert second["blocks"] == first["blocks"]
    assert classify_calls == [True]
    assert draft_count == 1
    assert block_count == 1


def test_worker_registers_pdf_reprocess_handler():
    import backend.worker as worker

    assert "pdf_reprocess" in worker.HANDLERS


def test_cloud_evaluation_is_queued_and_owner_can_poll_task(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "owner@example.test", "Owner")
    material = client.post(
        "/api/materials",
        json={"title": "Queued evaluation", "text": "本文", "language_pair": "ja-zh"},
    ).json()
    monkeypatch.setenv("CATTI_TASK_MODE", "worker")

    queued = client.post(
        "/api/evaluations",
        json={
            "material_id": material["id"],
            "text": "译文",
            "provider_ids": ["provider-later-validation"],
        },
    )
    assert queued.status_code == 200
    assert queued.json()["queued"] is True
    task_id = queued.json()["task"]["id"]
    polled = client.get(f"/api/v1/tasks/{task_id}")
    assert polled.status_code == 200
    assert polled.json()["kind"] == "evaluation"
    assert polled.json()["owner_id"] == user["id"]
    assert polled.json()["status"] == "queued"

    import backend.worker as worker

    assert worker.run_once("evaluation-worker") is True
    failed = client.get(f"/api/v1/tasks/{task_id}").json()
    assert failed["status"] == "failed"
    assert failed["attempt_count"] == 1
    assert "真实模型" in failed["error"]


def test_embedded_worker_processes_cloud_queue_without_a_second_service(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "task_mode", lambda: "embedded")
    monkeypatch.setenv("CATTI_WORKER_POLL_SECONDS", "0.2")

    with TestClient(app_module.app) as client:
        registration = client.post(
            "/api/auth/register",
            json={
                "email": "embedded@example.test",
                "password": "test-password-123",
                "display_name": "Embedded Worker",
            },
        )
        assert registration.status_code == 200
        client.headers["X-CSRF-Token"] = registration.json()["csrf_token"]
        material = client.post(
            "/api/materials",
            json={"title": "Embedded queue", "text": "本文", "language_pair": "ja-zh"},
        ).json()
        queued = client.post(
            "/api/evaluations",
            json={
                "material_id": material["id"],
                "text": "译文",
                "provider_ids": ["missing-provider"],
            },
        )
        assert queued.status_code == 200
        task_id = queued.json()["task"]["id"]

        deadline = time.monotonic() + 5
        task = client.get(f"/api/v1/tasks/{task_id}").json()
        while task["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
            task = client.get(f"/api/v1/tasks/{task_id}").json()

    assert task["status"] == "failed"
    assert "真实模型" in task["error"]


def _worker_evaluation_fixture(app_module, client, user, provider_ids):
    material = client.post(
        "/api/materials",
        json={
            "title": "Worker evaluation",
            "text": "source text",
            "language_pair": "ja-zh",
        },
    ).json()
    connection = app_module.connect()
    created = app_module.now()
    for provider_id in provider_ids:
        connection.execute(
            """INSERT INTO provider_profiles
            (id, owner_id, label, provider_type, model, base_url, encrypted_key,
             key_present, is_demo, enabled, timeout_seconds, thinking_mode,
             reasoning_effort, api_style, created_at, secret_ref,
             connection_status)
            VALUES (?, ?, ?, 'openai_compatible', 'test-model',
                    'https://example.test/v1', NULL, 1, 0, 1, 120,
                    'disabled', 'standard', 'auto', ?, NULL, 'verified')""",
            (provider_id, user["id"], provider_id, created),
        )
    connection.commit()
    connection.close()
    return material, app_module.EvaluationInput(
        material_id=material["id"],
        text="translated text",
        provider_ids=provider_ids,
    )


def test_worker_evaluation_lost_lease_stops_providers_and_writes_no_results(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "eval-guard@example.test", "Eval Guard")
    material, payload = _worker_evaluation_fixture(
        app_module, client, user, ["provider-a", "provider-b"]
    )
    provider_calls = []

    async def fake_call_provider(provider, *_args):
        provider_calls.append(provider["id"])
        return {
            "total_score": 86,
            "dimensions": {
                "accuracy": 86,
                "completeness": 86,
                "expression": 86,
                "style": 86,
                "terminology": 86,
            },
            "issues": [{
                "severity": "major",
                "category": "accuracy",
                "source_quote": "source text",
                "target_quote": "translated text",
                "reason": "incorrect meaning",
                "suggestion": "correct it",
                "confidence": 0.9,
            }],
            "strengths": [],
            "summary": "completed",
        }

    guard_calls = []

    def guard():
        guard_calls.append(True)
        return len(guard_calls) < 3

    monkeypatch.setattr(app_module, "call_provider", fake_call_provider)
    owner_token = app_module.CURRENT_OWNER_ID.set(user["id"])
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("eval-lost-task")
    guard_token = app_module.LEASE_GUARD.set(guard)
    try:
        with pytest.raises(app_module.ProcessingLeaseLost):
            asyncio.run(app_module.perform_evaluation(payload))
    finally:
        app_module.LEASE_GUARD.reset(guard_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)
        app_module.CURRENT_OWNER_ID.reset(owner_token)

    connection = app_module.connect()
    result_count = connection.execute(
        """SELECT COUNT(*) FROM model_results
        WHERE evaluation_run_id IN (
            SELECT id FROM evaluation_runs WHERE material_id = ?
        )""",
        (material["id"],),
    ).fetchone()[0]
    review_count = connection.execute(
        "SELECT COUNT(*) FROM review_items WHERE material_id = ?",
        (material["id"],),
    ).fetchone()[0]
    connection.close()
    assert len(provider_calls) == 1
    assert result_count == 0
    assert review_count == 0


def test_fenced_business_write_rejects_stale_task_lease(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    connection = app_module.connect()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, created_at, updated_at,
         locked_by, lease_token, lease_expires_at, attempt_count, max_attempts)
        VALUES ('stale-task', ?, 'evaluation', 'cancelled', '{}', 'now', 'now',
                'worker-a', 'lease-a', NULL, 1, 3)""",
        (app_module.DEFAULT_OWNER_ID,),
    )
    connection.commit()
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("stale-task")
    worker_token = app_module.CURRENT_WORKER_ID.set("worker-a")
    lease_token = app_module.CURRENT_LEASE_TOKEN.set("lease-a")
    try:
        with pytest.raises(app_module.ProcessingLeaseLost):
            app_module.begin_fenced_business_write(connection)
    finally:
        app_module.CURRENT_LEASE_TOKEN.reset(lease_token)
        app_module.CURRENT_WORKER_ID.reset(worker_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)
        connection.close()


def test_fenced_business_write_locks_postgres_task_row():
    app_module = importlib.import_module("backend.app")

    class Cursor:
        def fetchone(self):
            return (1,)

    class Connection:
        dialect = "postgresql"

        def __init__(self):
            self.queries = []

        def execute(self, query, values=()):
            self.queries.append((query, values))
            return Cursor()

        def rollback(self):
            raise AssertionError("active lease must not roll back")

    connection = Connection()
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("task-a")
    worker_token = app_module.CURRENT_WORKER_ID.set("worker-a")
    lease_token = app_module.CURRENT_LEASE_TOKEN.set("lease-a")
    try:
        app_module.begin_fenced_business_write(connection)
    finally:
        app_module.CURRENT_LEASE_TOKEN.reset(lease_token)
        app_module.CURRENT_WORKER_ID.reset(worker_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)
    assert connection.queries
    assert "FOR UPDATE" in connection.queries[0][0]


def test_worker_evaluation_same_task_reuses_run_result_and_review_card(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "eval-repeat@example.test", "Eval Repeat")
    material, payload = _worker_evaluation_fixture(
        app_module, client, user, ["provider-repeat"]
    )
    provider_calls = []

    async def fake_call_provider(provider, *_args):
        provider_calls.append(provider["id"])
        return {
            "total_score": 88,
            "dimensions": {
                "accuracy": 88,
                "completeness": 88,
                "expression": 88,
                "style": 88,
                "terminology": 88,
            },
            "issues": [{
                "severity": "major",
                "category": "accuracy",
                "source_quote": "source text",
                "target_quote": "translated text",
                "reason": "incorrect meaning",
                "suggestion": "correct it",
                "confidence": 0.9,
            }],
            "strengths": ["clear structure"],
            "summary": "completed",
        }

    monkeypatch.setattr(app_module, "call_provider", fake_call_provider)
    owner_token = app_module.CURRENT_OWNER_ID.set(user["id"])
    task_token = app_module.CURRENT_PROCESSING_TASK_ID.set("eval-repeat-task")
    guard_token = app_module.LEASE_GUARD.set(lambda: True)
    try:
        first = asyncio.run(app_module.perform_evaluation(payload))
        second = asyncio.run(app_module.perform_evaluation(payload))
    finally:
        app_module.LEASE_GUARD.reset(guard_token)
        app_module.CURRENT_PROCESSING_TASK_ID.reset(task_token)
        app_module.CURRENT_OWNER_ID.reset(owner_token)

    connection = app_module.connect()
    counts = {
        "attempts": connection.execute(
            "SELECT COUNT(*) FROM attempts WHERE material_id = ?", (material["id"],)
        ).fetchone()[0],
        "runs": connection.execute(
            "SELECT COUNT(*) FROM evaluation_runs WHERE material_id = ?",
            (material["id"],),
        ).fetchone()[0],
        "results": connection.execute(
            """SELECT COUNT(*) FROM model_results
            WHERE evaluation_run_id IN (
                SELECT id FROM evaluation_runs WHERE material_id = ?
            )""",
            (material["id"],),
        ).fetchone()[0],
        "reviews": connection.execute(
            "SELECT COUNT(*) FROM review_items WHERE material_id = ?",
            (material["id"],),
        ).fetchone()[0],
    }
    connection.close()
    assert second["run"]["id"] == first["run"]["id"]
    assert second["run"]["attempt_id"] == first["run"]["attempt_id"]
    assert second["results"][0]["id"] == first["results"][0]["id"]
    assert provider_calls == ["provider-repeat"]
    assert counts == {"attempts": 1, "runs": 1, "results": 1, "reviews": 1}


def test_cloud_secret_store_encrypts_and_checks_owner(tmp_path):
    from backend.catti_api.secrets import SQLiteEncryptedSecretStore

    import sqlite3

    connection = sqlite3.connect(tmp_path / "secrets.db")
    connection.row_factory = sqlite3.Row
    key = base64.urlsafe_b64encode(b"k" * 32).decode()
    store = SQLiteEncryptedSecretStore(connection, key)
    store.initialize()
    reference = store.put("owner-a", "profile-a", "sk-private-value")
    raw = connection.execute(
        "SELECT ciphertext, wrapped_key FROM encrypted_secrets WHERE id = ?", (reference,)
    ).fetchone()
    assert "sk-private-value" not in raw[0]
    assert raw[1]
    assert "sk-private-value" not in raw[1]
    assert store.get("owner-a", reference) == "sk-private-value"
    assert store.get("owner-b", reference) is None


def test_cloud_secret_store_accepts_unpadded_master_key(tmp_path):
    from backend.catti_api.secrets import SQLiteEncryptedSecretStore

    import sqlite3

    connection = sqlite3.connect(tmp_path / "unpadded-secrets.db")
    connection.row_factory = sqlite3.Row
    padded_key = base64.urlsafe_b64encode(b"u" * 32).decode()
    store = SQLiteEncryptedSecretStore(connection, padded_key.rstrip("="))
    store.initialize()
    reference = store.put("owner-a", "profile-a", "sk-unpadded-value")

    assert store.get("owner-a", reference) == "sk-unpadded-value"


def test_cloud_provider_key_path_uses_encrypted_database_store(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from dataclasses import replace

    master_key = base64.urlsafe_b64encode(b"s" * 32).decode()
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(app_module.SETTINGS, auth_mode="supabase", secret_master_key=master_key),
    )
    reference = app_module.put_api_key("profile-cloud", "sk-cloud-secret")
    assert app_module.get_api_key({"secret_ref": reference}) == "sk-cloud-secret"
    connection = app_module.connect()
    ciphertext = connection.execute(
        "SELECT ciphertext FROM encrypted_secrets WHERE id = ?", (reference,)
    ).fetchone()[0]
    connection.close()
    assert "sk-cloud-secret" not in ciphertext


def test_migration_dry_run_reports_counts_ownership_and_file_hashes(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.migration import build_sqlite_manifest, compare_manifests

    source = build_sqlite_manifest(app_module.DB_PATH, app_module.ASSET_DIR)
    same = compare_manifests(source, json.loads(json.dumps(source)))
    assert same["ready"] is True
    altered = json.loads(json.dumps(source))
    altered["table_counts"]["users"] += 1
    mismatch = compare_manifests(source, altered)
    assert mismatch["ready"] is False
    assert mismatch["differences"][0]["kind"] == "table_count"


def test_database_manifest_hashes_table_contents_without_exposing_values(tmp_path):
    from backend.catti_api.migration import build_sqlite_manifest, compare_manifests

    database_path = tmp_path / "manifest.db"
    connection = sqlite3.connect(database_path)
    connection.execute(
        "CREATE TABLE credentials (id TEXT PRIMARY KEY, owner_id TEXT, secret TEXT)"
    )
    connection.executemany(
        "INSERT INTO credentials VALUES (?, ?, ?)",
        [
            ("second", "owner", "api-key-plaintext"),
            ("first", "owner", "password-plaintext"),
        ],
    )
    connection.commit()
    connection.close()

    first = build_sqlite_manifest(database_path, tmp_path / "assets")
    serialized = json.dumps(first, sort_keys=True)
    assert first["table_hashes"]["credentials"]
    assert "api-key-plaintext" not in serialized
    assert "password-plaintext" not in serialized

    connection = sqlite3.connect(database_path)
    connection.execute(
        "UPDATE credentials SET secret = ? WHERE id = ?",
        ("changed-secret", "first"),
    )
    connection.commit()
    connection.close()
    changed = build_sqlite_manifest(database_path, tmp_path / "assets")

    comparison = compare_manifests(first, changed)
    assert comparison["ready"] is False
    assert comparison["differences"] == [
        {
            "kind": "table_hash",
            "name": "credentials",
            "expected": first["table_hashes"]["credentials"],
            "actual": changed["table_hashes"]["credentials"],
        }
    ]


def test_official_prompt_migration_keeps_deterministic_latest_and_adds_partial_unique_index(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    connection = app_module.connect()
    connection.execute(
        "DROP INDEX IF EXISTS idx_prompt_templates_official_current"
    )
    connection.execute("DELETE FROM schema_migrations WHERE version = 15")
    fixtures = [
        ("dedupe-a", "2026-01-03", "2026-01-01"),
        ("dedupe-y", "2026-01-03", "2026-01-02"),
        ("dedupe-z", "2026-01-03", "2026-01-02"),
    ]
    for prompt_id, updated_at, created_at in fixtures:
        connection.execute(
            """INSERT INTO prompt_templates
            (id, owner_id, name, version, body, is_system, created_at, purpose,
             parent_id, is_default, updated_at, scope, language_pair, status,
             supersedes_id)
            VALUES (?, ?, ?, 'v1', 'body', 1, ?, 'migration-dedupe', NULL, 1,
                    ?, 'official', 'ja-zh', 'current', NULL)""",
            (
                prompt_id,
                app_module.DEFAULT_OWNER_ID,
                prompt_id,
                created_at,
                updated_at,
            ),
        )
    connection.commit()
    connection.close()

    app_module.initialize()
    connection = app_module.connect()
    migrated = connection.execute(
        """SELECT id, status, is_default FROM prompt_templates
        WHERE purpose = 'migration-dedupe' ORDER BY id"""
    ).fetchall()
    assert [(item[0], item[1], item[2]) for item in migrated] == [
        ("dedupe-a", "history", 0),
        ("dedupe-y", "history", 0),
        ("dedupe-z", "current", 1),
    ]
    index_sql = connection.execute(
        """SELECT sql FROM sqlite_schema
        WHERE type = 'index' AND name = 'idx_prompt_templates_official_current'"""
    ).fetchone()[0]
    assert "UNIQUE INDEX" in index_sql.upper()
    assert "purpose, language_pair" in index_sql
    assert "scope = 'official' AND status = 'current'" in index_sql
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """INSERT INTO prompt_templates
            (id, owner_id, name, version, body, is_system, created_at, purpose,
             parent_id, is_default, updated_at, scope, language_pair, status,
             supersedes_id)
            VALUES ('dedupe-conflict', ?, 'conflict', 'v1', 'body', 1, ?,
                    'migration-dedupe', NULL, 1, ?, 'official', 'ja-zh',
                    'current', NULL)""",
            (app_module.DEFAULT_OWNER_ID, app_module.now(), app_module.now()),
        )
    connection.rollback()
    connection.close()


def test_official_prompt_uniqueness_migration_noops_when_table_is_absent():
    from backend.catti_api.migration import ensure_official_prompt_current_uniqueness

    connection = sqlite3.connect(":memory:")
    ensure_official_prompt_current_uniqueness(connection)
    tables = connection.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table'"
    ).fetchall()
    connection.close()
    assert tables == []


def test_supabase_jwt_provider_validates_issuer_audience_and_email_state():
    jwt = pytest.importorskip("jwt")
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.catti_api.auth import SupabaseJWTAuthProvider

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    current = datetime.now(timezone.utc)
    claims = {
        "sub": "auth-user-1",
        "email": "cloud@example.test",
        "email_confirmed_at": current.isoformat(),
        "iss": "https://project.supabase.co/auth/v1",
        "aud": "authenticated",
        "iat": int(current.timestamp()),
        "exp": int((current + timedelta(minutes=5)).timestamp()),
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test"})
    provider = SupabaseJWTAuthProvider(
        "https://project.supabase.co", "authenticated", key_resolver=lambda _: public_key
    )
    identity = provider.authenticate(f"Bearer {token}")
    assert identity["subject"] == "auth-user-1"
    assert identity["email_verified"] is True

    wrong_audience = jwt.encode(
        {**claims, "aud": "other"}, private_key, algorithm="RS256", headers={"kid": "test"}
    )
    assert provider.authenticate(wrong_audience) is None


def test_supabase_jwt_provider_reads_email_confirmation_from_current_user():
    jwt = pytest.importorskip("jwt")
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.catti_api.auth import SupabaseJWTAuthProvider

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    current = datetime.now(timezone.utc)
    claims = {
        "sub": "auth-user-2",
        "email": "cloud@example.test",
        "iss": "https://project.supabase.co/auth/v1",
        "aud": "authenticated",
        "iat": int(current.timestamp()),
        "exp": int((current + timedelta(minutes=5)).timestamp()),
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test"})
    provider = SupabaseJWTAuthProvider(
        "https://project.supabase.co",
        "authenticated",
        key_resolver=lambda _: public_key,
        user_info_resolver=lambda _: {
            "id": "auth-user-2",
            "email": "cloud@example.test",
            "email_confirmed_at": current.isoformat(),
        },
    )
    assert provider.authenticate(f"Bearer {token}")["email_verified"] is True

    mismatched = SupabaseJWTAuthProvider(
        "https://project.supabase.co",
        "authenticated",
        key_resolver=lambda _: public_key,
        user_info_resolver=lambda _: {
            "id": "another-user",
            "email_confirmed_at": current.isoformat(),
        },
    )
    assert mismatched.authenticate(f"Bearer {token}")["email_verified"] is False


def test_unique_username_avoids_untyped_null_parameter_for_postgres():
    app_module = importlib.import_module("backend.app")
    calls = []

    class Cursor:
        def fetchone(self):
            return None

    class PostgresConnection:
        dialect = "postgresql"

        def execute(self, query, values=()):
            calls.append((query, values))
            return Cursor()

    connection = PostgresConnection()
    assert app_module.unique_username(connection, "cloud_user") == "cloud_user"
    assert calls == [
        ("SELECT id FROM users WHERE username = ?", ("cloud_user",))
    ]


def test_supabase_bearer_identity_claims_existing_business_user(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    local, local_user = register(app_module, "owner@example.test", "Owner")
    from backend.catti_api.config import Settings

    cloud_settings = Settings(
        auth_mode="supabase",
        database_url=None,
        supabase_url="https://project.supabase.co",
        supabase_anon_key="public-anon-key",
        supabase_service_role_key=None,
        supabase_jwt_audience="authenticated",
        supabase_storage_bucket="catti-assets",
        storage_mode="local",
        api_origin=None,
        cookie_secure=True,
        allowed_origins=("https://catti.example",),
        secret_master_key=None,
    )
    monkeypatch.setattr(app_module, "SETTINGS", cloud_settings)
    monkeypatch.setattr(
        app_module,
        "authenticate_cloud_bearer",
        lambda credential: {
            "subject": "supabase-subject-1",
            "email": "owner@example.test",
            "email_verified": True,
            "claims": {},
        }
        if credential == "Bearer cloud-token"
        else None,
    )

    cloud = TestClient(app_module.app, headers={"Authorization": "Bearer cloud-token"})
    session = cloud.get("/api/v1/session")
    assert session.status_code == 200
    assert session.json()["auth_mode"] == "supabase"
    assert session.json()["user"]["id"] == local_user["id"]
    assert session.json()["csrf_token"] is None

    connection = app_module.connect()
    identity = connection.execute(
        "SELECT user_id FROM user_identities WHERE provider = 'supabase' AND subject = ?",
        ("supabase-subject-1",),
    ).fetchone()
    password_hash = connection.execute(
        "SELECT password_hash FROM users WHERE id = ?", (local_user["id"],)
    ).fetchone()[0]
    connection.close()
    assert identity[0] == local_user["id"]
    assert password_hash

    connection = app_module.connect()
    connection.execute(
        "UPDATE users SET status = 'suspended', is_active = 0 WHERE id = ?",
        (local_user["id"],),
    )
    connection.commit()
    connection.close()
    blocked_session = cloud.get("/api/v1/session")
    assert blocked_session.status_code == 200
    assert blocked_session.json()["authenticated"] is False
    assert cloud.get("/api/bootstrap").status_code == 401


def test_cloud_identity_upsert_rereads_winner_and_cleans_orphan_candidate(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    wrapped = app_module.connect()
    timestamp = app_module.now()
    wrapped.execute(
        """INSERT INTO users
        (id, display_name, role, created_at, email, password_hash,
         is_active, username, status, email_verified, last_login_at,
         updated_at)
        VALUES ('race-winner', 'Winner', 'learner', ?, NULL, NULL,
                1, 'race_winner', 'active', 0, ?, ?)""",
        (timestamp, timestamp, timestamp),
    )
    wrapped.execute(
        """INSERT INTO user_identities
        (id, user_id, provider, subject, email, created_at, linked_at)
        VALUES ('race-identity', 'race-winner', 'supabase',
                'shared-subject', NULL, ?, ?)""",
        (timestamp, timestamp),
    )
    wrapped.commit()

    class RaceConnection:
        def __init__(self, connection):
            self.connection = connection
            self.initial_lookup_hidden = False
            self.identity_insert_calls = 0

        def execute(self, query, values=()):
            if (
                not self.initial_lookup_hidden
                and "SELECT users.* FROM user_identities" in query
            ):
                self.initial_lookup_hidden = True
                return self.connection.execute("SELECT * FROM users WHERE 0")
            if "INSERT INTO user_identities" in query:
                self.identity_insert_calls += 1
            return self.connection.execute(query, values)

        def commit(self):
            self.connection.commit()

        def rollback(self):
            self.connection.rollback()

        def close(self):
            self.connection.close()

    connection = RaceConnection(wrapped)
    try:
        user = app_module.resolve_cloud_user(
            connection,
            {
                "subject": "shared-subject",
                "email": None,
                "email_verified": False,
            },
        )
        assert user["id"] == "race-winner"
        assert connection.identity_insert_calls == 1
        users = connection.execute(
            """SELECT id FROM users
            WHERE id != ? AND password_hash IS NULL ORDER BY id""",
            (app_module.DEFAULT_OWNER_ID,),
        ).fetchall()
        assert [item[0] for item in users] == ["race-winner"]
    finally:
        connection.close()


def test_cloud_auth_middleware_closes_connection_when_identity_resolution_raises(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(app_module.SETTINGS, auth_mode="supabase"),
    )
    monkeypatch.setattr(
        app_module,
        "authenticate_cloud_bearer",
        lambda _: {"subject": "failing-subject", "email_verified": False},
    )

    class TrackingConnection:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    connection = TrackingConnection()
    monkeypatch.setattr(app_module, "connect", lambda: connection)
    monkeypatch.setattr(
        app_module,
        "resolve_cloud_user",
        lambda *_: (_ for _ in ()).throw(RuntimeError("forced resolver failure")),
    )

    client = TestClient(app_module.app, headers={"Authorization": "Bearer token"})
    with pytest.raises(RuntimeError, match="forced resolver failure"):
        client.get("/api/v1/session")
    assert connection.closed is True


def test_fresh_supabase_mode_does_not_seed_local_owner_identity(tmp_path, monkeypatch):
    from dataclasses import replace

    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "fresh-cloud.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(app_module.SETTINGS, auth_mode="supabase"),
    )
    app_module.initialize()
    connection = app_module.connect()
    seeded = connection.execute(
        "SELECT id FROM users WHERE id = ?", (app_module.DEFAULT_OWNER_ID,)
    ).fetchone()
    connection.close()
    assert seeded is None


def test_local_storage_rejects_path_escape_and_round_trips_bytes(tmp_path):
    from backend.catti_api.storage import LocalStorageProvider, SupabaseStorageProvider

    class FakeClient:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    storage = LocalStorageProvider(tmp_path / "objects")
    with storage:
        assert storage.put("avatars/user/image.png", b"image", "image/png") == "avatars/user/image.png"
        assert storage.get("avatars/user/image.png") == b"image"
        with pytest.raises(ValueError):
            storage.put("../outside.txt", b"bad", "text/plain")
        storage.delete("avatars/user/image.png")
        assert storage.get("avatars/user/image.png") is None

    client = FakeClient()
    with SupabaseStorageProvider(
        "https://project.supabase.co", "service-role-placeholder", "assets", client=client
    ):
        pass
    assert client.closed is True


def test_material_upload_uses_storage_provider_and_records_object_key(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api.storage import LocalStorageProvider

    client, _ = register(app_module, "owner@example.test", "Owner")
    object_store = LocalStorageProvider(tmp_path / "object-store")
    monkeypatch.setattr(app_module, "storage_provider", lambda: object_store)
    uploaded = client.post(
        "/api/materials/upload",
        data={"title": "Storage material", "language_pair": "ja-zh"},
        files={"file": ("material.txt", "保存対象", "text/plain")},
    )
    assert uploaded.status_code == 200
    connection = app_module.connect()
    asset = connection.execute(
        "SELECT storage_key FROM material_assets WHERE material_id = ?",
        (uploaded.json()["id"],),
    ).fetchone()
    connection.close()
    assert asset[0].startswith("materials/")
    assert object_store.get(asset[0]) == "保存対象".encode()


def test_sqlalchemy_account_models_support_sqlite_and_postgres_contract():
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from backend.catti_api.models import Base, UserRecord, UserIdentityRecord
    from backend.catti_api.repositories import SQLAlchemyRepository

    engine = sqlalchemy.create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    columns = {
        item["name"]: str(item["type"]).upper()
        for item in sqlalchemy.inspect(engine).get_columns("users")
    }
    assert "INT" in columns["email_verified"]
    assert "CHAR" in columns["created_at"] or "TEXT" in columns["created_at"]
    with sqlalchemy.orm.Session(engine) as session:
        session.add(
            UserRecord(
                id="user-1",
                username="cloud_user",
                display_name="Cloud User",
                email="cloud@example.test",
                role="learner",
                status="active",
                email_verified=True,
            )
        )
        session.add(
            UserIdentityRecord(
                id="identity-1",
                user_id="user-1",
                provider="supabase",
                subject="subject-1",
                email="cloud@example.test",
            )
        )
        session.commit()
        assert session.get(UserRecord, "user-1").username == "cloud_user"
    repository = SQLAlchemyRepository(engine)
    assert repository.get_user("user-1")["role"] == "learner"
    assert repository.get_user_by_identity("supabase", "subject-1")["id"] == "user-1"


def test_postgres_compat_translates_legacy_sql_without_touching_literals():
    from backend.catti_api.db_compat import translate_postgres_sql

    query = "SELECT '?' AS literal, value FROM items WHERE owner_id = ? AND note = 'why?'"
    translated = translate_postgres_sql(query)

    assert translated == (
        "SELECT '?' AS literal, value FROM items "
        "WHERE owner_id = %s AND note = 'why?'"
    )
    assert translate_postgres_sql("BEGIN IMMEDIATE") == "BEGIN"
    assert translate_postgres_sql(
        "INSERT OR IGNORE INTO users (id, email) VALUES (?, ?)"
    ) == "INSERT INTO users (id, email) VALUES (%s, %s) ON CONFLICT DO NOTHING"
    assert translate_postgres_sql(
        "SELECT GROUP_CONCAT(id) AS ids FROM review_items"
    ) == "SELECT STRING_AGG(CAST(id AS TEXT), ',') AS ids FROM review_items"


def test_postgres_compat_emulates_table_info_and_indexable_rows():
    from backend.catti_api.db_compat import (
        CompatRow,
        postgres_table_info_query,
        prepare_postgres_script,
    )

    item = CompatRow(["id", "name"], ["user-1", "Owner"])
    assert item[0] == "user-1"
    assert item["name"] == "Owner"
    assert dict(item) == {"id": "user-1", "name": "Owner"}

    query, parameters = postgres_table_info_query("users")
    assert "information_schema.columns" in query
    assert parameters == ("users",)

    ordered = prepare_postgres_script(
        """
        CREATE TABLE IF NOT EXISTS children (
          id TEXT PRIMARY KEY, parent_id TEXT REFERENCES parents(id)
        );
        CREATE TABLE IF NOT EXISTS parents (id TEXT PRIMARY KEY);
        CREATE INDEX IF NOT EXISTS idx_children_parent ON children(parent_id);
        """
    )
    assert "CREATE TABLE IF NOT EXISTS parents" in ordered[0]
    assert "CREATE TABLE IF NOT EXISTS children" in ordered[1]
    assert "CREATE INDEX IF NOT EXISTS idx_children_parent" in ordered[2]


def test_database_factory_keeps_sqlite_local_and_requires_postgres_url_in_cloud(
    tmp_path, monkeypatch
):
    from backend.catti_api.db_compat import create_database_connection

    local = create_database_connection(None, tmp_path / "local.db")
    local.execute("CREATE TABLE sample (id TEXT PRIMARY KEY)")
    local.execute("INSERT INTO sample (id) VALUES (?)", ("one",))
    assert local.execute("SELECT id FROM sample").fetchone()[0] == "one"
    local.close()

    with pytest.raises(ValueError, match="PostgreSQL"):
        create_database_connection("mysql://unsupported", tmp_path / "ignored.db")


def test_full_legacy_schema_is_ordered_for_postgres_foreign_keys():
    import re

    from backend.app import SCHEMA
    from backend.catti_api.db_compat import prepare_postgres_script

    created: set[str] = set()
    known = {
        match.group(1).lower()
        for match in re.finditer(
            r"CREATE TABLE IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)",
            SCHEMA,
            re.IGNORECASE,
        )
    }
    for statement in prepare_postgres_script(SCHEMA):
        table = re.match(
            r"CREATE TABLE IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)",
            statement,
            re.IGNORECASE,
        )
        if not table:
            continue
        table_name = table.group(1).lower()
        dependencies = {
            item.lower()
            for item in re.findall(r"REFERENCES ([A-Za-z_][A-Za-z0-9_]*)", statement, re.IGNORECASE)
            if item.lower() in known and item.lower() != table_name
        }
        assert dependencies <= created
        created.add(table_name)


def test_rate_limiter_resets_after_window():
    from backend.catti_api.rate_limit import InMemoryRateLimiter

    limiter = InMemoryRateLimiter()
    assert limiter.allow("login:ip", limit=2, window_seconds=60, timestamp=100)
    assert limiter.allow("login:ip", limit=2, window_seconds=60, timestamp=101)
    assert not limiter.allow("login:ip", limit=2, window_seconds=60, timestamp=102)
    assert limiter.allow("login:ip", limit=2, window_seconds=60, timestamp=161)


def test_postgres_security_hardens_every_business_table_for_owner_connection():
    from backend import app as app_module
    from backend.catti_api import migration

    harden = getattr(migration, "secure_business_database", None)
    assert callable(harden), "database security hardening must be implemented"

    schema_tables = set(
        re.findall(
            r"CREATE TABLE IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)",
            app_module.SCHEMA,
            re.IGNORECASE,
        )
    )

    class Cursor:
        def __init__(self, values):
            self.values = values

        def fetchall(self):
            return self.values

    class FakePostgresConnection:
        dialect = "postgresql"

        def __init__(self):
            self.statements = []

        def execute(self, statement, values=()):
            self.statements.append(statement)
            if "FROM pg_tables" in statement:
                return Cursor(
                    [
                        {
                            "table_name": table,
                            "table_owner": "backend_owner",
                            "connection_role": "backend_owner",
                        }
                        for table in sorted(schema_tables)
                    ]
                )
            if "FROM pg_roles" in statement:
                return Cursor([{"rolname": "anon"}, {"rolname": "authenticated"}])
            return Cursor([])

    connection = FakePostgresConnection()
    harden(connection)
    harden(connection)
    executed = "\n".join(connection.statements)

    for table in schema_tables:
        assert f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY' in executed
        assert f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY' not in executed
    assert "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM anon" in executed
    assert "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM authenticated" in executed
    assert "GRANT ALL PRIVILEGES" not in executed
    assert "audit_logs_reject_mutation" in executed


def test_postgres_security_rejects_connection_role_that_does_not_own_tables():
    from backend.catti_api.migration import secure_business_database

    class Cursor:
        def __init__(self, values):
            self.values = values

        def fetchall(self):
            return self.values

    class FakePostgresConnection:
        dialect = "postgresql"

        def __init__(self):
            self.statements = []

        def execute(self, statement, values=()):
            self.statements.append(statement)
            if "FROM pg_tables" in statement:
                return Cursor(
                    [
                        {
                            "table_name": "users",
                            "table_owner": "migration_owner",
                            "connection_role": "backend_runtime",
                        }
                    ]
                )
            return Cursor([])

    connection = FakePostgresConnection()
    with pytest.raises(RuntimeError, match="must own.*users"):
        secure_business_database(connection)
    assert not any("ALTER TABLE" in item for item in connection.statements)


def _run_mocked_alembic_online(monkeypatch, dialect, *, fail=False, events=None):
    from contextlib import contextmanager
    import runpy
    from types import SimpleNamespace

    from alembic import context as alembic_context
    import sqlalchemy

    events = [] if events is None else events

    class Config:
        config_file_name = None
        config_ini_section = "alembic"

        def get_section(self, _name, _default):
            return {}

        def get_main_option(self, _name):
            return ""

        def set_main_option(self, _name, _value):
            pass

    class Connection:
        def __init__(self):
            self.dialect = SimpleNamespace(name=dialect)

        def exec_driver_sql(self, statement, values=()):
            if "pg_advisory_unlock" in statement:
                events.append(("unlock", values[0]))
            elif "pg_advisory_lock" in statement:
                events.append(("lock", values[0]))

    class Connectable:
        @contextmanager
        def begin(self):
            events.append(("transaction_begin", None))
            try:
                yield Connection()
            except Exception:
                events.append(("transaction_rollback", None))
                raise
            else:
                events.append(("transaction_commit", None))

    @contextmanager
    def transaction():
        yield

    def run_migrations():
        events.append(("migrate", None))
        if fail:
            raise RuntimeError("migration failed")

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(alembic_context, "config", Config(), raising=False)
    monkeypatch.setattr(
        alembic_context, "is_offline_mode", lambda: False, raising=False
    )
    monkeypatch.setattr(alembic_context, "configure", lambda **_kwargs: None)
    monkeypatch.setattr(alembic_context, "begin_transaction", transaction)
    monkeypatch.setattr(alembic_context, "run_migrations", run_migrations)
    monkeypatch.setattr(
        sqlalchemy, "engine_from_config", lambda *_args, **_kwargs: Connectable()
    )
    runpy.run_path(str(Path(__file__).parents[1] / "backend" / "alembic" / "env.py"))
    return events


def test_alembic_online_postgres_locks_migrations_but_sqlite_does_not(monkeypatch):
    from backend import app as app_module

    postgres_events = _run_mocked_alembic_online(monkeypatch, "postgresql")
    sqlite_events = _run_mocked_alembic_online(monkeypatch, "sqlite")

    lock_id = app_module.POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
    assert postgres_events == [
        ("transaction_begin", None),
        ("lock", lock_id),
        ("migrate", None),
        ("unlock", lock_id),
        ("transaction_commit", None),
    ]
    assert sqlite_events == [
        ("transaction_begin", None),
        ("migrate", None),
        ("transaction_commit", None),
    ]


def test_alembic_online_postgres_unlocks_when_migration_fails(monkeypatch):
    from backend import app as app_module

    events = []
    with pytest.raises(RuntimeError, match="migration failed"):
        _run_mocked_alembic_online(
            monkeypatch, "postgresql", fail=True, events=events
        )

    lock_id = app_module.POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
    assert events == [
        ("transaction_begin", None),
        ("lock", lock_id),
        ("migrate", None),
        ("unlock", lock_id),
        ("transaction_rollback", None),
    ]


def _mock_postgres_initialize(monkeypatch, app_module, *, fail=False):
    events = []

    class Cursor:
        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class Connection:
        dialect = "postgresql"

        def acquire_session_advisory_lock(self, lock_id):
            events.append(("lock", lock_id))

        def release_session_advisory_lock(self, lock_id):
            events.append(("unlock", lock_id))

        def executescript(self, _script):
            events.append(("init", None))

        def execute(self, _statement, _values=()):
            events.append(("init", None))
            return Cursor()

        def commit(self):
            events.append(("commit", None))

        def rollback(self):
            events.append(("rollback", None))

        def close(self):
            events.append(("close", None))

    connection = Connection()
    monkeypatch.setattr(app_module, "connect", lambda: connection)
    monkeypatch.setattr(app_module, "ensure_column", lambda *_args: None)
    monkeypatch.setattr(app_module, "apply_schema_migrations", lambda *_args: None)
    monkeypatch.setattr(app_module, "seed_prompt_templates", lambda *_args: None)
    monkeypatch.setattr(app_module, "remove_untouched_demo_data", lambda *_args: None)
    monkeypatch.setattr(app_module, "backfill_review_details", lambda *_args: None)
    monkeypatch.setattr(app_module, "rows", lambda *_args: [])

    def secure(_connection):
        events.append(("secure", None))
        if fail:
            raise RuntimeError("custom initialization failed")

    monkeypatch.setattr(app_module, "secure_business_database", secure)
    return events


def test_postgres_initialize_holds_session_advisory_lock_for_full_lifecycle(
    monkeypatch
):
    from backend import app as app_module

    events = _mock_postgres_initialize(monkeypatch, app_module)
    app_module.initialize()

    lock_id = app_module.POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
    assert events[0] == ("lock", lock_id)
    assert events[-2:] == [("unlock", lock_id), ("close", None)]
    assert events.index(("commit", None)) < events.index(("unlock", lock_id))


def test_postgres_initialize_rolls_back_and_unlocks_after_failure(monkeypatch):
    from backend import app as app_module

    events = _mock_postgres_initialize(monkeypatch, app_module, fail=True)
    with pytest.raises(RuntimeError, match="custom initialization failed"):
        app_module.initialize()

    lock_id = app_module.POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
    assert events[0] == ("lock", lock_id)
    assert events[-3:] == [
        ("rollback", None),
        ("unlock", lock_id),
        ("close", None),
    ]


def test_railway_services_upgrade_alembic_before_starting():
    import tomllib

    root = Path(__file__).parents[1]
    api = tomllib.loads((root / "railway.toml").read_text(encoding="utf-8"))
    worker = tomllib.loads(
        (root / "railway.worker.toml").read_text(encoding="utf-8")
    )
    migration = "python -m alembic -c backend/alembic.ini upgrade head && "
    assert api["deploy"]["startCommand"] == (
        migration + "python -m uvicorn backend.app:app --host 0.0.0.0 --port $PORT"
    )
    assert worker["deploy"]["startCommand"] == (
        migration + "python -m backend.worker"
    )
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "pg_advisory_lock" in readme
    assert "DATABASE_URL" in readme and "Storage" in readme and "Secret" in readme


def test_sqlite_security_is_repeatable_and_audit_logs_are_immutable(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    from backend.catti_api import migration

    client, user = register(app_module, "owner@example.test", "Owner")
    harden = getattr(migration, "secure_business_database", None)
    assert callable(harden), "database security hardening must be implemented"

    connection = app_module.connect()
    harden(connection)
    harden(connection)
    connection.execute(
        """INSERT INTO audit_logs
        (id, actor_id, action, target_type, target_id, reason, created_at)
        VALUES ('audit-immutable', ?, 'test.created', 'test', 'target', 'fixture', ?)""",
        (user["id"], app_module.now()),
    )
    connection.commit()
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        connection.execute(
            "UPDATE audit_logs SET reason = 'rewritten' WHERE id = 'audit-immutable'"
        )
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        connection.execute("DELETE FROM audit_logs WHERE id = 'audit-immutable'")
    connection.close()
    assert client.get("/api/v1/admin/audit").status_code == 200


def test_supabase_jwt_confirmation_accepts_supported_claim_locations():
    jwt = pytest.importorskip("jwt")
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.catti_api.auth import SupabaseJWTAuthProvider

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    current = datetime.now(timezone.utc)
    base_claims = {
        "sub": "auth-user-claim-variants",
        "email": "cloud@example.test",
        "iss": "https://project.supabase.co/auth/v1",
        "aud": "authenticated",
        "iat": int(current.timestamp()),
        "exp": int((current + timedelta(minutes=5)).timestamp()),
    }
    provider = SupabaseJWTAuthProvider(
        "https://project.supabase.co",
        "authenticated",
        key_resolver=lambda _: public_key,
    )

    def authenticate(extra_claims):
        token = jwt.encode(
            {**base_claims, **extra_claims},
            private_key,
            algorithm="RS256",
            headers={"kid": "test"},
        )
        return provider.authenticate(token)

    assert authenticate({"confirmed_at": current.isoformat()})["email_verified"] is True
    assert authenticate({"email_confirmed_at": current.isoformat()})["email_verified"] is True
    assert (
        authenticate({"app_metadata": {"email_verified": True}})["email_verified"]
        is True
    )
    assert (
        authenticate({"app_metadata": {"email_confirmed_at": current.isoformat()}})[
            "email_verified"
        ]
        is True
    )
    assert (
        authenticate({"user_metadata": {"email_verified": True}})["email_verified"]
        is False
    )
    assert (
        authenticate({"email_verified": True})["email_verified"]
        is False
    )


def test_malicious_user_metadata_cannot_claim_existing_account_by_email(
    tmp_path, monkeypatch
):
    from dataclasses import replace
    from cryptography.hazmat.primitives.asymmetric import rsa
    from backend.catti_api.auth import SupabaseJWTAuthProvider

    jwt = pytest.importorskip("jwt")
    app_module = configure_app(tmp_path, monkeypatch)
    _, existing = register(app_module, "owner@example.test", "Owner")
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://project.supabase.co",
        ),
    )
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    current = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": "metadata-attacker-subject",
            "email": "owner@example.test",
            "user_metadata": {"email_verified": True},
            "iss": "https://project.supabase.co/auth/v1",
            "aud": "authenticated",
            "iat": int(current.timestamp()),
            "exp": int((current + timedelta(minutes=5)).timestamp()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )
    provider = SupabaseJWTAuthProvider(
        "https://project.supabase.co",
        "authenticated",
        key_resolver=lambda _: public_key,
    )
    monkeypatch.setattr(app_module, "authenticate_cloud_bearer", provider.authenticate)

    client = TestClient(app_module.app, headers={"Authorization": f"Bearer {token}"})
    session = client.get("/api/v1/session")
    assert session.status_code == 200
    assert session.json()["user"]["email_verified"] is False
    assert session.json()["user"]["id"] != existing["id"]

    connection = app_module.connect()
    claimed_user_id = connection.execute(
        "SELECT user_id FROM user_identities WHERE provider = 'supabase' AND subject = ?",
        ("metadata-attacker-subject",),
    ).fetchone()[0]
    connection.close()
    assert claimed_user_id != existing["id"]


def test_unverified_supabase_identity_cannot_claim_existing_account_by_email(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    app_module = configure_app(tmp_path, monkeypatch)
    _, existing = register(app_module, "owner@example.test", "Owner")
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://project.supabase.co",
        ),
    )
    monkeypatch.setattr(
        app_module,
        "authenticate_cloud_bearer",
        lambda _: {
            "subject": "unverified-attacker-subject",
            "email": "owner@example.test",
            "email_verified": False,
            "claims": {},
        },
    )

    client = TestClient(app_module.app, headers={"Authorization": "Bearer valid-token"})
    session = client.get("/api/v1/session")
    assert session.status_code == 200
    assert session.json()["authenticated"] is True
    assert session.json()["user"]["id"] != existing["id"]
    assert session.json()["user"]["email_verified"] is False
    assert client.post(
        "/api/materials",
        json={"title": "Denied", "text": "content", "language_pair": "ja-zh"},
    ).status_code == 403

    connection = app_module.connect()
    claimed_user_id = connection.execute(
        """SELECT user_id FROM user_identities
        WHERE provider = 'supabase' AND subject = ?""",
        ("unverified-attacker-subject",),
    ).fetchone()[0]
    connection.close()
    assert claimed_user_id != existing["id"]


def test_linked_supabase_subject_returns_account_but_unverified_claim_cannot_write_or_change_email(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    app_module = configure_app(tmp_path, monkeypatch)
    _, existing = register(app_module, "owner@example.test", "Owner")
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://project.supabase.co",
        ),
    )
    identity = {
        "subject": "linked-subject",
        "email": "owner@example.test",
        "email_verified": True,
        "claims": {},
    }
    monkeypatch.setattr(app_module, "authenticate_cloud_bearer", lambda _: identity)
    client = TestClient(app_module.app, headers={"Authorization": "Bearer valid-token"})
    assert client.get("/api/v1/session").json()["user"]["id"] == existing["id"]

    identity.update(email="unverified-change@example.test", email_verified=False)
    session = client.get("/api/v1/session")
    assert session.json()["user"]["id"] == existing["id"]
    assert session.json()["user"]["email"] == "owner@example.test"
    assert session.json()["user"]["email_verified"] is False
    assert client.post(
        "/api/materials",
        json={"title": "Denied", "text": "content", "language_pair": "ja-zh"},
    ).status_code == 403


def test_migration_dry_run_rejects_client_manifest_when_cloud_target_is_unavailable(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    response = owner.post(
        "/api/v1/admin/migration/dry-run",
        json={
            "target_manifest": {
                "table_counts": {},
                "ownership": {},
                "files": {},
            }
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is False
    assert payload["comparison"]["ready"] is False
    assert payload["comparison"]["unavailable"] == "cloud_target_unavailable"


def test_migration_dry_run_reads_current_database_and_storage_provider(monkeypatch):
    from dataclasses import replace
    from backend import app as app_module
    from backend.catti_api import migration

    database = object()
    storage = object()
    source = {"table_counts": {"users": 1}, "ownership": {}, "files": {}}
    target = json.loads(json.dumps(source))
    calls = []

    monkeypatch.setattr(app_module, "require_permission", lambda _: {})
    monkeypatch.setattr(app_module, "connect", lambda: database)
    monkeypatch.setattr(app_module, "storage_provider", lambda: storage)
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            database_url="postgresql://configured/current",
            storage_mode="supabase",
        ),
    )
    monkeypatch.setattr(migration, "build_sqlite_manifest", lambda *_: source)
    monkeypatch.setattr(
        migration,
        "build_target_manifest",
        lambda connection, provider: calls.append((connection, provider)) or target,
        raising=False,
    )

    result = app_module.migration_dry_run(
        app_module.MigrationDryRunInput(
            target_manifest={"table_counts": {"forged": 999}}
        )
    )
    assert calls == [(database, storage)]
    assert result["available"] is True
    assert result["target_manifest"] == target
    assert result["comparison"]["ready"] is True
