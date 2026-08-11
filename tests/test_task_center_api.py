import hashlib
import importlib
import json

from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "task-center-test.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "test-password-123",
            "display_name": email.split("@", 1)[0],
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    client.headers["X-CSRF-Token"] = payload["csrf_token"]
    return client, payload["user"]


def insert_task(app_module, *, task_id, owner_id, kind, status, payload=None, error=None, attempts=3):
    connection = app_module.connect()
    timestamp = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, result_json, error, created_at,
         updated_at, attempt_count, max_attempts, idempotency_key, next_attempt_at)
        VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 3, NULL, ?)""",
        (
            task_id,
            owner_id,
            kind,
            status,
            json.dumps(payload or {}),
            error,
            timestamp,
            timestamp,
            attempts,
            timestamp,
        ),
    )
    connection.commit()
    connection.close()


def test_task_center_lists_only_current_users_tasks_with_normalized_progress(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner_client, owner = register(app_module, "owner@example.test")
    _, other = register(app_module, "other@example.test")

    insert_task(
        app_module,
        task_id="evaluation-running",
        owner_id=owner["id"],
        kind="evaluation",
        status="running",
        payload={
            "provider_ids": ["provider-a", "provider-b"],
            "material_id": "material-progress",
        },
        attempts=1,
    )
    run_id = "run_" + hashlib.sha256(b"evaluation-running").hexdigest()[:20]
    connection = app_module.connect()
    # The task-center only needs a completed-result count. Keep this fixture
    # focused on that derived progress instead of constructing an unrelated
    # material/attempt/evaluation hierarchy.
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute(
        """INSERT INTO model_results
        (id, evaluation_run_id, provider_id, provider_label, model_name, status,
         total_score, dimensions_json, issues_json, strengths_json, summary, created_at)
        VALUES (?, ?, ?, ?, ?, 'completed', 90, '{}', '[]', '[]', '', ?)""",
        ("result-one", run_id, "provider-a", "A", "model-a", app_module.now()),
    )
    connection.execute(
        """INSERT INTO model_results
        (id, evaluation_run_id, provider_id, provider_label, model_name, status,
         total_score, dimensions_json, issues_json, strengths_json, summary, created_at)
        VALUES (?, ?, ?, ?, ?, 'failed', NULL, '{}', '[]', '[]', '', ?)""",
        ("result-two", run_id, "provider-b", "B", "model-b", app_module.now()),
    )
    connection.commit()
    connection.execute("PRAGMA foreign_keys = ON")
    connection.close()
    insert_task(
        app_module,
        task_id="pdf-failed",
        owner_id=owner["id"],
        kind="pdf_reprocess",
        status="failed",
        error="temporary OCR error",
    )
    insert_task(
        app_module,
        task_id="unsupported-failed",
        owner_id=owner["id"],
        kind="unknown_kind",
        status="failed",
    )
    insert_task(
        app_module,
        task_id="other-task",
        owner_id=other["id"],
        kind="evaluation",
        status="failed",
    )

    response = owner_client.get("/api/v1/task-center")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 3
    items = {item["id"]: item for item in payload["items"]}
    assert "other-task" not in items
    assert "payload_json" not in items["evaluation-running"]
    assert items["evaluation-running"]["progress"] == {
        "phase": "processing",
        "percent": 95,
        "completed_units": 2,
        "total_units": 2,
    }
    assert items["pdf-failed"]["retryable"] is True
    assert items["unsupported-failed"]["retryable"] is False
    assert items["evaluation-running"]["context"] == {
        "material_id": "material-progress"
    }

    single = owner_client.get("/api/v1/tasks/evaluation-running")
    assert single.status_code == 200, single.text
    assert single.json()["progress"]["completed_units"] == 2
    assert single.json()["context"] == {"material_id": "material-progress"}


def test_task_center_retry_is_owner_scoped_and_limited_to_safe_failed_kinds(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner_client, owner = register(app_module, "owner@example.test")
    other_client, other = register(app_module, "other@example.test")
    insert_task(
        app_module,
        task_id="retry-evaluation",
        owner_id=owner["id"],
        kind="evaluation",
        status="failed",
        error="transient provider error",
        attempts=3,
    )
    insert_task(
        app_module,
        task_id="completed-evaluation",
        owner_id=owner["id"],
        kind="evaluation",
        status="completed",
    )
    insert_task(
        app_module,
        task_id="unsupported-task",
        owner_id=owner["id"],
        kind="unknown_kind",
        status="failed",
    )

    retried = owner_client.post("/api/v1/task-center/retry-evaluation/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "queued"
    assert retried.json()["retryable"] is False
    assert retried.json()["attempt"] == {"current": 0, "max": 3}
    assert retried.json()["error"] is None

    assert owner_client.post("/api/v1/task-center/retry-evaluation/retry").status_code == 409
    assert owner_client.post("/api/v1/task-center/completed-evaluation/retry").status_code == 409
    assert owner_client.post("/api/v1/task-center/unsupported-task/retry").status_code == 409
    assert other_client.post("/api/v1/task-center/retry-evaluation/retry").status_code == 404
