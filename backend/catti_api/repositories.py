from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.catti_api.models import UserIdentityRecord, UserRecord


def user_dict(user: UserRecord | None) -> dict[str, Any] | None:
    if user is None:
        return None
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "role": user.role,
        "status": user.status,
        "avatar_key": user.avatar_key,
        "email_verified": user.email_verified,
        "is_active": user.is_active,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
        "last_login_at": user.last_login_at,
    }


class SQLAlchemyRepository:
    """Shared account repository contract for SQLite and PostgreSQL engines."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with Session(self.engine) as session:
            return user_dict(session.get(UserRecord, user_id))

    def get_user_by_identity(self, provider: str, subject: str) -> dict[str, Any] | None:
        with Session(self.engine) as session:
            identity = session.scalar(
                select(UserIdentityRecord).where(
                    UserIdentityRecord.provider == provider,
                    UserIdentityRecord.subject == subject,
                )
            )
            return user_dict(session.get(UserRecord, identity.user_id)) if identity else None
