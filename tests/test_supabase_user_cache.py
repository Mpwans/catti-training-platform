from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from backend.catti_api import auth as auth_module
from backend.catti_api.auth import SupabaseJWTAuthProvider


class FakeUserResponse:
    def __init__(self, payload: dict[str, Any]):
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self.payload


@pytest.fixture
def signed_provider():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    provider = SupabaseJWTAuthProvider(
        "https://project.supabase.co",
        "authenticated",
        supabase_anon_key="test-anon-key",
        key_resolver=lambda _: public_key,
    )
    current = datetime.now(timezone.utc)

    def make_token(subject: str, *, expires_at: int | None = None) -> str:
        issued_at = int(current.timestamp())
        return jwt.encode(
            {
                "sub": subject,
                "email": "cache-test@example.test",
                "iss": "https://project.supabase.co/auth/v1",
                "aud": "authenticated",
                "iat": issued_at,
                "exp": expires_at or issued_at + 300,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "test"},
        )

    return provider, make_token, current


def install_user_endpoint(monkeypatch, payload: dict[str, Any]):
    calls: list[None] = []

    def fake_get(*_args, **_kwargs):
        calls.append(None)
        return FakeUserResponse(payload)

    monkeypatch.setattr(auth_module.httpx, "get", fake_get)
    return calls


def test_successful_user_info_is_cached_for_the_same_verified_token(
    monkeypatch, signed_provider
):
    provider, make_token, current = signed_provider
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-user",
            "email": "cache-test@example.test",
            "email_confirmed_at": current.isoformat(),
        },
    )
    token = make_token("cloud-cache-user")
    external_requests: list[str] = []
    timings: list[tuple[str, float]] = []

    assert provider.authenticate(
        f"Bearer {token}",
        timing_observer=lambda name, value: timings.append((name, value)),
        external_request_observer=external_requests.append,
    ) is not None
    assert provider.authenticate(
        f"Bearer {token}",
        timing_observer=lambda name, value: timings.append((name, value)),
        external_request_observer=external_requests.append,
    ) is not None

    assert len(calls) == 1
    assert external_requests == ["supabase_user"]
    assert [name for name, _value in timings].count("supabase_user_ms") == 1


def test_user_info_cache_is_scoped_to_each_token(monkeypatch, signed_provider):
    provider, make_token, current = signed_provider
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-user",
            "email": "cache-test@example.test",
            "email_confirmed_at": current.isoformat(),
        },
    )

    assert provider.authenticate(f"Bearer {make_token('cloud-cache-user-a')}")
    assert provider.authenticate(f"Bearer {make_token('cloud-cache-user-b')}")

    assert len(calls) == 2


def test_user_info_cache_revalidates_after_ttl(monkeypatch, signed_provider):
    provider, make_token, current = signed_provider
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-user",
            "email": "cache-test@example.test",
            "email_confirmed_at": current.isoformat(),
        },
    )
    clock = [float(int(current.timestamp()))]
    monkeypatch.setattr(auth_module.time, "time", lambda: clock[0])
    token = make_token("cloud-cache-user")

    assert provider.authenticate(f"Bearer {token}")
    clock[0] += auth_module.USER_INFO_CACHE_TTL_SECONDS + 1
    assert provider.authenticate(f"Bearer {token}")

    assert len(calls) == 2


def test_user_info_cache_does_not_outlive_jwt_expiry(monkeypatch, signed_provider):
    provider, make_token, current = signed_provider
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-user",
            "email": "cache-test@example.test",
            "email_confirmed_at": current.isoformat(),
        },
    )
    issued_at = int(current.timestamp())
    clock = [float(issued_at)]
    monkeypatch.setattr(auth_module.time, "time", lambda: clock[0])
    token = make_token("cloud-cache-user", expires_at=issued_at + 5)

    assert provider.authenticate(f"Bearer {token}")
    clock[0] += 6
    assert provider.authenticate(f"Bearer {token}")

    assert len(calls) == 2


def test_user_info_cache_has_a_fixed_size_limit(signed_provider):
    provider, _make_token, current = signed_provider
    expires_at = current.timestamp() + 60

    for index in range(auth_module.USER_INFO_CACHE_MAX_ENTRIES + 1):
        provider._cache_user_info(f"cache-key-{index}", {"id": str(index)}, expires_at)

    assert len(provider._user_info_cache) == auth_module.USER_INFO_CACHE_MAX_ENTRIES


def test_failed_user_info_response_is_not_cached(monkeypatch, signed_provider):
    provider, make_token, current = signed_provider
    calls: list[None] = []

    def fake_get(*_args, **_kwargs):
        calls.append(None)
        if len(calls) == 1:
            raise httpx.ConnectError("user endpoint unavailable")
        return FakeUserResponse(
            {
                "id": "cloud-cache-user",
                "email": "cache-test@example.test",
                "email_confirmed_at": current.isoformat(),
            }
        )

    monkeypatch.setattr(auth_module.httpx, "get", fake_get)
    token = make_token("cloud-cache-user")

    assert provider.authenticate(f"Bearer {token}") is not None
    assert provider.authenticate(f"Bearer {token}") is not None

    assert len(calls) == 2


def test_user_info_observers_do_not_expose_credential_or_profile(
    monkeypatch, signed_provider
):
    provider, make_token, current = signed_provider
    profile_email = "private-profile@example.test"
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-user",
            "email": profile_email,
            "email_confirmed_at": current.isoformat(),
        },
    )
    token = make_token("cloud-cache-user")
    timings: list[tuple[str, float]] = []
    external_requests: list[str] = []

    assert provider.authenticate(
        f"Bearer {token}",
        timing_observer=lambda name, value: timings.append((name, value)),
        external_request_observer=external_requests.append,
    )

    observed = repr((timings, external_requests))
    assert len(calls) == 1
    assert token not in observed
    assert hashlib.sha256(token.encode("utf-8")).hexdigest() not in observed
    assert profile_email not in observed


def configure_app(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "catti-user-cache-test.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email: str):
    response = TestClient(app_module.app).post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "test-password-123",
            "display_name": "Cache Test",
        },
    )
    assert response.status_code == 200
    return response.json()["user"]


def configure_cloud_client(tmp_path, monkeypatch, *, role: str):
    app_module = configure_app(tmp_path, monkeypatch)
    email = "cloud-cache@example.test"
    user = register(app_module, email)
    connection = app_module.connect()
    connection.execute("UPDATE users SET role = ? WHERE id = ?", (role, user["id"]))
    connection.commit()
    connection.close()

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    current = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": "cloud-cache-subject",
            "email": email,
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
        supabase_anon_key="test-anon-key",
        key_resolver=lambda _: public_key,
    )
    calls = install_user_endpoint(
        monkeypatch,
        {
            "id": "cloud-cache-subject",
            "email": email,
            "email_confirmed_at": current.isoformat(),
        },
    )
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(
            app_module.SETTINGS,
            auth_mode="supabase",
            supabase_url="https://project.supabase.co",
            supabase_anon_key="test-anon-key",
            supabase_jwt_audience="authenticated",
        ),
    )
    monkeypatch.setattr(app_module, "cloud_auth_provider", lambda *_args: provider)
    client = TestClient(app_module.app, headers={"Authorization": f"Bearer {token}"})
    return app_module, client, user, calls


def test_cached_profile_does_not_bypass_disabled_local_user(tmp_path, monkeypatch):
    app_module, client, user, calls = configure_cloud_client(
        tmp_path, monkeypatch, role="learner"
    )

    assert client.get("/api/v1/session").status_code == 200
    connection = app_module.connect()
    connection.execute(
        "UPDATE users SET is_active = 0, status = 'suspended' WHERE id = ?",
        (user["id"],),
    )
    connection.commit()
    connection.close()

    assert client.get("/api/bootstrap").status_code == 401
    assert len(calls) == 1


def test_cached_profile_does_not_bypass_admin_role_demotion(tmp_path, monkeypatch):
    app_module, client, user, calls = configure_cloud_client(
        tmp_path, monkeypatch, role="admin"
    )

    assert client.get("/api/v1/admin/dashboard").status_code == 200
    connection = app_module.connect()
    connection.execute("UPDATE users SET role = 'learner' WHERE id = ?", (user["id"],))
    connection.commit()
    connection.close()

    assert client.get("/api/v1/admin/dashboard").status_code == 403
    assert len(calls) == 1
