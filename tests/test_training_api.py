from datetime import datetime, timedelta, timezone
from dataclasses import replace
import importlib

from fastapi.testclient import TestClient


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: int) -> None:
        self.value += timedelta(**kwargs)


def make_training_client(tmp_path, monkeypatch):
    monkeypatch.setenv("CATTI_TASK_MODE", "inline")
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "catti-training.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={
            "email": "timer-owner@example.test",
            "password": "test-password-123",
            "display_name": "Timer Owner",
        },
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client, app_module, response.json()["user"]["id"]


def start_timer(client, client_session_id="browser-session", duration_seconds=3600):
    response = client.post(
        "/api/v1/training/sessions",
        json={
            "client_session_id": client_session_id,
            "duration_seconds": duration_seconds,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_training_start_uses_payload_duration_and_falls_back_to_preference(
    tmp_path, monkeypatch
):
    client, app_module, _owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)
    preference = client.patch(
        "/api/v1/me/training-preferences",
        json={"timer_default_seconds": 1_500},
    )
    assert preference.status_code == 200

    direct = start_timer(client, "direct-duration", 1_980)
    assert direct["timer"]["duration_seconds"] == 1_980
    reset = client.post(
        f"/api/v1/training/sessions/{direct['timer']['id']}/reset",
        json={"expected_version": direct["timer"]["version"]},
    )
    assert reset.status_code == 200

    fallback = client.post(
        "/api/v1/training/sessions",
        json={"client_session_id": "preference-fallback"},
    )
    assert fallback.status_code == 200
    assert fallback.json()["timer"]["duration_seconds"] == 1_500

    rejected = client.post(
        "/api/v1/training/sessions",
        json={
            "client_session_id": "untrusted-accounting",
            "duration_seconds": 1_980,
            "elapsed_ms": 999_999,
        },
    )
    assert rejected.status_code == 422


def test_training_daily_summary_upsert_qualifies_postgres_target_column(
    monkeypatch,
):
    app_module = importlib.import_module("backend.app")

    class CapturingConnection:
        def __init__(self):
            self.query = ""

        def execute(self, query, _values):
            self.query = query

    connection = CapturingConnection()
    app_module.record_training_daily_parts(
        connection,
        "owner-1",
        {"2026-01-01": 1_000},
        datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert (
        "elapsed_ms = training_daily_summaries.elapsed_ms + excluded.elapsed_ms"
        in connection.query
    )


def test_training_state_and_lightweight_heartbeat_are_server_authoritative(
    tmp_path, monkeypatch
):
    client, app_module, _owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    idle = client.post(
        "/api/v1/training/state/sync", json={"client_session_id": "browser-session"}
    )
    assert idle.status_code == 200
    assert idle.json()["timer"]["id"] is None
    assert idle.json()["local_date"] == "2026-01-01"
    assert idle.json()["today_training_seconds"] == 0

    started = start_timer(client)
    session_id = started["timer"]["id"]
    assert session_id == started["timer"]["session_id"]
    assert started["timer"]["elapsed_ms"] == 0

    clock.advance(seconds=12)
    # A read computes elapsed time from the server clock without accepting any
    # client-side elapsed/start timestamp.
    refreshed = client.get("/api/v1/training/state")
    assert refreshed.status_code == 200
    assert refreshed.json()["timer"]["elapsed_ms"] == 12_000
    assert refreshed.json()["today_training_seconds"] == 12

    heartbeat = client.post(
        "/api/v1/training/state/sync", json={"client_session_id": "browser-session"}
    )
    assert heartbeat.status_code == 200
    assert heartbeat.json()["timer"]["elapsed_ms"] == 12_000
    assert heartbeat.json()["timer"]["version"] == 2

    rejected = client.post(
        "/api/v1/training/state/sync",
        json={"client_session_id": "browser-session", "elapsed_ms": 9_999_999},
    )
    assert rejected.status_code == 422


def test_training_mutations_capture_entry_effective_time_before_db_work(
    tmp_path, monkeypatch
):
    client, app_module, _owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    original_lock = app_module.lock_training_owner

    def delayed_owner_lock(connection):
        user = original_lock(connection)
        clock.advance(seconds=3)
        return user

    monkeypatch.setattr(app_module, "lock_training_owner", delayed_owner_lock)
    started = start_timer(client, "entry-effective-time")

    assert started["effective_at_utc"] == "2026-01-01T08:00:00+00:00"
    assert started["server_now"] == "2026-01-01T08:00:00+00:00"
    assert started["timer"]["elapsed_ms"] == 0
    assert started["timer"]["last_heartbeat_at"] == "2026-01-01T08:00:00+00:00"

    session_id = started["timer"]["id"]
    pause_version = started["timer"]["version"]
    paused = client.post(
        f"/api/v1/training/sessions/{session_id}/pause",
        json={"expected_version": pause_version},
    )

    assert paused.status_code == 200
    assert paused.json()["effective_at_utc"] == "2026-01-01T08:00:03+00:00"
    # Only the three seconds before the pause route began are settled. The
    # simulated owner-lock delay after entry does not become training time.
    assert paused.json()["timer"]["elapsed_ms"] == 3_000


def test_training_mutation_responses_include_effective_time(
    tmp_path, monkeypatch
):
    client, app_module, _owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    started = start_timer(client)
    assert started["effective_at_utc"] == started["server_now"]
    session_id = started["timer"]["id"]

    clock.advance(seconds=10)
    paused = client.post(
        f"/api/v1/training/sessions/{session_id}/pause",
        json={"expected_version": started["timer"]["version"]},
    )
    assert paused.status_code == 200
    assert paused.json()["effective_at_utc"] == paused.json()["server_now"]

    resumed = client.post(
        f"/api/v1/training/sessions/{session_id}/resume",
        json={"expected_version": paused.json()["timer"]["version"]},
    )
    assert resumed.status_code == 200
    assert resumed.json()["effective_at_utc"] == resumed.json()["server_now"]

    reset = client.post(
        f"/api/v1/training/sessions/{session_id}/reset",
        json={"expected_version": resumed.json()["timer"]["version"]},
    )
    assert reset.status_code == 200
    assert reset.json()["effective_at_utc"] == reset.json()["server_now"]


def test_training_response_delay_hook_is_off_unless_explicit_local_test_mode(
    monkeypatch,
):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setenv("CATTI_ALLOW_TEST_DELAYS", "1")
    monkeypatch.setenv("CATTI_TEST_TRAINING_MUTATION_DELAY_SECONDS", "3")

    class LocalRequest:
        client = type("Client", (), {"host": "127.0.0.1"})()

    assert app_module.training_test_delay_seconds(LocalRequest()) == 3

    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            database_url="postgresql://production.example.test/db",
        ),
    )
    assert app_module.training_test_delay_seconds(LocalRequest()) == 0


def test_training_lease_caps_elapsed_time_and_pauses(tmp_path, monkeypatch):
    client, app_module, owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    start_timer(client)
    clock.advance(seconds=100)

    state = client.get("/api/v1/training/state")
    assert state.status_code == 200
    snapshot = state.json()
    assert snapshot["timer"]["status"] == "paused"
    assert snapshot["timer"]["elapsed_ms"] == 90_000
    assert snapshot["today_training_seconds"] == 90

    connection = app_module.connect()
    try:
        summary = app_module.row(
            connection,
            "SELECT elapsed_ms FROM training_daily_summaries WHERE owner_id = ? AND local_date = ?",
            (owner_id, "2026-01-01"),
        )
    finally:
        connection.close()
    assert summary == {"elapsed_ms": 90_000}


def test_training_splits_server_elapsed_time_at_session_local_midnight(
    tmp_path, monkeypatch
):
    client, app_module, owner_id = make_training_client(tmp_path, monkeypatch)
    # 23:59:30 in Asia/Shanghai.
    clock = Clock(datetime(2026, 1, 1, 15, 59, 30, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    started = start_timer(client)
    clock.advance(seconds=60)
    synced = client.post(
        "/api/v1/training/state/sync",
        json={"client_session_id": "browser-session"},
    )
    assert synced.status_code == 200
    assert synced.json()["timer"]["id"] == started["timer"]["id"]
    assert synced.json()["local_date"] == "2026-01-02"
    assert synced.json()["today_training_seconds"] == 30

    connection = app_module.connect()
    try:
        summaries = app_module.rows(
            connection,
            """SELECT local_date, elapsed_ms FROM training_daily_summaries
            WHERE owner_id = ? ORDER BY local_date""",
            (owner_id,),
        )
    finally:
        connection.close()
    assert summaries == [
        {"local_date": "2026-01-01", "elapsed_ms": 30_000},
        {"local_date": "2026-01-02", "elapsed_ms": 30_000},
    ]


def test_training_actions_are_versioned_reset_preserves_elapsed_time(
    tmp_path, monkeypatch
):
    client, app_module, owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    started = start_timer(client)
    session_id = started["timer"]["id"]
    clock.advance(seconds=10)
    paused = client.post(
        f"/api/v1/training/sessions/{session_id}/pause",
        json={"expected_version": 1},
    )
    assert paused.status_code == 200
    assert paused.json()["timer"]["elapsed_ms"] == 10_000
    paused_version = paused.json()["timer"]["version"]

    stale = client.post(
        f"/api/v1/training/sessions/{session_id}/resume",
        json={"expected_version": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "training_state_conflict"

    preferences = client.patch(
        "/api/v1/me/training-preferences",
        json={"timezone": "America/New_York", "timer_default_seconds": 1800},
    )
    assert preferences.status_code == 200
    assert preferences.json()["timer_default_seconds"] == 1800

    connection = app_module.connect()
    try:
        unchanged_open_session = app_module.row(
            connection,
            "SELECT timezone, duration_ms, status FROM training_sessions WHERE id = ?",
            (session_id,),
        )
    finally:
        connection.close()
    assert unchanged_open_session == {
        "timezone": "Asia/Shanghai",
        "duration_ms": 3_600_000,
        "status": "paused",
    }

    resumed = client.post(
        f"/api/v1/training/sessions/{session_id}/resume",
        json={"expected_version": paused_version},
    )
    assert resumed.status_code == 200
    resumed_version = resumed.json()["timer"]["version"]
    clock.advance(seconds=5)
    reset = client.post(
        f"/api/v1/training/sessions/{session_id}/reset",
        json={"expected_version": resumed_version},
    )
    assert reset.status_code == 200
    assert reset.json()["timer"]["status"] == "idle"

    connection = app_module.connect()
    try:
        session = app_module.row(
            connection,
            "SELECT status, timezone, elapsed_ms FROM training_sessions WHERE id = ?",
            (session_id,),
        )
        summaries = app_module.rows(
            connection,
            "SELECT elapsed_ms FROM training_daily_summaries WHERE owner_id = ?",
            (owner_id,),
        )
    finally:
        connection.close()
    assert session == {
        "status": "completed",
        # A session's day-boundary semantics stay fixed even if the account
        # timezone is changed while it is paused.
        "timezone": "Asia/Shanghai",
        "elapsed_ms": 15_000,
    }
    assert sum(item["elapsed_ms"] for item in summaries) == 15_000

    next_round = start_timer(client, "new-logical-session")
    assert next_round["created"] is True
    assert next_round["timer"]["id"] != session_id


def test_training_start_is_idempotent_and_allows_only_one_open_session(
    tmp_path, monkeypatch
):
    client, app_module, owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    first = start_timer(client, "logical-session-a")
    repeated = start_timer(client, "logical-session-a")
    assert repeated["created"] is False
    assert repeated["idempotent"] is True
    assert repeated["timer"]["id"] == first["timer"]["id"]

    second = start_timer(client, "logical-session-b")
    assert second["created"] is False
    assert second["reused_open_session"] is True
    assert second["timer"]["id"] == first["timer"]["id"]

    connection = app_module.connect()
    try:
        count = connection.execute(
            """SELECT COUNT(*) FROM training_sessions
            WHERE owner_id = ? AND status IN ('running', 'paused')""",
            (owner_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert count == 1


def test_training_refresh_recovers_running_session_and_dst_elapsed_is_exact(
    tmp_path, monkeypatch
):
    client, app_module, owner_id = make_training_client(tmp_path, monkeypatch)
    # 01:59:30 EST becomes 03:00:30 EDT after one actual minute.
    clock = Clock(datetime(2026, 3, 8, 6, 59, 30, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)
    preference = client.patch(
        "/api/v1/me/training-preferences",
        json={"timezone": "America/New_York"},
    )
    assert preference.status_code == 200

    started = start_timer(client, "tab-one")
    session_id = started["timer"]["id"]
    clock.advance(seconds=60)
    # A reloaded tab does not know the original client_session_id; it can still
    # adopt the one account-wide running session and renew its lease.
    refreshed = client.post(
        "/api/v1/training/state/sync", json={"client_session_id": "tab-two"}
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["timer"]["id"] == session_id
    assert refreshed.json()["timer"]["elapsed_ms"] == 60_000
    assert refreshed.json()["timer"]["status"] == "running"

    connection = app_module.connect()
    try:
        summaries = app_module.rows(
            connection,
            """SELECT local_date, elapsed_ms FROM training_daily_summaries
            WHERE owner_id = ? ORDER BY local_date""",
            (owner_id,),
        )
    finally:
        connection.close()
    assert summaries == [{"local_date": "2026-03-08", "elapsed_ms": 60_000}]


def test_training_preferences_use_server_defaults_and_validate_timezone(
    tmp_path, monkeypatch
):
    client, app_module, _owner_id = make_training_client(tmp_path, monkeypatch)
    clock = Clock(datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(app_module, "training_now", clock.now)

    idle = client.get("/api/v1/training/state")
    assert idle.status_code == 200
    assert idle.json()["timezone"] == "Asia/Shanghai"
    invalid = client.patch(
        "/api/v1/me/training-preferences", json={"timezone": "Mars/Olympus"}
    )
    assert invalid.status_code == 422

    legacy = client.patch(
        "/api/v1/me/training-preferences",
        json={"legacy_timer_default_seconds": 1200},
    )
    assert legacy.status_code == 200
    assert legacy.json()["timer_default_seconds"] == 1200
    # A later legacy browser must not overwrite a server-side preference.
    explicit = client.patch(
        "/api/v1/me/training-preferences",
        json={"timer_default_seconds": 1800},
    )
    assert explicit.status_code == 200
    repeat_legacy = client.patch(
        "/api/v1/me/training-preferences",
        json={"legacy_timer_default_seconds": 600},
    )
    assert repeat_legacy.status_code == 200
    assert repeat_legacy.json()["timer_default_seconds"] == 1800


def test_training_legacy_default_import_is_one_time_and_never_imports_elapsed_time(
    tmp_path, monkeypatch
):
    client, _app_module, _owner_id = make_training_client(tmp_path, monkeypatch)

    first = client.patch(
        "/api/v1/me/training-preferences",
        json={"legacy_timer_default_seconds": 1800},
    )
    assert first.status_code == 200
    assert first.json()["timer_default_seconds"] == 1800
    assert first.json()["timer_default_initialized"] is True

    second = client.patch(
        "/api/v1/me/training-preferences",
        json={"legacy_timer_default_seconds": 900},
    )
    assert second.status_code == 200
    assert second.json()["timer_default_seconds"] == 1800

    elapsed_import = client.patch(
        "/api/v1/me/training-preferences",
        json={"legacy_elapsed_seconds": 999_999},
    )
    assert elapsed_import.status_code == 422
