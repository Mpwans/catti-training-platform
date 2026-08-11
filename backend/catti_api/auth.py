from __future__ import annotations

from collections import OrderedDict
from contextvars import ContextVar
import hashlib
from time import perf_counter
import threading
import time
from typing import Any, Callable

import httpx
import jwt
from jwt import PyJWKClient


AuthTimingObserver = Callable[[str, float], None]
ExternalRequestObserver = Callable[[str], None]
_JWKS_REQUEST_OBSERVER: ContextVar[ExternalRequestObserver | None] = ContextVar(
    "jwks_request_observer", default=None
)
USER_INFO_CACHE_TTL_SECONDS = 30
USER_INFO_CACHE_MAX_ENTRIES = 128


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
        self._user_info_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = (
            OrderedDict()
        )
        self._user_info_cache_lock = threading.Lock()

    def _cached_user_info(self, cache_key: str) -> dict[str, Any] | None:
        current_time = time.time()
        with self._user_info_cache_lock:
            cached = self._user_info_cache.get(cache_key)
            if cached is None:
                return None
            expires_at, payload = cached
            if expires_at <= current_time:
                del self._user_info_cache[cache_key]
                return None
            self._user_info_cache.move_to_end(cache_key)
            return dict(payload)

    def _cache_user_info(
        self,
        cache_key: str,
        payload: dict[str, Any],
        jwt_expires_at: float,
    ) -> None:
        current_time = time.time()
        expires_at = min(
            current_time + USER_INFO_CACHE_TTL_SECONDS,
            jwt_expires_at,
        )
        if expires_at <= current_time:
            return
        with self._user_info_cache_lock:
            self._user_info_cache[cache_key] = (expires_at, dict(payload))
            self._user_info_cache.move_to_end(cache_key)
            while len(self._user_info_cache) > USER_INFO_CACHE_MAX_ENTRIES:
                self._user_info_cache.popitem(last=False)

    def current_user(
        self,
        token: str,
        *,
        jwt_expires_at: float | None = None,
        timing_observer: AuthTimingObserver | None = None,
        external_request_observer: ExternalRequestObserver | None = None,
    ) -> dict[str, Any] | None:
        if self.user_info_resolver:
            return self.user_info_resolver(token)
        if not self.supabase_anon_key:
            return None
        cache_key: str | None = None
        if jwt_expires_at is not None:
            cache_key = hashlib.sha256(token.encode("utf-8")).hexdigest()
            cached = self._cached_user_info(cache_key)
            if cached is not None:
                return cached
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
        if not isinstance(payload, dict):
            return None
        if cache_key is not None:
            self._cache_user_info(cache_key, payload, jwt_expires_at)
        return payload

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
                jwt_expires_at=float(claims["exp"]),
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
