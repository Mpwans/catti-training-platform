from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import importlib.util
import json
import logging
from pathlib import Path
import sys
import time

import httpx
from fastapi.testclient import TestClient


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "benchmark_web_phase3.py"
SPEC = importlib.util.spec_from_file_location("benchmark_web_phase3", SCRIPT_PATH)
assert SPEC and SPEC.loader
benchmark = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = benchmark
SPEC.loader.exec_module(benchmark)


def test_percentile_and_summary_use_the_phase3_contract():
    samples = [
        benchmark.Sample(latency_ms=10.0, status_code=200),
        benchmark.Sample(latency_ms=20.0, status_code=200),
        benchmark.Sample(latency_ms=30.0, status_code=401),
    ]

    assert benchmark.percentile([10.0, 20.0, 30.0], 0.50) == 20.0
    assert benchmark.percentile([10.0, 20.0, 30.0], 0.95) == 29.0
    assert benchmark.summarize(samples) == {
        "count": 3,
        "p50_ms": 20.0,
        "p95_ms": 29.0,
        "max_ms": 30.0,
        "status_counts": {"200": 2, "401": 1},
    }


def test_parser_defaults_to_environment_without_exposing_the_access_token(monkeypatch):
    monkeypatch.setenv("PERF_API_BASE_URL", "https://api.example.test")
    monkeypatch.setenv("PERF_ACCESS_TOKEN", "must-not-be-logged")

    parser = benchmark.build_parser()
    args = parser.parse_args([])

    assert args.base_url == "https://api.example.test"
    assert "must-not-be-logged" not in parser.format_help()


def configure_app(tmp_path, monkeypatch):
    import importlib

    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "phase3.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(client: TestClient) -> None:
    response = client.post(
        "/api/auth/register",
        json={
            "email": "phase3@example.test",
            "password": "phase3-password",
            "display_name": "Phase 3",
        },
    )
    assert response.status_code == 200
    client.headers["x-csrf-token"] = response.json()["csrf_token"]


class WebPerformanceLogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextmanager
def capture_web_performance_logs(app_module):
    logger = app_module.WEB_PERFORMANCE_LOGGER
    handler = WebPerformanceLogCapture()
    previous_level = logger.level
    previous_disabled = logger.disabled
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.disabled = False
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.disabled = previous_disabled


def web_performance_record(records: list[logging.LogRecord], path: str) -> dict:
    payloads = [
        json.loads(record.getMessage())
        for record in records
        if record.getMessage().startswith('{"event":"web_request_performance"')
    ]
    return next(item for item in payloads if item["path"] == path)


def test_cloud_auth_provider_is_reused_for_matching_configuration(monkeypatch):
    import backend.app as app_module

    constructed = []

    class FakeProvider:
        def __init__(self, url, audience, *, supabase_anon_key):
            constructed.append((url, audience, supabase_anon_key))

        def authenticate(self, credential, **_kwargs):
            return {"subject": credential}

    monkeypatch.setattr(app_module, "SupabaseJWTAuthProvider", FakeProvider)
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://phase3.supabase.test",
            supabase_anon_key="anon-test-key",
        ),
    )
    app_module.cloud_auth_provider.cache_clear()
    try:
        assert app_module.authenticate_cloud_bearer("Bearer first")["subject"] == "Bearer first"
        assert app_module.authenticate_cloud_bearer("Bearer second")["subject"] == "Bearer second"
        assert constructed == [
            ("https://phase3.supabase.test", "authenticated", "anon-test-key")
        ]
    finally:
        app_module.cloud_auth_provider.cache_clear()


def test_request_performance_log_has_safe_core_metrics(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/v1/me")
    assert response.status_code == 200

    metric = web_performance_record(records, "/api/v1/me")
    assert metric["status_code"] == 200
    assert metric["total_ms"] >= 0
    # Local authentication performs four session/user maintenance statements;
    # /me must not add a fifth duplicate user lookup.
    assert metric["sql_query_count"] == 4
    assert metric["db_acquisition_ms"] >= 0
    assert metric["external_http_request_count"] == 0
    assert "phase3-password" not in json.dumps(metric)
    assert "catti_local_session" not in json.dumps(metric)


def test_slow_cloud_identity_resolution_does_not_block_health(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://phase3.supabase.test",
        ),
    )

    def slow_resolver(credential: str):
        if credential:
            time.sleep(0.15)
            return {
                "id": "phase3-cloud-user",
                "display_name": "Phase 3 Cloud",
                "role": "learner",
                "status": "active",
                "email_verified": 1,
            }
        return None

    monkeypatch.setattr(app_module, "resolve_cloud_request_user", slow_resolver)

    async def scenario():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            slow = asyncio.create_task(
                client.get("/api/v1/session", headers={"Authorization": "Bearer test"})
            )
            await asyncio.sleep(0.02)
            started_at = time.perf_counter()
            health = await client.get("/api/v1/health")
            health_ms = (time.perf_counter() - started_at) * 1000
            session = await slow
            return health, session, health_ms

    health, session, health_ms = asyncio.run(scenario())
    assert health.status_code == 200
    assert session.status_code == 200
    assert health_ms < 100


def test_admin_user_list_uses_fixed_aggregate_query_count(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    connection = app_module.connect()
    try:
        created_at = app_module.now()
        for index in range(5):
            connection.execute(
                """INSERT INTO users
                (id, display_name, role, created_at, email, password_hash,
                 is_active, username, status, email_verified, last_login_at,
                 updated_at)
                VALUES (?, ?, 'learner', ?, ?, NULL, 1, ?, 'active', 1, NULL, ?)""",
                (
                    f"phase3-list-user-{index}",
                    f"Phase 3 List User {index}",
                    created_at,
                    f"phase3-list-user-{index}@example.test",
                    f"phase3_list_{index}",
                    created_at,
                ),
            )
        connection.commit()
    finally:
        connection.close()

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/v1/admin/users")
    assert response.status_code == 200
    assert response.json()["total"] == 6
    assert all(item["submission_count"] == 0 for item in response.json()["items"])

    metric = web_performance_record(records, "/api/v1/admin/users")
    # Local session maintenance (4) + permission check (1) + user list (1)
    # + the five grouped counter queries.  It is independent of user count.
    assert metric["sql_query_count"] == 11


def test_bootstrap_batches_full_material_payloads(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    created_ids = []
    for index in range(6):
        response = client.post(
            "/api/materials",
            json={
                "title": f"Phase 3 material {index}",
                "text": "Source paragraph one.\n\nSource paragraph two.",
                "reference_text": "Reference paragraph one.\n\nReference paragraph two."
                if index == 0
                else None,
            },
        )
        assert response.status_code == 200
        created_ids.append(response.json()["id"])

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/bootstrap")
    assert response.status_code == 200
    materials = response.json()["materials"]
    assert {item["id"] for item in materials} == set(created_ids)
    referenced = next(item for item in materials if item["id"] == created_ids[0])
    assert referenced["references"][0]["text"].startswith("Reference paragraph one")
    assert referenced["references"][0]["version_count"] == 1
    assert len(referenced["references"][0]["segments"]) == 2

    metric = web_performance_record(records, "/api/bootstrap")
    # The local session contributes four queries.  With six full material
    # payloads this stays bounded instead of adding roughly five queries/item.
    assert metric["sql_query_count"] <= 24


def test_bootstrap_batches_review_events_without_mixing_groups(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    connection = app_module.connect()
    try:
        owner_id = app_module.row(
            connection,
            "SELECT id FROM users WHERE email = ?",
            ("phase3@example.test",),
        )["id"]
        next_review_at = "2026-08-12T00:00:00+00:00"
        created_at = "2026-08-11T00:00:00+00:00"
        for review_id, title in (
            ("phase5-review-a", "A"),
            ("phase5-review-b", "B"),
            ("phase5-review-c", "C"),
        ):
            connection.execute(
                """INSERT INTO review_items
                (id, owner_id, title, body, severity, category, status,
                 next_review_at, created_at)
                VALUES (?, ?, ?, 'detail', 'major', 'accuracy', 'new', ?, ?)""",
                (review_id, owner_id, title, next_review_at, created_at),
            )
        for event_id, review_id, event_at in (
            ("phase5-event-a-old", "phase5-review-a", "2026-08-11T01:00:00+00:00"),
            ("phase5-event-a-new", "phase5-review-a", "2026-08-11T02:00:00+00:00"),
            ("phase5-event-c", "phase5-review-c", "2026-08-11T03:00:00+00:00"),
        ):
            connection.execute(
                """INSERT INTO review_events
                (id, review_item_id, owner_id, action, previous_status,
                 next_review_at, note, created_at)
                VALUES (?, ?, ?, 'learning', 'new', ?, 'test', ?)""",
                (event_id, review_id, owner_id, next_review_at, event_at),
            )
        connection.commit()
    finally:
        connection.close()

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/bootstrap")
    assert response.status_code == 200
    reviews = {item["id"]: item for item in response.json()["reviewItems"]}

    assert [event["id"] for event in reviews["phase5-review-a"]["events"]] == [
        "phase5-event-a-new",
        "phase5-event-a-old",
    ]
    assert reviews["phase5-review-b"]["events"] == []
    assert [event["id"] for event in reviews["phase5-review-c"]["events"]] == [
        "phase5-event-c",
    ]
    for review_id, review in reviews.items():
        assert all(event["review_item_id"] == review_id for event in review["events"])

    metric = web_performance_record(records, "/api/bootstrap")
    # Four local-session statements plus twelve bootstrap statements: review
    # events use one grouped query instead of one query for each of three cards.
    assert metric["sql_query_count"] == 16


def test_bootstrap_batches_subscription_pending_counts(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    connection = app_module.connect()
    try:
        owner_id = app_module.row(
            connection,
            "SELECT id FROM users WHERE email = ?",
            ("phase3@example.test",),
        )["id"]
        created_at = "2026-08-11T00:00:00+00:00"
        for subscription_id in (
            "phase5-subscription-a",
            "phase5-subscription-b",
            "phase5-subscription-c",
        ):
            connection.execute(
                """INSERT INTO subscriptions
                (id, owner_id, source_id, name, feed_url, interval_hours, enabled,
                 last_checked_at, created_at)
                VALUES (?, ?, NULL, ?, ?, 24, 1, NULL, ?)""",
                (
                    subscription_id,
                    owner_id,
                    subscription_id,
                    f"https://example.test/{subscription_id}",
                    created_at,
                ),
            )
        for item_id, subscription_id, status in (
            ("phase5-item-a-1", "phase5-subscription-a", "pending_review"),
            ("phase5-item-a-2", "phase5-subscription-a", "pending_review"),
            ("phase5-item-a-done", "phase5-subscription-a", "approved"),
            ("phase5-item-c-1", "phase5-subscription-c", "pending_review"),
        ):
            connection.execute(
                """INSERT INTO subscription_items
                (id, subscription_id, owner_id, title, url, published_at, summary,
                 status, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
                (
                    item_id,
                    subscription_id,
                    owner_id,
                    item_id,
                    f"https://example.test/{item_id}",
                    status,
                    created_at,
                ),
            )
        connection.commit()
    finally:
        connection.close()

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/bootstrap")
    assert response.status_code == 200
    pending_counts = {
        item["id"]: item["pending_count"]
        for item in response.json()["subscriptions"]
    }
    assert pending_counts == {
        "phase5-subscription-a": 2,
        "phase5-subscription-b": 0,
        "phase5-subscription-c": 1,
    }

    metric = web_performance_record(records, "/api/bootstrap")
    # Three subscriptions share one GROUP BY query. The previous per-card
    # COUNT(*) loop used two more statements in this scenario.
    assert metric["sql_query_count"] == 16


def test_bootstrap_batches_recent_run_results_without_mixing_runs(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    connection = app_module.connect()
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        owner_id = app_module.row(
            connection,
            "SELECT id FROM users WHERE email = ?",
            ("phase3@example.test",),
        )["id"]
        created_at = "2026-08-11T00:00:00+00:00"
        for index in range(3):
            attempt_id = f"phase5-attempt-{index}"
            run_id = f"phase5-run-{index}"
            connection.execute(
                """INSERT INTO attempts
                (id, material_id, revision_id, owner_id, text, duration_seconds,
                 created_at, answer_mode, segment_translations_json)
                VALUES (?, ?, ?, ?, '', 0, ?, 'full', '[]')""",
                (
                    attempt_id,
                    f"phase5-material-{index}",
                    f"phase5-revision-{index}",
                    owner_id,
                    created_at,
                ),
            )
            connection.execute(
                """INSERT INTO evaluation_runs
                (id, attempt_id, material_id, revision_id, preset_id,
                 selected_provider_ids, status, snapshot_json, created_at,
                 prompt_snapshot)
                VALUES (?, ?, ?, ?, 'preset', '[]', 'completed', '{}', ?, '')""",
                (
                    run_id,
                    attempt_id,
                    f"phase5-material-{index}",
                    f"phase5-revision-{index}",
                    f"2026-08-11T00:00:0{index}+00:00",
                ),
            )
        for result_id, run_id in (
            ("phase5-result-0-a", "phase5-run-0"),
            ("phase5-result-0-b", "phase5-run-0"),
            ("phase5-result-2-a", "phase5-run-2"),
        ):
            connection.execute(
                """INSERT INTO model_results
                (id, evaluation_run_id, provider_id, provider_label, model_name,
                 status, total_score, dimensions_json, issues_json, strengths_json,
                 summary, created_at)
                VALUES (?, ?, 'provider', 'provider', 'model', 'completed', 90,
                        '{}', '[]', '[]', '', ?)""",
                (result_id, run_id, created_at),
            )
        connection.commit()
    finally:
        connection.close()

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/bootstrap")
    assert response.status_code == 200
    runs = {run["id"]: run for run in response.json()["recentRuns"]}
    assert {run_id: len(run["results"]) for run_id, run in runs.items()} == {
        "phase5-run-0": 2,
        "phase5-run-1": 0,
        "phase5-run-2": 1,
    }
    for run_id, run in runs.items():
        assert all(
            result["evaluation_run_id"] == run_id for result in run["results"]
        )

    metric = web_performance_record(records, "/api/bootstrap")
    # Three runs share one result preload instead of three per-run queries.
    assert metric["sql_query_count"] == 16


def test_translation_list_batches_current_snapshot_payloads(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    material = client.post(
        "/api/materials",
        json={"title": "Phase 3 source", "text": "Source text."},
    ).json()
    for index in range(6):
        response = client.post(
            "/api/translations",
            json={
                "title": f"Phase 3 translation {index}",
                "text": f"Translated text {index}.",
                "material_id": material["id"],
            },
        )
        assert response.status_code == 200

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/translations")
    assert response.status_code == 200
    translations = response.json()
    assert len(translations) == 6
    assert all(item["material_title"] == "Phase 3 source" for item in translations)
    assert all(item["source_available"] for item in translations)
    assert all(item["version_count"] == 1 for item in translations)

    metric = web_performance_record(records, "/api/translations")
    # Local session maintenance (4) plus list, material-title and revision
    # preloads.  Six translations no longer add four queries each.
    assert metric["sql_query_count"] <= 8


def test_material_library_batches_summary_queries(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client)
    for index in range(6):
        response = client.post(
            "/api/materials",
            json={
                "title": f"Phase 3 library material {index}",
                "text": "Library source paragraph.",
            },
        )
        assert response.status_code == 200

    with capture_web_performance_logs(app_module) as records:
        response = client.get("/api/workspace?section=library")
    assert response.status_code == 200
    materials = response.json()["materials"]
    assert len(materials) == 6
    assert all(item["detail_loaded"] is False for item in materials)
    assert all(item["segment_count"] >= 1 for item in materials)

    metric = web_performance_record(records, "/api/workspace")
    # Session (4), owner/list plus a bounded set of summary preloads and the
    # library source list.  Six cards do not produce four reads per card.
    assert metric["sql_query_count"] <= 13
    assert metric["query_ms"] > 0
    assert metric["serialization_ms"] > 0
