from __future__ import annotations

from typing import Any, Callable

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
        key_resolver: Callable[[str], Any] | None = None,
    ):
        self.supabase_url = supabase_url.rstrip("/")
        self.audience = audience
        self.issuer = f"{self.supabase_url}/auth/v1"
        self.key_resolver = key_resolver
        self.jwks_client = PyJWKClient(f"{self.issuer}/.well-known/jwks.json")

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
        return {
            "subject": claims["sub"],
            "email": claims.get("email"),
            "email_verified": _email_is_confirmed(claims),
            "claims": claims,
        }
