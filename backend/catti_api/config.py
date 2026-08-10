from __future__ import annotations

from dataclasses import dataclass
import os


def positive_int_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        value = default
    return max(1, value)


@dataclass(frozen=True)
class Settings:
    auth_mode: str
    database_url: str | None
    supabase_url: str | None
    supabase_anon_key: str | None
    supabase_service_role_key: str | None
    supabase_jwt_audience: str
    supabase_storage_bucket: str
    storage_mode: str
    api_origin: str | None
    cookie_secure: bool
    allowed_origins: tuple[str, ...]
    secret_master_key: str | None
    pdf_max_pages: int = 100

    @classmethod
    def from_env(cls) -> "Settings":
        origins = os.getenv(
            "CATTI_ALLOWED_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000,http://[::1]:3000",
        )
        return cls(
            auth_mode=os.getenv("CATTI_AUTH_MODE", "local").strip().lower(),
            database_url=os.getenv("DATABASE_URL") or None,
            supabase_url=os.getenv("SUPABASE_URL") or None,
            supabase_anon_key=os.getenv("SUPABASE_ANON_KEY") or None,
            supabase_service_role_key=os.getenv("SUPABASE_SERVICE_ROLE_KEY") or None,
            supabase_jwt_audience=os.getenv("SUPABASE_JWT_AUDIENCE", "authenticated"),
            supabase_storage_bucket=os.getenv(
                "SUPABASE_STORAGE_BUCKET", "catti-assets"
            ),
            storage_mode=os.getenv("CATTI_STORAGE_MODE", "local").strip().lower(),
            api_origin=os.getenv("CATTI_API_ORIGIN") or None,
            cookie_secure=os.getenv("CATTI_COOKIE_SECURE", "0").strip() == "1",
            allowed_origins=tuple(
                item.strip() for item in origins.split(",") if item.strip()
            ),
            secret_master_key=os.getenv("CATTI_SECRET_MASTER_KEY") or None,
            pdf_max_pages=positive_int_env("PDF_MAX_PAGES", 100),
        )


SETTINGS = Settings.from_env()
