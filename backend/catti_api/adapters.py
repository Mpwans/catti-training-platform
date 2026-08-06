from __future__ import annotations

from typing import Any, Protocol


class AuthProvider(Protocol):
    def authenticate(self, credential: str) -> dict[str, Any] | None: ...


class Repository(Protocol):
    def get_user(self, user_id: str) -> dict[str, Any] | None: ...


class StorageProvider(Protocol):
    def put(self, key: str, content: bytes, content_type: str) -> str: ...

    def get(self, key: str) -> bytes | None: ...

    def delete(self, key: str) -> None: ...


class SecretStore(Protocol):
    def put(self, owner_id: str, key: str, value: str) -> str: ...

    def get(self, owner_id: str, reference: str) -> str | None: ...

    def delete(self, owner_id: str, reference: str) -> None: ...
