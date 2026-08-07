from __future__ import annotations

from typing import Any, Callable

import httpx
import jwt
from jwt import PyJWKClient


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
        self.jwks_client = PyJWKClient(f"{self.issuer}/.well-known/jwks.json")

    def current_user(self, token: str) -> dict[str, Any] | None:
        if self.user_info_resolver:
            return self.user_info_resolver(token)
        if not self.supabase_anon_key:
            return None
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
        return payload if isinstance(payload, dict) else None

    def authenticate(self, credential: str) -> dict[str, Any] | None:
        token = credential.removeprefix("Bearer ").strip()
        if not token:
            return None
        try:
            key = (
                self.key_resolver(token)
                if self.key_resolver
                else self.jwks_client.get_signing_key_from_jwt(token).key
            )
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
        email = claims.get("email")
        email_verified = _email_is_confirmed(claims)
        if not email_verified:
            current_user = self.current_user(token)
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
