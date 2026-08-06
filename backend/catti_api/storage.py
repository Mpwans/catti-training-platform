from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any, Protocol, Self
from urllib.parse import quote

import httpx


class StorageProvider(Protocol):
    def put(self, key: str, content: bytes, content_type: str) -> str: ...

    def get(self, key: str) -> bytes | None: ...

    def delete(self, key: str) -> None: ...

    def close(self) -> None: ...


def safe_object_key(key: str) -> str:
    normalized = PurePosixPath(str(key).replace("\\", "/"))
    if normalized.is_absolute() or ".." in normalized.parts or not normalized.parts:
        raise ValueError("invalid object key")
    return normalized.as_posix()


class LocalStorageProvider:
    def __init__(self, base_directory: Path):
        self.base_directory = base_directory.resolve()
        self.base_directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        target = (self.base_directory / safe_object_key(key)).resolve()
        if self.base_directory != target and self.base_directory not in target.parents:
            raise ValueError("object key escapes storage root")
        return target

    def put(self, key: str, content: bytes, content_type: str) -> str:
        normalized = safe_object_key(key)
        target = self._path(normalized)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return normalized

    def get(self, key: str) -> bytes | None:
        target = self._path(key)
        return target.read_bytes() if target.is_file() else None

    def delete(self, key: str) -> None:
        target = self._path(key)
        if target.is_file():
            target.unlink()

    def close(self) -> None:
        pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


class SupabaseStorageProvider:
    """Server-side Storage adapter. The service-role key never reaches browsers."""

    def __init__(
        self,
        supabase_url: str,
        service_role_key: str,
        bucket: str,
        *,
        client: httpx.Client | None = None,
    ):
        self.base_url = supabase_url.rstrip("/")
        self.bucket = safe_object_key(bucket)
        self.client = client or httpx.Client(timeout=30)
        self.headers = {
            "Authorization": f"Bearer {service_role_key}",
            "apikey": service_role_key,
        }

    def _url(self, key: str) -> str:
        path = quote(safe_object_key(key), safe="/")
        return f"{self.base_url}/storage/v1/object/{self.bucket}/{path}"

    def put(self, key: str, content: bytes, content_type: str) -> str:
        normalized = safe_object_key(key)
        response = self.client.put(
            self._url(normalized),
            content=content,
            headers={**self.headers, "Content-Type": content_type, "x-upsert": "true"},
        )
        response.raise_for_status()
        return normalized

    def get(self, key: str) -> bytes | None:
        response = self.client.get(self._url(key), headers=self.headers)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content

    def delete(self, key: str) -> None:
        response = self.client.delete(self._url(key), headers=self.headers)
        if response.status_code != 404:
            response.raise_for_status()

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()
