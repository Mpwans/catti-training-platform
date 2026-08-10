from __future__ import annotations

from contextvars import ContextVar
from time import perf_counter
from typing import Any, Callable

import httpx
import jwt
from jwt import PyJWKClient


AuthTimingObserver = Callable[[str, float], None]
ExternalRequestObserver = Callable[[str], None]
_JWKS_REQUEST_OBSERVER: ContextVar[ExternalRequestObserver | None] = ContextVar(
    "jwks_request_observer", default=None
)


class _ObservedPyJWKClient(PyJWKClient):
    """Report real JWKS cache misses without binding telemetry to a provider."""

    def fetch_data(self) -> Any:
        observer = _JWKS_REQUEST_OBSERVER.get()
        if observer is not None:
            observer("supabase_jwks")
        return super().fetch_data()


def _record_timing(
    observer: AuthTimingObserver | None, name: str, started_at: float
) -> None:
    if observer is not None:
        observer(name, round((perf_counter() - started_at) * 1000, 3))


def _email_is_confirmed(claims: dict[str, Any]) -> bool:
    metadata = claims.get("app_metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    boolean_claims = (
        metadata.get("email_verified"),
        metadata.get("email_confirmed"),
    )
    timestamp_claims = (
        claims.get("confirmed_at"),
        claims.get("email_confirmed_at"),
        metadata.get("confirmed_at"),
        metadata.get("email_confirmed_at"),
    )
    return any(value is True for value in boolean_claims) or any(
        isinstance(value, str) and bool(value.strip()) for value in timestamp_claims
    )


class SupabaseJWTAuthProvider:
    def __init__(
        self,
        supabase_url: str,
        audience: str = "authenticated",
        *,
        supabase_anon_key: str | None = None,
        key_resolver: Callable[[str], Any] | None = None,
        user_info_resolver: Callable[[str], dict[str, Any] | None] | None = None,
    ):
        self.supabase_url = supabase_url.rstrip("/")
        self.audience = audience
        self.issuer = f"{self.supabase_url}/auth/v1"
        self.supabase_anon_key = supabase_anon_key
        self.key_resolver = key_resolver
        self.user_info_resolver = user_info_resolver
        self.jwks_client = _ObservedPyJWKClient(
            f"{self.issuer}/.well-known/jwks.json"
        )

    def current_user(
        self,
        token: str,
        *,
        timing_observer: AuthTimingObserver | None = None,
        external_request_observer: ExternalRequestObserver | None = None,
    ) -> dict[str, Any] | None:
        if self.user_info_resolver:
            return self.user_info_resolver(token)
        if not self.supabase_anon_key:
            return None
        if external_request_observer is not None:
            external_request_observer("supabase_user")
        started_at = perf_counter()
        try:
            response = httpx.get(
                f"{self.issuer}/user",
                headers={
                    "apikey": self.supabase_anon_key,
                    "Authorization": f"Bearer {token}",
                },
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        finally:
            _record_timing(timing_observer, "supabase_user_ms", started_at)
        return payload if isinstance(payload, dict) else None

    def authenticate(
        self,
        credential: str,
        *,
        timing_observer: AuthTimingObserver | None = None,
        external_request_observer: ExternalRequestObserver | None = None,
    ) -> dict[str, Any] | None:
        token = credential.removeprefix("Bearer ").strip()
        if not token:
            return None
        observer_token = _JWKS_REQUEST_OBSERVER.set(external_request_observer)
        jwks_started_at = perf_counter()
        try:
            key = (
                self.key_resolver(token)
                if self.key_resolver
                else self.jwks_client.get_signing_key_from_jwt(token).key
            )
        except jwt.PyJWTError:
            return None
        finally:
            _record_timing(timing_observer, "jwks_ms", jwks_started_at)
            _JWKS_REQUEST_OBSERVER.reset(observer_token)
        verify_started_at = perf_counter()
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256", "ES256"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError:
            return None
        finally:
            _record_timing(timing_observer, "jwt_verify_ms", verify_started_at)
        email = claims.get("email")
        email_verified = _email_is_confirmed(claims)
        if not email_verified:
            current_user = self.current_user(
                token,
                timing_observer=timing_observer,
                external_request_observer=external_request_observer,
            )
            if current_user and str(current_user.get("id") or "") == claims["sub"]:
                email_verified = _email_is_confirmed(current_user)
                if isinstance(current_user.get("email"), str):
                    email = current_user["email"]
        return {
            "subject": claims["sub"],
            "email": email,
            "email_verified": email_verified,
            "claims": claims,
        }
