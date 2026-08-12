from __future__ import annotations

import asyncio
import csv
import logging
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from functools import lru_cache
import hashlib
import io
import json
import os
import re
import sqlite3
import statistics
import socket
import secrets
import threading
import time
import unicodedata
import uuid
import zipfile
import tempfile
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import aiohttp
import fitz
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet
from docx import Document
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
import keyring
from keyring.errors import KeyringError
from pydantic import BaseModel, ConfigDict, Field
from pypdf import PdfReader
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

try:
    from psycopg import IntegrityError as PsycopgIntegrityError
except ImportError:
    PsycopgIntegrityError = SQLAlchemyIntegrityError

from backend.catti_api.config import SETTINGS
from backend.catti_api.permissions import (
    ROLES,
    can_assign_role,
    has_permission,
    permissions_for_role,
)
from backend.catti_api.auth import SupabaseJWTAuthProvider
from backend.catti_api.storage import (
    LocalStorageProvider,
    StorageProvider,
    SupabaseStorageProvider,
)
from backend.catti_api.rate_limit import InMemoryRateLimiter
from backend.catti_api.secrets import SQLiteEncryptedSecretStore
from backend.catti_api.db_compat import (
    close_postgres_connection_pool,
    create_database_connection,
)
from backend.catti_api.migration import (
    ensure_official_prompt_current_uniqueness,
    ensure_processing_task_idempotency_uniqueness,
    secure_business_database,
)


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
ASSET_DIR = DATA_DIR / "material-assets"
ASSET_DIR.mkdir(exist_ok=True)
EXPORT_DIR = DATA_DIR / "exports"
EXPORT_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "catti.db"
KEY_PATH = DATA_DIR / ".local-secret.key"
DEFAULT_OWNER_ID = "owner-local"
POSTGRES_INITIALIZE_ADVISORY_LOCK_ID = 0x43415454495F494E
CURRENT_OWNER_ID: ContextVar[str | None] = ContextVar("current_owner_id", default=DEFAULT_OWNER_ID)
CURRENT_PROCESSING_TASK_ID: ContextVar[str | None] = ContextVar(
    "current_processing_task_id", default=None
)
CURRENT_WORKER_ID: ContextVar[str | None] = ContextVar(
    "current_worker_id", default=None
)
CURRENT_LEASE_TOKEN: ContextVar[str | None] = ContextVar(
    "current_lease_token", default=None
)
CURRENT_PDF_PERFORMANCE: ContextVar[dict[str, Any] | None] = ContextVar(
    "current_pdf_performance", default=None
)
CURRENT_REQUEST_PERFORMANCE: ContextVar[dict[str, Any] | None] = ContextVar(
    "current_request_performance", default=None
)
LEASE_GUARD: ContextVar[Callable[[], bool | None] | None] = ContextVar(
    "lease_guard", default=None
)


class ProcessingLeaseLost(RuntimeError):
    pass


def assert_processing_lease() -> None:
    guard = LEASE_GUARD.get()
    if guard is not None and guard() is False:
        raise ProcessingLeaseLost("Processing task lease is no longer active")


def begin_fenced_business_write(connection: Any) -> None:
    """Lock the active task lease until the caller commits its business writes."""
    task_id = CURRENT_PROCESSING_TASK_ID.get()
    if task_id is None:
        return
    worker_id = CURRENT_WORKER_ID.get()
    lease_token = CURRENT_LEASE_TOKEN.get()
    if not worker_id or not lease_token:
        # Direct in-process test and compatibility paths predate persisted
        # worker identity. They still retain the synchronous lease guard that
        # each write site checks immediately before calling this helper.
        if worker_id is None and lease_token is None and LEASE_GUARD.get() is not None:
            return
        raise ProcessingLeaseLost("Processing task lease identity is incomplete")
    dialect = getattr(connection, "dialect", "sqlite")
    if dialect == "postgresql":
        query = """SELECT 1 FROM processing_tasks
            WHERE id = ? AND status = 'running' AND locked_by = ?
              AND lease_token = ?
              AND CAST(lease_expires_at AS TIMESTAMPTZ) > CURRENT_TIMESTAMP
            FOR UPDATE"""
    else:
        connection.execute("BEGIN IMMEDIATE")
        query = """SELECT 1 FROM processing_tasks
            WHERE id = ? AND status = 'running' AND locked_by = ?
              AND lease_token = ?
              AND julianday(lease_expires_at) > julianday('now')"""
    active = connection.execute(
        query, (task_id, worker_id, lease_token)
    ).fetchone()
    if active is None:
        connection.rollback()
        raise ProcessingLeaseLost("Processing task lease is no longer active")


class OwnerBinding:
    """SQLite adapter resolving the authenticated user at query execution."""


OWNER_ID = OwnerBinding()
sqlite3.register_adapter(OwnerBinding, lambda _: CURRENT_OWNER_ID.get() or "")
PASSWORDS = PasswordHasher()
KEYRING_SERVICE = "CATTI-JA-ZH-Study"
RATE_LIMITER = InMemoryRateLimiter()
LOGGER = logging.getLogger(__name__)
# Uvicorn owns the configured stderr handler in the deployed ASGI process.
# Route structured request measurements through it so INFO events are emitted
# with Uvicorn's normal default log level instead of relying on the root logger.
WEB_PERFORMANCE_LOGGER = logging.getLogger("uvicorn.error")
AVATAR_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
OCR_ENGINE: Any | None = None
OCR_ENGINE_INIT_LOCK = threading.Lock()
OCR_INFERENCE_LOCK = threading.Lock()


WEB_PERFORMANCE_FIELDS = (
    "auth_ms",
    "jwks_ms",
    "jwt_verify_ms",
    "supabase_user_ms",
    "user_lookup_ms",
    "profile_query_ms",
    "materials_ms",
    "translations_ms",
    "settings_ms",
    "admin_or_permission_ms",
    "users_query_ms",
    "stats_query_ms",
    "reviews_query_ms",
    "query_ms",
    "count_query_ms",
    "other_db_ms",
    "db_acquisition_ms",
    "db_query_ms",
    "serialization_ms",
)


def request_performance() -> dict[str, Any] | None:
    return CURRENT_REQUEST_PERFORMANCE.get()


def record_request_timing(field: str, elapsed_ms: float) -> None:
    performance = request_performance()
    if performance is None:
        return
    performance[field] = round(float(performance.get(field, 0.0)) + elapsed_ms, 3)


@contextmanager
def request_performance_stage(field: str):
    started_at = time.perf_counter()
    try:
        yield
    finally:
        record_request_timing(field, (time.perf_counter() - started_at) * 1000)


def record_external_http_request(_service: str) -> None:
    performance = request_performance()
    if performance is not None:
        performance["external_http_request_count"] = int(
            performance.get("external_http_request_count", 0)
        ) + 1


def mark_response_payload_ready() -> None:
    performance = request_performance()
    if performance is not None:
        performance["payload_ready_at"] = time.perf_counter()


def log_web_request_performance(
    performance: dict[str, Any], *, status_code: int, total_ms: float
) -> None:
    payload = {
        "event": "web_request_performance",
        "request_id": performance["request_id"],
        "method": performance["method"],
        "path": performance["path"],
        "status_code": status_code,
        "total_ms": round(total_ms, 3),
        "sql_query_count": int(performance.get("sql_query_count", 0)),
        "external_http_request_count": int(
            performance.get("external_http_request_count", 0)
        ),
    }
    payload.update(
        {
            field: round(float(performance.get(field, 0.0)), 3)
            for field in WEB_PERFORMANCE_FIELDS
        }
    )
    WEB_PERFORMANCE_LOGGER.info(
        "%s", json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )


class PerformanceCursor:
    """Accumulate fetch costs without recording SQL or parameter values."""

    def __init__(self, cursor: Any):
        self._cursor = cursor

    def fetchone(self) -> Any:
        with request_performance_stage("db_query_ms"):
            return self._cursor.fetchone()

    def fetchall(self) -> Any:
        with request_performance_stage("db_query_ms"):
            return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


class PerformanceConnection:
    """Transparent request-scoped DB timing wrapper for SQLite and PostgreSQL."""

    def __init__(self, connection: Any):
        self._connection = connection

    def execute(self, query: str, values: tuple[Any, ...] = ()) -> PerformanceCursor:
        performance = request_performance()
        if performance is not None:
            performance["sql_query_count"] = int(
                performance.get("sql_query_count", 0)
            ) + 1
        with request_performance_stage("db_query_ms"):
            cursor = self._connection.execute(query, values)
        return PerformanceCursor(cursor)

    def executescript(self, script: str) -> Any:
        with request_performance_stage("db_query_ms"):
            return self._connection.executescript(script)

    def __enter__(self) -> "PerformanceConnection":
        self._connection.__enter__()
        return self

    def __exit__(self, *args: Any) -> Any:
        return self._connection.__exit__(*args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

PDF_PERFORMANCE_FIELDS = (
    "request_id",
    "pdf_pages",
    "file_size",
    "upload_read_ms",
    "text_extract_ms",
    "storage_ms",
    "layout_analysis_ms",
    "ocr_used",
    "ocr_candidate_pages",
    "ocr_attempted_pages",
    "ocr_success_pages",
    "ocr_nonempty_pages",
    "ocr_failed_pages",
    # Kept for log-reader compatibility.  New code must use the explicit
    # counters above; this field is an alias for attempted pages.
    "ocr_pages",
    "ocr_init_ms",
    "ocr_inference_ms",
    "database_write_ms",
    "total_ms",
)


def new_pdf_performance(request_id: str | None, file_size: int = 0) -> dict[str, Any]:
    return {
        "request_id": request_id or "unknown",
        "pdf_pages": None,
        "file_size": int(file_size),
        "upload_read_ms": 0.0,
        "text_extract_ms": 0.0,
        "storage_ms": 0.0,
        "layout_analysis_ms": 0.0,
        "ocr_used": False,
        "ocr_candidate_pages": 0,
        "ocr_attempted_pages": 0,
        "ocr_success_pages": 0,
        "ocr_nonempty_pages": 0,
        "ocr_failed_pages": 0,
        "ocr_pages": 0,
        "ocr_init_ms": 0.0,
        "ocr_inference_ms": 0.0,
        "database_write_ms": 0.0,
        "total_ms": 0.0,
        # Wall-clock timestamp lets a later worker process include queue wait
        # in total_ms without logging any user content.
        "_started_at_epoch_ms": time.time() * 1000,
    }


def pdf_elapsed_ms(started_at: float) -> float:
    return round((time.perf_counter() - started_at) * 1000, 2)


def pdf_total_ms(performance: dict[str, Any], fallback_started_at: float) -> float:
    started_at_epoch_ms = performance.get("_started_at_epoch_ms")
    if isinstance(started_at_epoch_ms, (int, float)):
        return round(max(0.0, time.time() * 1000 - started_at_epoch_ms), 2)
    return pdf_elapsed_ms(fallback_started_at)


def log_pdf_performance(
    performance: dict[str, Any],
    *,
    event: str,
    error_type: str | None = None,
    queued: bool | None = None,
) -> None:
    record = {field: performance.get(field) for field in PDF_PERFORMANCE_FIELDS}
    record["event"] = event
    if error_type:
        record["error_type"] = error_type
    if queued is not None:
        record["queued"] = queued
    LOGGER.info("pdf_performance %s", json.dumps(record, ensure_ascii=False, sort_keys=True))


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def identifier(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def processing_identifier(prefix: str, *parts: str) -> str:
    task_id = CURRENT_PROCESSING_TASK_ID.get()
    if task_id is None:
        return identifier(prefix)
    value = "|".join((task_id, *parts))
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


BACKGROUND_TASK_MODES = frozenset({"worker", "embedded"})


def embedded_worker_enabled() -> bool:
    return os.getenv("CATTI_EMBEDDED_WORKER", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def resolved_task_mode(
    configured_mode: str | None,
    *,
    database_url: str | None,
    enable_embedded_worker: bool,
) -> str:
    """Resolve task execution without requiring a second local process.

    Local installations need the same durable behavior as the hosted app: a
    model review must survive navigation and remain visible in the task center.
    A dedicated worker remains the default for an unconfigured cloud database,
    while a local SQLite installation starts the embedded worker by default.
    An explicit ``inline`` setting remains available for compatibility.
    """

    mode = (configured_mode or "").strip().lower()
    if not mode:
        if database_url:
            return "worker"
        return "embedded" if enable_embedded_worker else "inline"
    if mode == "inline" and database_url and enable_embedded_worker:
        return "embedded"
    return mode


def task_mode() -> str:
    return resolved_task_mode(
        os.getenv("CATTI_TASK_MODE"),
        database_url=SETTINGS.database_url,
        enable_embedded_worker=embedded_worker_enabled(),
    )


def uses_background_task_queue() -> bool:
    return task_mode() in BACKGROUND_TASK_MODES


# These handlers are deterministic for a processing task id: retrying one can
# resume/replace its partial output without creating a second user action.
# Keep this allow-list deliberately small; new queue kinds must opt in after
# their idempotency behaviour has been reviewed.
TASK_CENTER_RETRY_KINDS = frozenset({"evaluation", "pdf_reprocess"})


def task_center_item(connection: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Return the owner-safe, UI-oriented representation of a queued task."""
    status = str(task.get("status") or "queued")
    kind = str(task.get("kind") or "unknown")
    attempt_count = max(0, int(task.get("attempt_count") or 0))
    max_attempts = max(1, int(task.get("max_attempts") or 1))
    completed_units = 0
    total_units = 0
    task_context: dict[str, Any] | None = None

    # Evaluation tasks have stable run ids derived from their processing task
    # id, so we can report completed model calls without exposing task payloads.
    if kind == "evaluation":
        try:
            payload = json.loads(task.get("payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        provider_ids = payload.get("provider_ids")
        if isinstance(provider_ids, list):
            total_units = len({str(provider_id) for provider_id in provider_ids if provider_id})
        material_id = payload.get("material_id")
        translation_record_id = payload.get("translation_record_id")
        if isinstance(material_id, str) and material_id:
            task_context = {"material_id": material_id}
            if isinstance(translation_record_id, str) and translation_record_id:
                task_context["translation_record_id"] = translation_record_id
        if total_units:
            run_id = f"run_{hashlib.sha256(str(task.get('id') or '').encode('utf-8')).hexdigest()[:20]}"
            completed_units = int(
                connection.execute(
                    """SELECT COUNT(*) FROM model_results
                    WHERE evaluation_run_id = ?
                      AND status IN ('completed', 'failed')""",
                    (run_id,),
                ).fetchone()[0]
                or 0
            )
            completed_units = min(completed_units, total_units)

    if status == "completed":
        percent, phase = 100, "completed"
    elif status == "failed":
        percent, phase = 100, "failed"
    elif status == "cancelled":
        percent, phase = 0, "cancelled"
    elif status == "running":
        # Keep a running task visibly active even before a worker produces its
        # first model result or extracted draft.
        percent = 15 if not total_units else min(95, 15 + round(80 * completed_units / total_units))
        phase = "processing"
    else:
        percent, phase = 0, "queued"

    return {
        "id": task["id"],
        "kind": kind,
        "status": status,
        "progress": {
            "phase": phase,
            "percent": percent,
            "completed_units": completed_units,
            "total_units": total_units or None,
        },
        "attempt": {"current": attempt_count, "max": max_attempts},
        "retryable": status == "failed" and kind in TASK_CENTER_RETRY_KINDS,
        "error": task.get("error"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "context": task_context,
    }


def is_unique_integrity_error(error: BaseException) -> bool:
    original = getattr(error, "orig", error)
    if isinstance(original, sqlite3.IntegrityError):
        code = getattr(original, "sqlite_errorcode", None)
        return code in {
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
            sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
        } or str(original).startswith("UNIQUE constraint failed")
    return getattr(original, "sqlstate", None) == "23505"


def reusable_processing_task(kind: str, task: dict[str, Any]) -> bool:
    """Keep duplicate clicks idempotent without freezing failed evaluations.

    A queued or running task is always the same in-flight action.  Evaluation
    tasks are a special case once they finish: the worker itself can complete
    successfully while every selected model has failed, which is represented in
    ``result_json.report.status``.  Reusing that terminal task would make every
    later click immediately replay its old error instead of trying the updated
    model configuration or compatibility fallback.
    """

    status = str(task.get("status") or "")
    if status in {"queued", "running"}:
        return True
    if kind != "evaluation" or status != "completed":
        return False
    try:
        result = json.loads(task.get("result_json") or "null")
    except (TypeError, json.JSONDecodeError):
        return True
    report = result.get("report") if isinstance(result, dict) else None
    if not isinstance(report, dict) or report.get("status") is None:
        # Preserve the legacy completed-task behaviour when there is no
        # evaluation payload to classify.
        return True
    return report.get("status") == "completed"


def superseded_task_idempotency_key(idempotency_key: str, task_id: str) -> str:
    """Retain a terminal task for history while freeing its request key."""

    return f"{idempotency_key}:superseded:{task_id}"


def enqueue_processing_task(
    kind: str, payload: dict[str, Any], *, idempotency_key: str | None = None
) -> dict[str, Any]:
    owner_id = str(CURRENT_OWNER_ID.get() or "")
    connection = connect()
    if idempotency_key:
        existing = row(
            connection,
            """SELECT * FROM processing_tasks
            WHERE owner_id = ? AND idempotency_key = ? LIMIT 1""",
            (owner_id, idempotency_key),
        )
        if existing:
            if reusable_processing_task(kind, existing):
                connection.close()
                return existing
            # The original row remains visible in task history, but a terminal
            # failed evaluation must not block a fresh user-requested attempt.
            connection.execute(
                """UPDATE processing_tasks SET idempotency_key = ?
                WHERE id = ? AND owner_id = ? AND idempotency_key = ?""",
                (
                    superseded_task_idempotency_key(idempotency_key, existing["id"]),
                    existing["id"],
                    owner_id,
                    idempotency_key,
                ),
            )
    task_id = identifier("task")
    created = now()
    try:
        connection.execute(
            """INSERT INTO processing_tasks
            (id, owner_id, kind, status, payload_json, result_json, error,
             created_at, updated_at, attempt_count, max_attempts, idempotency_key,
             next_attempt_at)
            VALUES (?, ?, ?, 'queued', ?, NULL, NULL, ?, ?, 0, 3, ?, ?)""",
            (
                task_id,
                owner_id,
                kind,
                json.dumps(payload, ensure_ascii=False),
                created,
                created,
                idempotency_key,
                created,
            ),
        )
        connection.commit()
    except (
        sqlite3.IntegrityError,
        SQLAlchemyIntegrityError,
        PsycopgIntegrityError,
    ) as error:
        connection.rollback()
        if not is_unique_integrity_error(error):
            connection.close()
            raise
        existing = (
            row(
                connection,
                """SELECT * FROM processing_tasks
                WHERE owner_id = ? AND idempotency_key = ? LIMIT 1""",
                (owner_id, idempotency_key),
            )
            if idempotency_key
            else None
        )
        if existing:
            connection.close()
            return existing
        connection.close()
        raise
    except Exception:
        connection.close()
        raise
    task = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,)) or {}
    connection.close()
    return task


def get_cipher() -> Fernet:
    if not KEY_PATH.exists():
        KEY_PATH.write_bytes(Fernet.generate_key())
    return Fernet(KEY_PATH.read_bytes())


def connect() -> Any:
    started_at = time.perf_counter()
    connection = create_database_connection(
        SETTINGS.database_url,
        DB_PATH,
        value_adapter=lambda value: (
            CURRENT_OWNER_ID.get() or "" if isinstance(value, OwnerBinding) else value
        ),
    )
    record_request_timing(
        "db_acquisition_ms", (time.perf_counter() - started_at) * 1000
    )
    return (
        PerformanceConnection(connection)
        if request_performance() is not None
        else connection
    )


def storage_provider() -> StorageProvider:
    if SETTINGS.storage_mode == "supabase":
        if not SETTINGS.supabase_url or not SETTINGS.supabase_service_role_key:
            raise HTTPException(
                status_code=503,
                detail="Supabase Storage 尚未配置服务端地址和 Service Role Key",
            )
        return SupabaseStorageProvider(
            SETTINGS.supabase_url,
            SETTINGS.supabase_service_role_key,
            SETTINGS.supabase_storage_bucket,
        )
    return LocalStorageProvider(ASSET_DIR)


@contextmanager
def managed_storage_provider():
    provider = storage_provider()
    try:
        yield provider
    finally:
        close = getattr(provider, "close", None)
        if close:
            close()


def store_material_asset(
    material_id: str,
    asset_id: str,
    original_name: str,
    content: bytes,
    content_type: str | None,
) -> tuple[str, str]:
    suffix = Path(original_name).suffix.lower() or ".bin"
    key = f"materials/{str(CURRENT_OWNER_ID.get())}/{material_id}/{asset_id}{suffix}"
    with managed_storage_provider() as provider:
        provider.put(key, content, content_type or "application/octet-stream")
        if isinstance(provider, LocalStorageProvider):
            stored_path = str((provider.base_directory / key).resolve())
        else:
            stored_path = key
    return stored_path, key


@contextmanager
def material_asset_local_path(asset: dict[str, Any]):
    storage_key = asset.get("storage_key")
    if not storage_key:
        yield Path(asset["stored_path"])
        return
    with managed_storage_provider() as provider:
        content = provider.get(storage_key)
    if content is None:
        raise FileNotFoundError("材料原始文件在对象存储中不存在")
    suffix = Path(asset.get("original_name") or storage_key).suffix or ".bin"
    with tempfile.TemporaryDirectory(prefix="catti-asset-") as directory:
        path = Path(directory) / f"asset{suffix}"
        path.write_bytes(content)
        yield path


def rows(connection: sqlite3.Connection, query: str, values: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(item) for item in connection.execute(query, values).fetchall()]


def row(connection: sqlite3.Connection, query: str, values: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    item = connection.execute(query, values).fetchone()
    return dict(item) if item else None


def lock_user_role_updates(connection: sqlite3.Connection) -> None:
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        connection.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
    else:
        connection.execute("BEGIN IMMEDIATE")


def transition_pending_submission(
    connection: sqlite3.Connection,
    submission_id: str,
    *,
    status: str,
    reviewer_id: str | None,
    reason: str,
    updated_at: str,
) -> bool:
    cursor = connection.execute(
        """UPDATE submissions
        SET status = ?, reviewer_id = ?, decision_reason = ?, updated_at = ?
        WHERE id = ? AND status = 'pending'""",
        (status, reviewer_id, reason, updated_at, submission_id),
    )
    return cursor.rowcount == 1


def ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {item["name"] for item in connection.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def put_api_key(profile_id: str, api_key: str) -> str:
    if SETTINGS.auth_mode == "supabase":
        if not SETTINGS.secret_master_key:
            raise HTTPException(
                status_code=503,
                detail="云端模型密钥主密钥尚未配置",
            )
        connection = connect()
        try:
            store = SQLiteEncryptedSecretStore(connection, SETTINGS.secret_master_key)
            store.initialize()
            return store.put(
                str(CURRENT_OWNER_ID.get()), f"provider:{profile_id}", api_key
            )
        except ValueError as error:
            raise HTTPException(
                status_code=503,
                detail="云端模型密钥主密钥格式无效，请在部署平台重新生成 32 字节 URL-safe Base64 值",
            ) from error
        finally:
            connection.close()
    try:
        keyring.set_password(KEYRING_SERVICE, profile_id, api_key)
    except KeyringError as error:
        raise HTTPException(status_code=503, detail=f"Windows 凭据库不可用，无法保存 API Key：{error}") from error
    return profile_id


def get_api_key(profile: dict[str, Any]) -> str | None:
    reference = profile.get("secret_ref")
    if not reference:
        return None
    if SETTINGS.auth_mode == "supabase":
        if not SETTINGS.secret_master_key:
            return None
        connection = connect()
        store = SQLiteEncryptedSecretStore(connection, SETTINGS.secret_master_key)
        store.initialize()
        value = store.get(str(CURRENT_OWNER_ID.get()), reference)
        connection.close()
        return value
    try:
        return keyring.get_password(KEYRING_SERVICE, reference)
    except KeyringError:
        return None


def delete_api_key(profile: dict[str, Any]) -> None:
    reference = profile.get("secret_ref") or profile.get("id")
    if SETTINGS.auth_mode == "supabase":
        if not SETTINGS.secret_master_key or not reference:
            return
        connection = connect()
        store = SQLiteEncryptedSecretStore(connection, SETTINGS.secret_master_key)
        store.initialize()
        store.delete(str(CURRENT_OWNER_ID.get()), str(reference))
        connection.close()
        return
    try:
        keyring.delete_password(KEYRING_SERVICE, str(profile.get("id")))
    except (KeyringError, Exception):
        pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, display_name TEXT NOT NULL, role TEXT NOT NULL, created_at TEXT NOT NULL,
  email TEXT, password_hash TEXT, is_active INTEGER NOT NULL DEFAULT 1,
  username TEXT, avatar_key TEXT, status TEXT NOT NULL DEFAULT 'active',
  email_verified INTEGER NOT NULL DEFAULT 1, last_login_at TEXT, updated_at TEXT,
  timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai', timer_default_seconds INTEGER NOT NULL DEFAULT 3600,
  timer_default_initialized_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
  csrf_token TEXT, user_agent TEXT, ip_hash TEXT, last_seen_at TEXT,
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS user_identities (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, provider TEXT NOT NULL, subject TEXT NOT NULL,
  email TEXT, created_at TEXT NOT NULL, linked_at TEXT,
  UNIQUE(provider, subject), FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
  base_url TEXT, trust_level TEXT NOT NULL, fetch_mode TEXT NOT NULL, rights_status TEXT NOT NULL,
  visibility TEXT NOT NULL, status TEXT NOT NULL, notes TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS materials (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT, title TEXT NOT NULL, topic TEXT,
  difficulty TEXT NOT NULL, catti_type TEXT NOT NULL, language_pair TEXT NOT NULL,
  visibility TEXT NOT NULL, status TEXT NOT NULL, source_url TEXT, content_hash TEXT NOT NULL,
  current_revision_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  is_public_snapshot INTEGER NOT NULL DEFAULT 0, public_content_id TEXT,
  FOREIGN KEY(source_id) REFERENCES sources(id)
);
CREATE TABLE IF NOT EXISTS material_revisions (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, version INTEGER NOT NULL, text TEXT NOT NULL,
  extraction_method TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL,
  FOREIGN KEY(material_id) REFERENCES materials(id)
);
CREATE TABLE IF NOT EXISTS material_assets (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, owner_id TEXT NOT NULL, kind TEXT NOT NULL,
  original_name TEXT NOT NULL, stored_path TEXT NOT NULL, mime_type TEXT, content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL, storage_key TEXT, FOREIGN KEY(material_id) REFERENCES materials(id)
);
CREATE TABLE IF NOT EXISTS extraction_drafts (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, asset_id TEXT, owner_id TEXT NOT NULL,
  status TEXT NOT NULL, extraction_mode TEXT NOT NULL, quality_score REAL NOT NULL DEFAULT 0,
  note TEXT, created_at TEXT NOT NULL, applied_revision_id TEXT,
  FOREIGN KEY(material_id) REFERENCES materials(id), FOREIGN KEY(asset_id) REFERENCES material_assets(id)
);
CREATE TABLE IF NOT EXISTS extraction_blocks (
  id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, page_number INTEGER NOT NULL, sort_order INTEGER NOT NULL,
  x0 REAL, y0 REAL, x1 REAL, y1 REAL, text TEXT NOT NULL, role TEXT NOT NULL, included INTEGER NOT NULL DEFAULT 1,
  confidence REAL NOT NULL DEFAULT 0.5, created_at TEXT NOT NULL, FOREIGN KEY(draft_id) REFERENCES extraction_drafts(id)
);
CREATE TABLE IF NOT EXISTS segments (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, revision_id TEXT NOT NULL, owner_id TEXT NOT NULL,
  sort_order INTEGER NOT NULL, text TEXT NOT NULL, unit TEXT NOT NULL DEFAULT 'paragraph', source_block_ids TEXT,
  created_at TEXT NOT NULL, FOREIGN KEY(material_id) REFERENCES materials(id), FOREIGN KEY(revision_id) REFERENCES material_revisions(id)
);
CREATE TABLE IF NOT EXISTS reference_translations (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, text TEXT NOT NULL, source_label TEXT NOT NULL,
  source_url TEXT, verification_status TEXT NOT NULL, created_at TEXT NOT NULL,
  is_public_snapshot INTEGER NOT NULL DEFAULT 0, public_content_id TEXT,
  FOREIGN KEY(material_id) REFERENCES materials(id)
);
CREATE TABLE IF NOT EXISTS translation_records (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, material_id TEXT, revision_id TEXT, attempt_id TEXT,
  title TEXT NOT NULL, text TEXT NOT NULL, category TEXT NOT NULL DEFAULT '未分类',
  tags_json TEXT NOT NULL DEFAULT '[]', source_label TEXT, visibility TEXT NOT NULL DEFAULT 'private',
  status TEXT NOT NULL DEFAULT 'draft', archived INTEGER NOT NULL DEFAULT 0,
  source_snapshot TEXT, source_title_snapshot TEXT,
  is_public_snapshot INTEGER NOT NULL DEFAULT 0, public_content_id TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  FOREIGN KEY(material_id) REFERENCES materials(id),
  FOREIGN KEY(revision_id) REFERENCES material_revisions(id),
  FOREIGN KEY(attempt_id) REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS provider_profiles (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, label TEXT NOT NULL, provider_type TEXT NOT NULL,
  model TEXT NOT NULL, base_url TEXT, encrypted_key TEXT, key_present INTEGER NOT NULL DEFAULT 0,
  is_demo INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, timeout_seconds INTEGER NOT NULL DEFAULT 45,
  thinking_mode TEXT NOT NULL DEFAULT 'disabled', reasoning_effort TEXT NOT NULL DEFAULT 'standard', api_style TEXT NOT NULL DEFAULT 'auto',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompt_templates (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL,
  body TEXT NOT NULL, is_system INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, material_id TEXT NOT NULL, revision_id TEXT NOT NULL, owner_id TEXT NOT NULL,
  text TEXT NOT NULL, duration_seconds INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
  answer_mode TEXT NOT NULL DEFAULT 'full', segment_translations_json TEXT,
  FOREIGN KEY(material_id) REFERENCES materials(id), FOREIGN KEY(revision_id) REFERENCES material_revisions(id)
);
CREATE TABLE IF NOT EXISTS evaluation_runs (
  id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, material_id TEXT NOT NULL, revision_id TEXT NOT NULL,
  preset_id TEXT NOT NULL, selected_provider_ids TEXT NOT NULL, status TEXT NOT NULL, snapshot_json TEXT NOT NULL,
  created_at TEXT NOT NULL, FOREIGN KEY(attempt_id) REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS model_results (
  id TEXT PRIMARY KEY, evaluation_run_id TEXT NOT NULL, provider_id TEXT NOT NULL, provider_label TEXT NOT NULL,
  model_name TEXT NOT NULL, status TEXT NOT NULL, total_score REAL, dimensions_json TEXT, issues_json TEXT,
  strengths_json TEXT, summary TEXT, created_at TEXT NOT NULL,
  FOREIGN KEY(evaluation_run_id) REFERENCES evaluation_runs(id)
);
CREATE TABLE IF NOT EXISTS terms (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, japanese TEXT NOT NULL, chinese TEXT NOT NULL, category TEXT,
  note TEXT, material_id TEXT, segment_quote TEXT, attempt_id TEXT, issue_json TEXT, status TEXT NOT NULL,
  next_review_at TEXT, created_at TEXT NOT NULL, term_type TEXT NOT NULL DEFAULT 'word', tags_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT, archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS practice_drafts (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, material_id TEXT NOT NULL, revision_id TEXT NOT NULL,
  answer_mode TEXT NOT NULL DEFAULT 'full', text TEXT NOT NULL DEFAULT '', segment_translations_json TEXT NOT NULL DEFAULT '[]',
  selected_provider_ids TEXT NOT NULL DEFAULT '[]', duration_seconds INTEGER NOT NULL DEFAULT 0, timer_seconds INTEGER NOT NULL DEFAULT 3600,
  context_key TEXT NOT NULL DEFAULT 'material', translation_record_id TEXT, save_sequence INTEGER NOT NULL DEFAULT 0,
  client_version TEXT, updated_at TEXT NOT NULL, UNIQUE(owner_id, material_id, revision_id, context_key),
  FOREIGN KEY(material_id) REFERENCES materials(id), FOREIGN KEY(revision_id) REFERENCES material_revisions(id)
);
CREATE TABLE IF NOT EXISTS training_sessions (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, client_session_id TEXT NOT NULL,
  status TEXT NOT NULL, timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
  duration_ms INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL DEFAULT 0,
  last_resumed_at TEXT, last_heartbeat_at TEXT, lease_expires_at TEXT,
  paused_at TEXT, completed_at TEXT, version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(owner_id, client_session_id), FOREIGN KEY(owner_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS training_daily_summaries (
  owner_id TEXT NOT NULL, local_date TEXT NOT NULL, elapsed_ms INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL, PRIMARY KEY(owner_id, local_date),
  FOREIGN KEY(owner_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS translation_revisions (
  id TEXT PRIMARY KEY, translation_id TEXT NOT NULL, owner_id TEXT NOT NULL, version INTEGER NOT NULL,
  text TEXT NOT NULL, answer_mode TEXT NOT NULL DEFAULT 'full', segment_translations_json TEXT NOT NULL DEFAULT '[]',
  attempt_id TEXT, reason TEXT, created_at TEXT NOT NULL,
  UNIQUE(translation_id, version), FOREIGN KEY(translation_id) REFERENCES translation_records(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS reference_generation_runs (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, material_id TEXT NOT NULL, revision_id TEXT NOT NULL,
  prompt_id TEXT NOT NULL, prompt_snapshot TEXT NOT NULL, input_mode TEXT NOT NULL, selected_provider_ids TEXT NOT NULL,
  user_translation TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reference_generation_results (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, provider_id TEXT, provider_label TEXT NOT NULL, model_name TEXT NOT NULL,
  status TEXT NOT NULL, text TEXT, warnings_json TEXT NOT NULL DEFAULT '[]', checks_json TEXT NOT NULL DEFAULT '{}',
  is_synthesis INTEGER NOT NULL DEFAULT 0, verification_status TEXT NOT NULL DEFAULT 'unverified', error TEXT,
  created_at TEXT NOT NULL, FOREIGN KEY(run_id) REFERENCES reference_generation_runs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS reference_translation_revisions (
  id TEXT PRIMARY KEY, reference_id TEXT NOT NULL, owner_id TEXT NOT NULL, version INTEGER NOT NULL,
  text TEXT NOT NULL, segments_json TEXT NOT NULL DEFAULT '[]', reason TEXT, created_at TEXT NOT NULL,
  UNIQUE(reference_id, version), FOREIGN KEY(reference_id) REFERENCES reference_translations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_items (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, material_id TEXT, attempt_id TEXT, title TEXT NOT NULL,
  body TEXT, severity TEXT NOT NULL, category TEXT, status TEXT NOT NULL, next_review_at TEXT NOT NULL,
  created_at TEXT NOT NULL, dedupe_key TEXT, provider_labels_json TEXT, occurrence_count INTEGER NOT NULL DEFAULT 1,
  merged_into TEXT
);
CREATE TABLE IF NOT EXISTS review_events (
  id TEXT PRIMARY KEY, review_item_id TEXT NOT NULL, owner_id TEXT NOT NULL, action TEXT NOT NULL,
  previous_status TEXT, next_review_at TEXT, note TEXT, created_at TEXT NOT NULL,
  FOREIGN KEY(review_item_id) REFERENCES review_items(id)
);
CREATE TABLE IF NOT EXISTS ui_preferences (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, preference_key TEXT NOT NULL, value_json TEXT NOT NULL,
  updated_at TEXT NOT NULL, UNIQUE(owner_id, preference_key)
);
CREATE TABLE IF NOT EXISTS subscriptions (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT, name TEXT NOT NULL, feed_url TEXT NOT NULL,
  interval_hours INTEGER NOT NULL DEFAULT 24, enabled INTEGER NOT NULL DEFAULT 1, last_checked_at TEXT,
  created_at TEXT NOT NULL, FOREIGN KEY(source_id) REFERENCES sources(id)
);
CREATE TABLE IF NOT EXISTS subscription_items (
  id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL, owner_id TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
  published_at TEXT, summary TEXT, status TEXT NOT NULL DEFAULT 'pending_review', created_at TEXT NOT NULL,
  UNIQUE(subscription_id, url), FOREIGN KEY(subscription_id) REFERENCES subscriptions(id)
);
CREATE TABLE IF NOT EXISTS processing_tasks (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL,
  result_json TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  attempt_count INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
  idempotency_key TEXT, locked_by TEXT, lease_token TEXT, lease_expires_at TEXT, next_attempt_at TEXT
);
CREATE TABLE IF NOT EXISTS submissions (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, resource_type TEXT NOT NULL, resource_id TEXT NOT NULL,
  snapshot_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', reviewer_id TEXT,
  decision_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  FOREIGN KEY(owner_id) REFERENCES users(id), FOREIGN KEY(reviewer_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS public_content_records (
  id TEXT PRIMARY KEY, submission_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL,
  resource_type TEXT NOT NULL, resource_id TEXT NOT NULL,
  public_resource_type TEXT NOT NULL, public_resource_id TEXT NOT NULL,
  title TEXT NOT NULL, topic TEXT, language_pair TEXT,
  snapshot_json TEXT NOT NULL, visibility TEXT NOT NULL DEFAULT 'private',
  status TEXT NOT NULL DEFAULT 'draft', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  published_at TEXT, deleted_at TEXT,
  FOREIGN KEY(submission_id) REFERENCES submissions(id)
);
CREATE TABLE IF NOT EXISTS audit_logs (
  id TEXT PRIMARY KEY, actor_id TEXT NOT NULL, action TEXT NOT NULL, target_type TEXT NOT NULL,
  target_id TEXT NOT NULL, reason TEXT NOT NULL, before_json TEXT, after_json TEXT,
  request_id TEXT, created_at TEXT NOT NULL, FOREIGN KEY(actor_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS anki_exports (
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, filename TEXT NOT NULL UNIQUE,
  storage_key TEXT NOT NULL, stored_path TEXT NOT NULL, created_at TEXT NOT NULL,
  FOREIGN KEY(owner_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS platform_settings (
  setting_key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_by TEXT NOT NULL,
  updated_at TEXT NOT NULL, FOREIGN KEY(updated_by) REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_materials_owner_status ON materials(owner_id, status);
CREATE INDEX IF NOT EXISTS idx_materials_source_id ON materials(source_id);
CREATE INDEX IF NOT EXISTS idx_revisions_material_id ON material_revisions(material_id, version);
CREATE INDEX IF NOT EXISTS idx_assets_material_id ON material_assets(material_id);
CREATE INDEX IF NOT EXISTS idx_terms_owner_review ON terms(owner_id, next_review_at);
CREATE INDEX IF NOT EXISTS idx_review_items_owner_due ON review_items(owner_id, next_review_at);
CREATE INDEX IF NOT EXISTS idx_results_run ON model_results(evaluation_run_id);
CREATE INDEX IF NOT EXISTS idx_segments_revision ON segments(revision_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_drafts_material ON extraction_drafts(material_id, created_at);
CREATE INDEX IF NOT EXISTS idx_review_events_item ON review_events(review_item_id, created_at);
CREATE INDEX IF NOT EXISTS idx_subscription_items_status ON subscription_items(owner_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_user_expiry ON sessions(user_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_practice_drafts_owner_material ON practice_drafts(owner_id, material_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_training_sessions_owner_updated ON training_sessions(owner_id, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_training_sessions_one_open ON training_sessions(owner_id) WHERE status IN ('running', 'paused');
CREATE INDEX IF NOT EXISTS idx_training_daily_summaries_owner_date ON training_daily_summaries(owner_id, local_date);
CREATE INDEX IF NOT EXISTS idx_translation_records_owner_updated ON translation_records(owner_id, archived, updated_at);
CREATE INDEX IF NOT EXISTS idx_translation_revisions_record ON translation_revisions(translation_id, version);
CREATE INDEX IF NOT EXISTS idx_reference_generation_material ON reference_generation_runs(owner_id, material_id, created_at);
CREATE INDEX IF NOT EXISTS idx_reference_revisions_record ON reference_translation_revisions(reference_id, version);
CREATE INDEX IF NOT EXISTS idx_submissions_status_created ON submissions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_public_content_inventory ON public_content_records(public_resource_type, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at);
"""


DEFAULT_PROMPT = """你是日语 CATTI 二级笔译（日译中）练习的审校教师。以原文意义为准，以参考译文为辅助，不按字面相同与否扣分。必须识别多种合理译法。

请按 JSON 返回：total_score（0-100）、dimensions（accuracy、completeness、expression、style、terminology，各 0-100）、issues（severity: critical/major/minor/uncertain，category，source_quote，target_quote，reason，suggestion，confidence）、strengths（字符串数组）、summary（中文简洁总结）。

critical 用于错译、反义、关键漏译/增译或严重术语错误；major 用于明显影响意义、逻辑、文体或一致性的错误；minor 用于不影响核心正确率的表达问题；uncertain 用于合理异译或证据不足的情况，默认不扣分。"""

REVIEW_PROMPT_V2 = """你是 CATTI 日语二级笔译（日译中）训练的资深审校教师。以原文意义和语境为最高依据，参考译文只作证据，不把合理异译当作错误。
请只返回 JSON：total_score、dimensions（accuracy、completeness、expression、style、terminology）、issues、strengths、summary。
issues 中 severity 只能为 critical/major/minor/uncertain；category 只能使用：准确性、完整性、术语、专名、语法、自然度、文体、衔接、一致性、其他。每条问题必须提供原文和译文中的最短可定位引用、原因、建议、置信度；证据不足时用 uncertain 且不扣分。"""

REFERENCE_PROMPT_V1 = """你是专业日译中译者。生成忠实、完整、自然、符合中文书面语习惯的参考译文。不得擅自增删事实；数字、专名、否定、引号和逻辑关系必须逐项核对。translation 必须严格保留原文段落数量和顺序，段落之间使用两个换行符；不得把多段合并成一段。
只返回 JSON：translation（完整译文）、warnings（仍需人工确认之处的数组）、checks（对象，包含 paragraph_coverage、numbers、proper_nouns、negation、quotes）。"""

REVIEW_PROMPT_ZH_JA_V1 = """你是 CATTI 日语二级笔译（中译日）训练的资深审校教师。以中文原文意义和语境为最高依据，参考译文只作证据，不把合理异译当作错误。
请只返回 JSON：total_score、dimensions（accuracy、completeness、expression、style、terminology）、issues、strengths、summary。
issues 中 severity 只能为 critical/major/minor/uncertain；category 只能使用：准确性、完整性、术语、专名、语法、自然度、文体、衔接、一致性、其他。重点核对日语译文的助词、时态、敬体/简体统一、搭配、汉字词误用和母语自然度。每条问题必须提供中文原文和日语译文中的最短可定位引用、中文原因与建议；证据不足时用 uncertain 且不扣分。"""

REFERENCE_PROMPT_ZH_JA_V1 = """你是专业中译日译者。生成忠实、完整、自然、符合日语书面语习惯的参考译文。不得擅自增删事实；数字、专名、否定、引号、主语省略和逻辑关系必须逐项核对。translation 必须严格保留原文段落数量和顺序，段落之间使用两个换行符；不得把多段合并成一段。
只返回 JSON：translation（完整日语译文）、warnings（仍需人工确认之处的数组）、checks（对象，包含 paragraph_coverage、numbers、proper_nouns、negation、quotes）。"""

SUMMARY_PROMPT_V1 = """你是翻译训练综述教师。仅根据给出的结构化模型结果整理共识、分歧和下一步行动，不修改或掩盖任何模型原始结论。只返回 JSON。"""

PDF_CLEANUP_PROMPT_V1 = """你是日语训练材料版面清洗助手。区分标题、正文、页眉、页脚、页码、来源和推广信息；不得改写正文，只能给出保留、排除、排序和分段建议。"""

REVIEW_OUTPUT_CONTRACT = """每条 issues 必须严格包含这些字段：
{"severity":"minor","category":"准确性","source_quote":"原文中的原样连续子串","target_quote":"考生译文中的原样连续子串","reason":"中文原因","suggestion":"中文修改建议","confidence":0.85,"segment_id":null}
source_quote 和 target_quote 禁止用概括、改写或参考译文代替，必须能在本次原文和考生译文中逐字找到。除确属漏译或增译而不存在对应文本外，两项均不得为空；无法提供可定位证据时不要创建该问题。
strengths 必须是 JSON 字符串数组；即使只有一条优点也必须写成 ["具体优点"]，没有优点时写 []，不得返回单个字符串或对象。"""


def table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {item["name"] for item in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def infer_language_pair(text: str) -> str:
    return "ja-zh" if re.search(r"[\u3040-\u30ff]", str(text or "")) else "zh-ja"


USERNAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{2,14}$")


def username_candidate(email: str | None, display_name: str | None, user_id: str) -> str:
    if user_id == DEFAULT_OWNER_ID:
        return "mpw"
    source = (email or "").split("@", 1)[0] or (display_name or "") or "user"
    normalized = unicodedata.normalize("NFKD", source).encode("ascii", "ignore").decode().lower()
    normalized = re.sub(r"[^a-z0-9_]+", "_", normalized).strip("_")
    if not normalized or not normalized[0].isalpha():
        normalized = f"user_{normalized}".strip("_")
    normalized = normalized[:15]
    if len(normalized) < 3:
        normalized = f"{normalized or 'user'}_user"[:15]
    return normalized


def unique_username(connection: sqlite3.Connection, candidate: str, user_id: str | None = None) -> str:
    base = candidate if USERNAME_PATTERN.fullmatch(candidate) else "user"
    value = base
    suffix = 2

    def username_taken(username: str) -> dict[str, Any] | None:
        if user_id is None:
            return row(connection, "SELECT id FROM users WHERE username = ?", (username,))
        return row(
            connection,
            "SELECT id FROM users WHERE username = ? AND id != ?",
            (username, user_id),
        )

    while username_taken(value):
        marker = f"_{suffix}"
        value = f"{base[:15 - len(marker)]}{marker}"
        suffix += 1
    return value


def apply_schema_migrations(connection: sqlite3.Connection) -> None:
    """Apply data-preserving migrations inside the caller's transaction."""
    applied = {item["version"] for item in rows(connection, "SELECT version FROM schema_migrations")}
    if 1 not in applied:
        old_columns = table_columns(connection, "practice_drafts")
        connection.execute("ALTER TABLE practice_drafts RENAME TO practice_drafts_legacy")
        connection.execute(
            """CREATE TABLE practice_drafts (
              id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, material_id TEXT NOT NULL, revision_id TEXT NOT NULL,
              answer_mode TEXT NOT NULL DEFAULT 'full', text TEXT NOT NULL DEFAULT '', segment_translations_json TEXT NOT NULL DEFAULT '[]',
              selected_provider_ids TEXT NOT NULL DEFAULT '[]', duration_seconds INTEGER NOT NULL DEFAULT 0, timer_seconds INTEGER NOT NULL DEFAULT 3600,
              context_key TEXT NOT NULL DEFAULT 'material', translation_record_id TEXT, save_sequence INTEGER NOT NULL DEFAULT 0,
              client_version TEXT, updated_at TEXT NOT NULL, UNIQUE(owner_id, material_id, revision_id, context_key),
              FOREIGN KEY(material_id) REFERENCES materials(id), FOREIGN KEY(revision_id) REFERENCES material_revisions(id)
            )"""
        )
        context_expr = "context_key" if "context_key" in old_columns else "'material'"
        translation_expr = "translation_record_id" if "translation_record_id" in old_columns else "NULL"
        sequence_expr = "save_sequence" if "save_sequence" in old_columns else "0"
        client_expr = "client_version" if "client_version" in old_columns else "NULL"
        connection.execute(
            f"""INSERT INTO practice_drafts
            (id, owner_id, material_id, revision_id, answer_mode, text, segment_translations_json, selected_provider_ids,
             duration_seconds, timer_seconds, context_key, translation_record_id, save_sequence, client_version, updated_at)
            SELECT id, owner_id, material_id, revision_id, answer_mode, text, segment_translations_json, selected_provider_ids,
             duration_seconds, timer_seconds, {context_expr}, {translation_expr}, {sequence_expr}, {client_expr}, updated_at
            FROM practice_drafts_legacy"""
        )
        connection.execute("DROP TABLE practice_drafts_legacy")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_practice_drafts_owner_material ON practice_drafts(owner_id, material_id, updated_at)")
        connection.execute("INSERT INTO schema_migrations VALUES (1, 'contextual practice drafts', ?)", (now(),))
    if 2 not in applied:
        ensure_column(connection, "prompt_templates", "purpose", "TEXT NOT NULL DEFAULT 'review'")
        ensure_column(connection, "prompt_templates", "parent_id", "TEXT")
        ensure_column(connection, "prompt_templates", "is_default", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "prompt_templates", "updated_at", "TEXT")
        ensure_column(connection, "review_items", "issue_json", "TEXT")
        ensure_column(connection, "review_items", "source_snapshot", "TEXT")
        ensure_column(connection, "review_items", "target_snapshot", "TEXT")
        ensure_column(connection, "reference_translations", "owner_id", "TEXT")
        ensure_column(connection, "reference_translations", "kind", "TEXT NOT NULL DEFAULT 'manual'")
        ensure_column(connection, "reference_translations", "generation_result_id", "TEXT")
        ensure_column(connection, "evaluation_runs", "prompt_snapshot", "TEXT")
        ensure_column(connection, "translation_records", "current_translation_revision_id", "TEXT")
        ensure_column(connection, "translation_records", "answer_mode", "TEXT NOT NULL DEFAULT 'full'")
        connection.execute("UPDATE prompt_templates SET updated_at = COALESCE(updated_at, created_at)")
        connection.execute("UPDATE reference_translations SET owner_id = COALESCE(owner_id, (SELECT owner_id FROM materials WHERE materials.id = reference_translations.material_id))")
        connection.execute("INSERT INTO schema_migrations VALUES (2, 'versioned translations and prompts', ?)", (now(),))
    if 3 not in applied:
        for record in rows(connection, "SELECT * FROM translation_records"):
            current = row(connection, "SELECT id FROM translation_revisions WHERE translation_id = ? ORDER BY version DESC LIMIT 1", (record["id"],))
            if current:
                connection.execute("UPDATE translation_records SET current_translation_revision_id = ? WHERE id = ?", (current["id"], record["id"]))
                continue
            revision_id = identifier("translation_revision")
            connection.execute(
                """INSERT INTO translation_revisions
                (id, translation_id, owner_id, version, text, answer_mode, segment_translations_json, attempt_id, reason, created_at)
                VALUES (?, ?, ?, 1, ?, ?, '[]', ?, '迁移现有译文', ?)""",
                (revision_id, record["id"], record["owner_id"], record.get("text") or "", record.get("answer_mode") or "full", record.get("attempt_id"), record.get("created_at") or now()),
            )
            connection.execute("UPDATE translation_records SET current_translation_revision_id = ? WHERE id = ?", (revision_id, record["id"]))
        connection.execute("INSERT INTO schema_migrations VALUES (3, 'backfill translation revisions', ?)", (now(),))
    if 4 not in applied:
        for result in rows(connection, "SELECT id, evaluation_run_id, issues_json FROM model_results WHERE status = 'completed'"):
            try:
                issues = json.loads(result.get("issues_json") or "[]")
                run = row(connection, "SELECT snapshot_json FROM evaluation_runs WHERE id = ?", (result["evaluation_run_id"],))
                snapshot = json.loads((run or {}).get("snapshot_json") or "{}")
                normalized = []
                for issue in issues:
                    if not isinstance(issue, dict):
                        continue
                    category, raw_category = normalize_category(issue.get("raw_category") or issue.get("category"))
                    normalized.append({**issue, "category": category, "raw_category": raw_category})
                normalized = enrich_issue_locations(normalized, snapshot.get("source", ""), snapshot.get("target", ""))
                connection.execute("UPDATE model_results SET issues_json = ? WHERE id = ?", (json.dumps(normalized, ensure_ascii=False), result["id"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        for review in rows(connection, "SELECT id, category, title FROM review_items"):
            category, _ = normalize_category(review.get("category"))
            connection.execute("UPDATE review_items SET category = ? WHERE id = ?", (category, review["id"]))
        connection.execute("INSERT INTO schema_migrations VALUES (4, 'canonical issue categories', ?)", (now(),))
    if 5 not in applied:
        ensure_column(connection, "provider_profiles", "api_style", "TEXT NOT NULL DEFAULT 'auto'")
        connection.execute("INSERT INTO schema_migrations VALUES (5, 'provider api style', ?)", (now(),))
    if 6 not in applied:
        ensure_column(connection, "prompt_templates", "scope", "TEXT NOT NULL DEFAULT 'custom'")
        ensure_column(connection, "prompt_templates", "language_pair", "TEXT NOT NULL DEFAULT 'any'")
        ensure_column(connection, "prompt_templates", "status", "TEXT NOT NULL DEFAULT 'current'")
        ensure_column(connection, "prompt_templates", "supersedes_id", "TEXT")
        connection.execute("UPDATE prompt_templates SET scope = CASE WHEN is_system = 1 THEN 'official' ELSE 'custom' END")
        connection.execute("UPDATE prompt_templates SET language_pair = 'ja-zh' WHERE purpose IN ('review', 'reference_translation') AND is_system = 1")
        connection.execute("DELETE FROM prompt_templates WHERE is_system = 1 AND owner_id != ?", (DEFAULT_OWNER_ID,))
        connection.execute("UPDATE prompt_templates SET status = 'history', is_default = 0 WHERE id IN ('preset_catti_ja_zh_v1', 'preset_reference_v1')")
        connection.execute("INSERT INTO schema_migrations VALUES (6, 'global direction-aware official prompts', ?)", (now(),))
    if 7 not in applied:
        ensure_column(connection, "reference_translations", "revision_id", "TEXT")
        ensure_column(connection, "reference_translations", "current_reference_revision_id", "TEXT")
        ensure_column(connection, "reference_translations", "visibility", "TEXT NOT NULL DEFAULT 'private'")
        ensure_column(connection, "reference_translations", "status", "TEXT NOT NULL DEFAULT 'draft'")
        ensure_column(connection, "reference_translations", "archived", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "reference_translations", "updated_at", "TEXT")
        for reference in rows(connection, "SELECT * FROM reference_translations"):
            material = row(connection, "SELECT current_revision_id FROM materials WHERE id = ?", (reference["material_id"],))
            revision_id = reference.get("revision_id") or (material or {}).get("current_revision_id")
            current = row(connection, "SELECT id FROM reference_translation_revisions WHERE reference_id = ? ORDER BY version DESC LIMIT 1", (reference["id"],))
            if not current:
                current_id = identifier("reference_revision")
                connection.execute(
                    "INSERT INTO reference_translation_revisions VALUES (?, ?, ?, 1, ?, '[]', '迁移现有参考译文', ?)",
                    (current_id, reference["id"], reference.get("owner_id") or DEFAULT_OWNER_ID, reference["text"], reference.get("created_at") or now()),
                )
            else:
                current_id = current["id"]
            connection.execute(
                "UPDATE reference_translations SET revision_id = ?, current_reference_revision_id = ?, updated_at = COALESCE(updated_at, created_at) WHERE id = ?",
                (revision_id, current_id, reference["id"]),
            )
        connection.execute("INSERT INTO schema_migrations VALUES (7, 'versioned reference translations', ?)", (now(),))
    if 8 not in applied:
        ensure_column(connection, "review_items", "archived", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "review_items", "updated_at", "TEXT")
        connection.execute("UPDATE review_items SET updated_at = COALESCE(updated_at, created_at)")
        connection.execute("INSERT INTO schema_migrations VALUES (8, 'review archive lifecycle', ?)", (now(),))
    if 9 not in applied:
        candidates = rows(connection, """SELECT materials.id, material_revisions.text
            FROM materials JOIN material_revisions ON material_revisions.id = materials.current_revision_id
            WHERE materials.language_pair = 'ja-zh' AND materials.catti_type = '日译中'""")
        for material in candidates:
            text = str(material.get("text") or "")
            if len(text) >= 80 and infer_language_pair(text) == "zh-ja":
                connection.execute("UPDATE materials SET language_pair = 'zh-ja', catti_type = '中译日', updated_at = ? WHERE id = ?", (now(), material["id"]))
        connection.execute("INSERT INTO schema_migrations VALUES (9, 'repair legacy hardcoded language directions', ?)", (now(),))
    if 10 not in applied:
        created = now()
        for template_id, name, body, language_pair, supersedes_id in [
            ("preset_reference_ja_zh_v1_1", "AI 日译中参考译文", REFERENCE_PROMPT_V1, "ja-zh", "preset_reference_ja_zh_v1"),
            ("preset_reference_zh_ja_v1_1", "AI 中译日参考译文", REFERENCE_PROMPT_ZH_JA_V1, "zh-ja", "preset_reference_zh_ja_v1"),
        ]:
            connection.execute("UPDATE prompt_templates SET status = 'history', is_default = 0, updated_at = ? WHERE scope = 'official' AND purpose = 'reference_translation' AND language_pair = ? AND status = 'current'", (created, language_pair))
            connection.execute(
                """INSERT OR IGNORE INTO prompt_templates
                (id, owner_id, name, version, body, is_system, created_at, purpose, parent_id, is_default, updated_at,
                 scope, language_pair, status, supersedes_id)
                VALUES (?, ?, ?, 'v1.1', ?, 1, ?, 'reference_translation', ?, 1, ?, 'official', ?, 'current', ?)""",
                (template_id, DEFAULT_OWNER_ID, name, body, created, supersedes_id, created, language_pair, supersedes_id),
            )
        connection.execute("INSERT INTO schema_migrations VALUES (10, 'paragraph-preserving reference prompts', ?)", (now(),))
    if 11 not in applied:
        for result in rows(connection, "SELECT id, evaluation_run_id, issues_json FROM model_results WHERE status = 'completed'"):
            try:
                issues = json.loads(result.get("issues_json") or "[]")
                run = row(connection, "SELECT snapshot_json FROM evaluation_runs WHERE id = ?", (result["evaluation_run_id"],))
                snapshot = json.loads((run or {}).get("snapshot_json") or "{}")
                repaired = enrich_issue_locations(
                    [issue for issue in issues if isinstance(issue, dict)],
                    snapshot.get("source", ""),
                    snapshot.get("target", ""),
                )
                connection.execute(
                    "UPDATE model_results SET issues_json = ? WHERE id = ?",
                    (json.dumps(repaired, ensure_ascii=False), result["id"]),
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        for review in rows(connection, "SELECT id, issue_json, source_snapshot, target_snapshot FROM review_items WHERE issue_json IS NOT NULL"):
            try:
                issue = json.loads(review.get("issue_json") or "{}")
                source_snapshot = review.get("source_snapshot") or ""
                target_snapshot = review.get("target_snapshot") or ""
                repaired_issue = enrich_issue_locations([issue], source_snapshot, target_snapshot)[0]
                for evidence in repaired_issue.get("provider_evidence", []):
                    if isinstance(evidence, dict) and isinstance(evidence.get("issue"), dict):
                        evidence["issue"] = enrich_issue_locations(
                            [evidence["issue"]], source_snapshot, target_snapshot
                        )[0]
                connection.execute(
                    "UPDATE review_items SET issue_json = ? WHERE id = ?",
                    (json.dumps(repaired_issue, ensure_ascii=False), review["id"]),
                )
            except (TypeError, ValueError, json.JSONDecodeError, IndexError):
                continue
        connection.execute("INSERT INTO schema_migrations VALUES (11, 'recover model issue locations', ?)", (now(),))
    if 12 not in applied:
        ensure_column(connection, "users", "username", "TEXT")
        ensure_column(connection, "users", "avatar_key", "TEXT")
        ensure_column(connection, "users", "status", "TEXT NOT NULL DEFAULT 'active'")
        ensure_column(connection, "users", "email_verified", "INTEGER NOT NULL DEFAULT 1")
        ensure_column(connection, "users", "last_login_at", "TEXT")
        ensure_column(connection, "users", "updated_at", "TEXT")
        ensure_column(connection, "users", "timezone", "TEXT NOT NULL DEFAULT 'Asia/Shanghai'")
        ensure_column(connection, "users", "timer_default_seconds", "INTEGER NOT NULL DEFAULT 3600")
        ensure_column(connection, "users", "timer_default_initialized_at", "TEXT")
        ensure_column(connection, "sessions", "csrf_token", "TEXT")
        ensure_column(connection, "sessions", "user_agent", "TEXT")
        ensure_column(connection, "sessions", "ip_hash", "TEXT")
        ensure_column(connection, "sessions", "last_seen_at", "TEXT")
        ensure_column(connection, "processing_tasks", "attempt_count", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "processing_tasks", "max_attempts", "INTEGER NOT NULL DEFAULT 3")
        ensure_column(connection, "processing_tasks", "idempotency_key", "TEXT")
        ensure_column(connection, "processing_tasks", "locked_by", "TEXT")
        ensure_column(connection, "processing_tasks", "lease_expires_at", "TEXT")
        ensure_column(connection, "processing_tasks", "next_attempt_at", "TEXT")
        connection.execute(
            "UPDATE users SET role = 'owner' WHERE id = ? AND role IN ('admin', 'owner')",
            (DEFAULT_OWNER_ID,),
        )
        connection.execute(
            """UPDATE users SET status = CASE WHEN is_active = 1 THEN 'active' ELSE 'suspended' END,
               email_verified = CASE WHEN password_hash IS NOT NULL THEN 1 ELSE email_verified END,
               updated_at = COALESCE(updated_at, created_at)"""
        )
        for user in rows(connection, "SELECT id, email, display_name, username FROM users ORDER BY created_at"):
            if user.get("username") and USERNAME_PATTERN.fullmatch(user["username"]):
                continue
            candidate = username_candidate(user.get("email"), user.get("display_name"), user["id"])
            connection.execute(
                "UPDATE users SET username = ? WHERE id = ?",
                (unique_username(connection, candidate, user["id"]), user["id"]),
            )
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username) WHERE username IS NOT NULL")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_users_role_status ON users(role, status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_submissions_status_created ON submissions(status, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_processing_tasks_queue ON processing_tasks(status, next_attempt_at, created_at)")
        connection.execute("INSERT INTO schema_migrations VALUES (12, 'public accounts roles and operations', ?)", (now(),))
    if 13 not in applied:
        ensure_column(connection, "material_assets", "storage_key", "TEXT")
        connection.execute(
            "INSERT INTO schema_migrations VALUES (13, 'storage provider object keys', ?)",
            (now(),),
        )
    if 14 not in applied:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS anki_exports (
            id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            filename TEXT NOT NULL UNIQUE, storage_key TEXT NOT NULL,
            stored_path TEXT NOT NULL, created_at TEXT NOT NULL,
            FOREIGN KEY(owner_id) REFERENCES users(id))"""
        )
        connection.execute(
            "INSERT INTO schema_migrations VALUES (14, 'owner-scoped Anki exports', ?)",
            (now(),),
        )
    if 15 not in applied:
        ensure_official_prompt_current_uniqueness(connection)
        connection.execute(
            "INSERT INTO schema_migrations VALUES (15, 'unique official current prompts', ?)",
            (now(),),
        )
    if 16 not in applied:
        # The duplicate-task cleanup also clears active lease state. Older
        # databases reach migration 16 before the lease fencing migration.
        ensure_column(connection, "processing_tasks", "lease_token", "TEXT")
        ensure_processing_task_idempotency_uniqueness(connection)
        connection.execute(
            "INSERT INTO schema_migrations VALUES (16, 'unique processing task idempotency keys', ?)",
            (now(),),
        )
    if 17 not in applied:
        ensure_column(connection, "processing_tasks", "lease_token", "TEXT")
        connection.execute(
            "INSERT INTO schema_migrations VALUES (17, 'processing task lease fencing tokens', ?)",
            (now(),),
        )
    if 18 not in applied:
        connection.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_normalized
            ON users(lower(email)) WHERE email IS NOT NULL"""
        )
        connection.execute(
            "INSERT INTO schema_migrations VALUES (18, 'case insensitive unique user emails', ?)",
            (now(),),
        )
    if 19 not in applied:
        # Public content is a separate, immutable snapshot of an explicitly
        # approved submission.  Private learning rows must never double as a
        # public record merely because an administrator opens the inventory.
        ensure_column(connection, "materials", "is_public_snapshot", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "materials", "public_content_id", "TEXT")
        ensure_column(connection, "reference_translations", "is_public_snapshot", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "reference_translations", "public_content_id", "TEXT")
        ensure_column(connection, "translation_records", "source_snapshot", "TEXT")
        ensure_column(connection, "translation_records", "source_title_snapshot", "TEXT")
        ensure_column(connection, "translation_records", "is_public_snapshot", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(connection, "translation_records", "public_content_id", "TEXT")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS public_content_records (
            id TEXT PRIMARY KEY, submission_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL,
            resource_type TEXT NOT NULL, resource_id TEXT NOT NULL,
            public_resource_type TEXT NOT NULL, public_resource_id TEXT NOT NULL,
            title TEXT NOT NULL, topic TEXT, language_pair TEXT,
            snapshot_json TEXT NOT NULL, visibility TEXT NOT NULL DEFAULT 'private',
            status TEXT NOT NULL DEFAULT 'draft', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            published_at TEXT, deleted_at TEXT,
            FOREIGN KEY(submission_id) REFERENCES submissions(id))"""
        )
        # Keep the newest actionable PDF draft and make repeated clicks reuse
        # it.  Older ready drafts are safe historical candidates, but are not
        # allowed to block the idempotency index.
        ready_by_asset: dict[tuple[str, str, str], bool] = {}
        for draft in rows(
            connection,
            """SELECT id, material_id, asset_id, owner_id FROM extraction_drafts
            WHERE status = 'ready' ORDER BY created_at DESC, id DESC""",
        ):
            key = (
                str(draft.get("material_id") or ""),
                str(draft.get("asset_id") or ""),
                str(draft.get("owner_id") or ""),
            )
            if key in ready_by_asset:
                connection.execute(
                    "UPDATE extraction_drafts SET status = 'superseded' WHERE id = ?",
                    (draft["id"],),
                )
            else:
                ready_by_asset[key] = True
        connection.execute(
            """CREATE INDEX IF NOT EXISTS idx_public_content_inventory
            ON public_content_records(public_resource_type, status, updated_at)"""
        )
        connection.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_extraction_drafts_ready_per_asset
            ON extraction_drafts(material_id, asset_id, owner_id) WHERE status = 'ready'"""
        )
        backfill_translation_source_snapshots(connection)
        connection.execute(
            "INSERT INTO schema_migrations VALUES (19, 'frozen public submissions and translation source snapshots', ?)",
            (now(),),
        )


def seed_prompt_templates(connection: sqlite3.Connection) -> None:
    templates = [
        ("preset_catti_ja_zh_v1", "CATTI 日译中评阅", "v1.0", DEFAULT_PROMPT, "review", "ja-zh", "history", 0),
        ("preset_catti_ja_zh_v2", "CATTI 日译中评阅", "v2.0", REVIEW_PROMPT_V2, "review", "ja-zh", "current", 1),
        ("preset_catti_zh_ja_v1", "CATTI 中译日评阅", "v1.0", REVIEW_PROMPT_ZH_JA_V1, "review", "zh-ja", "current", 1),
        ("preset_reference_ja_zh_v1", "AI 日译中参考译文", "v1.0", REFERENCE_PROMPT_V1, "reference_translation", "ja-zh", "current", 1),
        ("preset_reference_zh_ja_v1", "AI 中译日参考译文", "v1.0", REFERENCE_PROMPT_ZH_JA_V1, "reference_translation", "zh-ja", "current", 1),
        ("preset_summary_v1", "多模型评阅综述", "v1.0", SUMMARY_PROMPT_V1, "report_summary", "any", "current", 1),
        ("preset_pdf_cleanup_v1", "PDF 清洗与分段", "v1.0", PDF_CLEANUP_PROMPT_V1, "document_cleanup", "any", "current", 1),
    ]
    for template_id, name, version, body, purpose, language_pair, status, is_default in templates:
        connection.execute(
            """INSERT OR IGNORE INTO prompt_templates
            (id, owner_id, name, version, body, is_system, created_at, purpose, parent_id, is_default, updated_at,
             scope, language_pair, status, supersedes_id)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, NULL, ?, ?, 'official', ?, ?, NULL)""",
            (template_id, DEFAULT_OWNER_ID, name, version, body, now(), purpose, is_default, now(), language_pair, status),
        )


def remove_untouched_demo_data(connection: sqlite3.Connection) -> None:
    source_text = "中日両国は、地域経済の安定と持続可能な発展に向け、実務レベルでの対話をさらに深めることで一致した。"
    demo = row(connection, "SELECT * FROM materials WHERE id = 'material_trade_dialogue'")
    if not demo or demo.get("content_hash") != hashlib.sha256(source_text.encode()).hexdigest():
        return
    attempt_ids = [item["id"] for item in rows(connection, "SELECT id FROM attempts WHERE material_id = ?", (demo["id"],))]
    if attempt_ids:
        placeholders = ",".join("?" for _ in attempt_ids)
        run_ids = [item["id"] for item in rows(connection, f"SELECT id FROM evaluation_runs WHERE attempt_id IN ({placeholders})", tuple(attempt_ids))]
        if run_ids:
            run_placeholders = ",".join("?" for _ in run_ids)
            connection.execute(f"DELETE FROM model_results WHERE evaluation_run_id IN ({run_placeholders})", tuple(run_ids))
            connection.execute(f"DELETE FROM evaluation_runs WHERE id IN ({run_placeholders})", tuple(run_ids))
        connection.execute(f"DELETE FROM review_events WHERE review_item_id IN (SELECT id FROM review_items WHERE attempt_id IN ({placeholders}))", tuple(attempt_ids))
        connection.execute(f"DELETE FROM review_items WHERE attempt_id IN ({placeholders})", tuple(attempt_ids))
        connection.execute(f"UPDATE terms SET attempt_id = NULL, material_id = NULL WHERE attempt_id IN ({placeholders})", tuple(attempt_ids))
        connection.execute(f"UPDATE translation_records SET attempt_id = NULL, material_id = NULL, revision_id = NULL WHERE attempt_id IN ({placeholders})", tuple(attempt_ids))
        connection.execute(f"DELETE FROM attempts WHERE id IN ({placeholders})", tuple(attempt_ids))
    connection.execute("DELETE FROM practice_drafts WHERE material_id = ?", (demo["id"],))
    connection.execute("UPDATE terms SET material_id = NULL WHERE material_id = ? AND id != 'term_jitsumu'", (demo["id"],))
    connection.execute("DELETE FROM terms WHERE id = 'term_jitsumu'")
    connection.execute("UPDATE translation_records SET material_id = NULL, revision_id = NULL WHERE material_id = ?", (demo["id"],))
    connection.execute("DELETE FROM reference_translations WHERE material_id = ?", (demo["id"],))
    connection.execute("DELETE FROM segments WHERE material_id = ?", (demo["id"],))
    connection.execute("DELETE FROM material_revisions WHERE material_id = ?", (demo["id"],))
    connection.execute("DELETE FROM materials WHERE id = ?", (demo["id"],))


def backfill_review_details(connection: sqlite3.Connection) -> None:
    """Recover traceable context for review cards created before issue snapshots existed."""
    pending = rows(connection, "SELECT * FROM review_items WHERE issue_json IS NULL OR source_snapshot IS NULL OR target_snapshot IS NULL")
    for review in pending:
        attempt = row(connection, "SELECT attempts.*, material_revisions.text AS source_text FROM attempts JOIN material_revisions ON material_revisions.id = attempts.revision_id WHERE attempts.id = ?", (review.get("attempt_id"),))
        if not attempt:
            continue
        suffix = str(review.get("title") or "").split("：", 1)[-1].strip()
        matched_issue = None
        provider_labels: list[str] = []
        results = rows(connection, "SELECT model_results.* FROM model_results JOIN evaluation_runs ON evaluation_runs.id = model_results.evaluation_run_id WHERE evaluation_runs.attempt_id = ?", (attempt["id"],))
        for result in results:
            for issue in json.loads(result.get("issues_json") or "[]"):
                category, _ = normalize_category(issue.get("raw_category") or issue.get("category"))
                quote = str(issue.get("target_quote") or issue.get("source_quote") or "").strip()
                if (category == review.get("category") and (not suffix or suffix == quote or suffix in quote or quote in suffix)):
                    matched_issue = issue
                    provider_labels.append(result.get("provider_label") or result.get("model_name") or "模型")
        connection.execute(
            "UPDATE review_items SET issue_json = COALESCE(issue_json, ?), source_snapshot = COALESCE(source_snapshot, ?), target_snapshot = COALESCE(target_snapshot, ?), provider_labels_json = COALESCE(provider_labels_json, ?) WHERE id = ?",
            (json.dumps(matched_issue, ensure_ascii=False) if matched_issue else None, attempt.get("source_text"), attempt.get("text"), json.dumps(sorted(set(provider_labels)), ensure_ascii=False), review["id"]),
        )


def _run_custom_initialization(connection: Any) -> None:
    connection.executescript(SCHEMA)
    ensure_column(connection, "users", "email", "TEXT")
    ensure_column(connection, "users", "password_hash", "TEXT")
    ensure_column(connection, "users", "is_active", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "users", "timezone", "TEXT NOT NULL DEFAULT 'Asia/Shanghai'")
    ensure_column(connection, "users", "timer_default_seconds", "INTEGER NOT NULL DEFAULT 3600")
    ensure_column(connection, "users", "timer_default_initialized_at", "TEXT")
    ensure_column(connection, "training_sessions", "timezone", "TEXT NOT NULL DEFAULT 'Asia/Shanghai'")
    ensure_column(connection, "attempts", "answer_mode", "TEXT NOT NULL DEFAULT 'full'")
    ensure_column(connection, "attempts", "segment_translations_json", "TEXT")
    ensure_column(connection, "provider_profiles", "secret_ref", "TEXT")
    ensure_column(connection, "provider_profiles", "connection_status", "TEXT NOT NULL DEFAULT 'unverified'")
    ensure_column(connection, "provider_profiles", "last_test_at", "TEXT")
    ensure_column(connection, "provider_profiles", "last_error", "TEXT")
    ensure_column(connection, "provider_profiles", "thinking_mode", "TEXT NOT NULL DEFAULT 'disabled'")
    ensure_column(connection, "provider_profiles", "reasoning_effort", "TEXT NOT NULL DEFAULT 'standard'")
    ensure_column(connection, "provider_profiles", "api_style", "TEXT NOT NULL DEFAULT 'auto'")
    # DeepSeek's OpenAI-compatible API expects the root base URL. Older local
    # profiles may have stored the common, but incorrect for this client, /v1
    # suffix. Keep the profile and credential, only normalize the endpoint.
    connection.execute("UPDATE provider_profiles SET base_url = 'https://api.deepseek.com', connection_status = 'unverified', last_test_at = NULL, last_error = NULL WHERE provider_type = 'deepseek' AND rtrim(base_url, '/') = 'https://api.deepseek.com/v1'")
    ensure_column(connection, "terms", "term_type", "TEXT NOT NULL DEFAULT 'word'")
    ensure_column(connection, "terms", "tags_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(connection, "terms", "updated_at", "TEXT")
    ensure_column(connection, "terms", "archived", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "review_items", "dedupe_key", "TEXT")
    ensure_column(connection, "review_items", "provider_labels_json", "TEXT")
    ensure_column(connection, "review_items", "occurrence_count", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(connection, "review_items", "merged_into", "TEXT")
    if SETTINGS.auth_mode == "local":
        connection.execute(
            """INSERT OR IGNORE INTO users
            (id, display_name, role, created_at, is_active)
            VALUES (?, ?, ?, ?, 1)""",
            (DEFAULT_OWNER_ID, "本地所有者", "owner", now()),
        )
    apply_schema_migrations(connection)
    seed_prompt_templates(connection)
    remove_untouched_demo_data(connection)
    backfill_review_details(connection)
    # Earlier builds had fixed-output demo profiles. Preserve historical rows but
    # make them impossible to select for new evaluations.
    connection.execute("UPDATE provider_profiles SET enabled = 0, connection_status = 'disabled', last_error = '演示模型已停用；请配置并测试真实 API。' WHERE is_demo = 1")
    # Legacy demo builds created a card for every model result. Retain those
    # historical rows but merge duplicate active cards into the earliest one.
    duplicates = rows(connection, """
        SELECT attempt_id, category, title, GROUP_CONCAT(id) AS ids
        FROM review_items
        WHERE merged_into IS NULL
        GROUP BY attempt_id, category, title
        HAVING COUNT(*) > 1
    """)
    for duplicate in duplicates:
        review_ids = [item for item in str(duplicate["ids"]).split(",") if item]
        if len(review_ids) < 2:
            continue
        winner, extras = review_ids[0], review_ids[1:]
        placeholders = ",".join("?" for _ in extras)
        connection.execute(f"UPDATE review_items SET merged_into = ?, status = 'merged' WHERE id IN ({placeholders})", (winner, *extras))
        connection.execute("UPDATE review_items SET occurrence_count = occurrence_count + ? WHERE id = ?", (len(extras), winner))
    for material in rows(connection, "SELECT id, owner_id, current_revision_id FROM materials"):
        segment_count = connection.execute("SELECT COUNT(*) FROM segments WHERE revision_id = ?", (material["current_revision_id"],)).fetchone()[0]
        if segment_count == 0:
            current = row(connection, "SELECT text FROM material_revisions WHERE id = ?", (material["current_revision_id"],))
            if current:
                replace_segments(connection, material["id"], material["current_revision_id"], material["owner_id"], current["text"])
def initialize() -> None:
    connection = connect()
    if getattr(connection, "dialect", "sqlite") != "postgresql":
        _run_custom_initialization(connection)
        try:
            secure_business_database(connection)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return

    lock_acquired = False
    try:
        connection.acquire_session_advisory_lock(
            POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
        )
        lock_acquired = True
        _run_custom_initialization(connection)
        secure_business_database(connection)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        try:
            if lock_acquired:
                connection.release_session_advisory_lock(
                    POSTGRES_INITIALIZE_ADVISORY_LOCK_ID
                )
        finally:
            connection.close()


class SourceInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: str = "website"
    base_url: str | None = None
    trust_level: str = "B"
    fetch_mode: str = "manual_url"
    rights_status: str = "review_required"
    visibility: Literal["private", "public"] = "private"
    notes: str | None = None


class MaterialInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1)
    source_id: str | None = None
    source_url: str | None = None
    topic: str = "未分类"
    difficulty: str = "二级"
    catti_type: str = "日译中"
    language_pair: Literal["ja-zh", "zh-ja"] = "ja-zh"
    reference_text: str | None = None
    reference_label: str = "用户录入参考译文"
    reference_source_url: str | None = None


class MaterialMetadataInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    source_id: str | None = None
    source_url: str | None = None
    topic: str = "未分类"
    difficulty: str = "二级"
    catti_type: str = "日译中"
    language_pair: Literal["ja-zh", "zh-ja"] = "ja-zh"


class TranslationInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1)
    category: str = "未分类"
    tags: list[str] = []
    material_id: str | None = None
    revision_id: str | None = None
    attempt_id: str | None = None
    source_label: str = "手动保存译文"
    answer_mode: Literal["full", "segment"] = "full"
    segment_translations: list[dict[str, str]] = []
    reason: str = "手动保存译文"
    # A saved translation must remain readable even after the source material is
    # permanently removed.  When a material/revision is supplied these are
    # filled from that revision unless the caller explicitly provides them.
    source_snapshot: str | None = Field(default=None, max_length=2_000_000)
    source_title_snapshot: str | None = Field(default=None, max_length=160)


class TranslationUpdateInput(TranslationInput):
    pass


class BilingualPairInput(BaseModel):
    id: str | None = None
    source_text: str = Field(min_length=1)
    reference_text: str = ""
    source_language: Literal["ja", "zh"] | None = None
    target_language: Literal["ja", "zh"] | None = None
    included: bool = True


class UrlImportInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    url: str = Field(min_length=8, max_length=2048)
    source_id: str | None = None
    topic: str = "未分类"
    language_pair: Literal["ja-zh", "zh-ja"] = "ja-zh"
    catti_type: str = "日译中"
    reference_text: str | None = None
    reference_label: str = "用户录入参考译文"
    confirmed_pairs: list[BilingualPairInput] | None = None
    adapter: str | None = Field(default=None, max_length=80)
    captured_content: str | None = Field(default=None, max_length=2_000_000)


class RevisionInput(BaseModel):
    text: str = Field(min_length=1)
    reason: str = "人工校正原文"


class ExtractionBlockInput(BaseModel):
    id: str | None = None
    page_number: int = 1
    sort_order: int = 0
    text: str = Field(min_length=1)
    role: Literal["title", "body", "header", "footer", "metadata"] = "body"
    included: bool = True


class ApplyExtractionInput(BaseModel):
    blocks: list[ExtractionBlockInput] = Field(min_length=1)
    unit: Literal["paragraph", "sentence"] = "paragraph"
    reason: str = "导入校准后保存"


class TextImportPreviewInput(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    title: str = Field(default="", max_length=160)
    language_pair: Literal["ja-zh", "zh-ja"] = "ja-zh"
    mode: Literal["smart", "ai"] = "smart"
    provider_id: str | None = None


class TextImportConfirmInput(MaterialMetadataInput):
    recognition_mode: Literal["smart", "ai"]
    reference_label: str = "双语文本识别（用户确认的参考译文）"
    pairs: list[BilingualPairInput] = Field(min_length=1, max_length=500)


class ProviderInput(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    provider_type: Literal["openai", "deepseek", "openai_compatible"] = "openai_compatible"
    model: str = Field(min_length=1)
    base_url: str | None = None
    api_key: str | None = None
    timeout_seconds: int = Field(default=45, ge=10, le=180)
    thinking_mode: Literal["disabled", "enabled", "auto"] = "disabled"
    reasoning_effort: Literal["standard", "low", "high", "max"] = "standard"
    api_style: Literal["auto", "responses", "chat_completions"] = "auto"


class ProviderUpdateInput(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    provider_type: Literal["openai", "deepseek", "openai_compatible"] = "openai_compatible"
    model: str = Field(min_length=1)
    base_url: str | None = None
    api_key: str | None = None
    timeout_seconds: int = Field(default=45, ge=10, le=180)
    thinking_mode: Literal["disabled", "enabled", "auto"] = "disabled"
    reasoning_effort: Literal["standard", "low", "high", "max"] = "standard"
    api_style: Literal["auto", "responses", "chat_completions"] = "auto"


class SegmentTranslationInput(BaseModel):
    segment_id: str
    text: str = Field(min_length=1)


class DraftSegmentTranslationInput(BaseModel):
    segment_id: str
    text: str = ""


class EvaluationInput(BaseModel):
    material_id: str
    text: str = Field(min_length=1)
    duration_seconds: int = Field(default=0, ge=0)
    provider_ids: list[str] = Field(min_length=1)
    preset_id: str | None = None
    answer_mode: Literal["full", "segment"] = "full"
    segment_translations: list[SegmentTranslationInput] = []
    translation_record_id: str | None = None
    base_run_id: str | None = None


class TermInput(BaseModel):
    japanese: str = Field(min_length=1)
    chinese: str = Field(min_length=1)
    category: str = "未分类"
    note: str = ""
    material_id: str | None = None
    segment_quote: str | None = None
    attempt_id: str | None = None
    issue_json: dict[str, Any] | None = None
    term_type: Literal["word", "phrase", "grammar", "proverb", "usage", "note"] = "word"
    tags: list[str] = []
    status: Literal["new", "learning", "mastered"] = "learning"


class TermUpdateInput(TermInput):
    pass


class PracticeDraftInput(BaseModel):
    answer_mode: Literal["full", "segment"] = "full"
    text: str = ""
    segment_translations: list[DraftSegmentTranslationInput] = []
    provider_ids: list[str] = []
    duration_seconds: int = Field(default=0, ge=0)
    timer_seconds: int = Field(default=3600, ge=0)
    context_key: str = Field(default="material", min_length=1, max_length=180)
    translation_record_id: str | None = None
    save_sequence: int = Field(default=0, ge=0)
    client_version: str | None = Field(default=None, max_length=80)


class ReviewGradeInput(BaseModel):
    action: Literal["again", "hard", "mastered"]


class AnkiExportInput(BaseModel):
    term_ids: list[str] = Field(default_factory=list, max_length=500)
    review_item_ids: list[str] = Field(default_factory=list, max_length=500)


class SubscriptionInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    feed_url: str = Field(min_length=8, max_length=2048)
    source_id: str | None = None
    interval_hours: int = Field(default=24, ge=1, le=720)


class RegisterInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=8, max_length=256)
    display_name: str = Field(min_length=1, max_length=80)


class LoginInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class ProfileUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str | None = Field(default=None, min_length=3, max_length=15, pattern=r"^[a-z][a-z0-9_]{2,14}$")
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    timer_default_seconds: int | None = Field(default=None, ge=60, le=14_400)
    # An old browser may import its local timer preference exactly once.  It
    # never accepts historical elapsed time, so daily statistics stay server-owned.
    legacy_timer_default_seconds: int | None = Field(default=None, ge=60, le=14_400)


class TrainingSessionStartInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_session_id: str = Field(min_length=1, max_length=180)
    # This configures the new round only. Elapsed time and summaries remain
    # exclusively server-derived.
    duration_seconds: int | None = Field(
        default=None,
        ge=60,
        le=14_400,
    )
    expected_version: int | None = Field(default=None, ge=0)


class TrainingExpectedVersionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)


class TrainingStateSyncInput(BaseModel):
    """A lightweight heartbeat/state refresh with no client timing fields."""

    model_config = ConfigDict(extra="forbid")

    client_session_id: str | None = Field(default=None, min_length=1, max_length=180)
    session_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_version: int | None = Field(default=None, ge=1)


class TrainingPreferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    timer_default_seconds: int | None = Field(default=None, ge=60, le=14_400)
    legacy_timer_default_seconds: int | None = Field(
        default=None,
        ge=60,
        le=14_400,
    )


class PasswordUpdateInput(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class AdminUserUpdateInput(BaseModel):
    role: Literal["learner", "contributor", "reviewer", "admin", "owner"]
    status: Literal["active", "suspended"]
    reason: str = Field(min_length=2, max_length=500)


class SubmissionSnapshotOverride(BaseModel):
    """User-edited, whitelisted public copy submitted for moderation.

    This intentionally contains no ownership, resource-id, lifecycle, or
    provider fields.  It is the only content an administrator can later see
    and the only content that may be published.
    """

    title: str | None = Field(default=None, max_length=160)
    text: str | None = Field(default=None, max_length=2_000_000)
    source_text: str | None = Field(default=None, max_length=2_000_000)
    source_title: str | None = Field(default=None, max_length=160)
    translation_text: str | None = Field(default=None, max_length=2_000_000)
    reference_text: str | None = Field(default=None, max_length=2_000_000)
    topic: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=160)
    difficulty: str | None = Field(default=None, max_length=80)
    catti_type: str | None = Field(default=None, max_length=80)
    language_pair: Literal["ja-zh", "zh-ja"] | None = None
    source_url: str | None = Field(default=None, max_length=2048)
    source_label: str | None = Field(default=None, max_length=160)
    tags: list[str] | None = Field(default=None, max_length=60)
    answer_mode: Literal["full", "segment"] | None = None


class SubmissionInput(BaseModel):
    resource_type: Literal["material", "translation", "reference"]
    resource_id: str = Field(min_length=1, max_length=100)
    snapshot_override: SubmissionSnapshotOverride | None = None


class SubmissionDecisionInput(BaseModel):
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=2, max_length=1000)


class AdminReasonInput(BaseModel):
    reason: str = Field(min_length=2, max_length=500)


class MigrationDryRunInput(BaseModel):
    target_manifest: dict[str, Any] | None = None


class PlatformSettingsInput(BaseModel):
    registration_enabled: bool = True
    submissions_enabled: bool = True
    anonymous_library_enabled: bool = True
    reason: str = Field(min_length=2, max_length=500)


class AdminPublicationInput(BaseModel):
    visibility: Literal["private", "public"] = "public"
    status: Literal["draft", "verified", "published", "rejected"] = "published"


class PromptInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    version: str = Field(min_length=1, max_length=30)
    body: str = Field(min_length=20)
    purpose: Literal["review", "reference_translation", "report_summary", "document_cleanup"] = "review"
    language_pair: Literal["ja-zh", "zh-ja", "any"] = "any"
    is_default: bool = False
    parent_id: str | None = None
    reason: str | None = Field(default=None, max_length=500)


class ReferenceGenerationInput(BaseModel):
    material_id: str
    provider_ids: list[str] = Field(min_length=1)
    prompt_id: str | None = None
    input_mode: Literal["blind", "use_current_translation"] = "blind"
    user_translation: str = ""
    synthesize: bool = False


class ReferenceUpdateInput(BaseModel):
    text: str = Field(min_length=1)
    source_label: str = Field(min_length=1, max_length=160)
    reason: str = "人工修订参考译文"


class TrashDeleteInput(BaseModel):
    delete_attempts: bool = False
    delete_translations: bool = False
    delete_terms: bool = False
    delete_reviews: bool = False


class EmptyTrashInput(BaseModel):
    kinds: list[Literal["material", "translation", "term", "source", "reference", "review"]] = []
    delete_dependencies: bool = False


class IssueOutput(BaseModel):
    severity: Literal["critical", "major", "minor", "uncertain"] = "uncertain"
    category: str = "表达"
    source_quote: str = ""
    target_quote: str = ""
    reason: str = ""
    suggestion: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)
    segment_id: str | None = None
    raw_category: str | None = None
    source_start: int | None = None
    source_end: int | None = None
    target_start: int | None = None
    target_end: int | None = None
    location_status: Literal["located", "partial", "unlocated"] = "unlocated"


class EvaluationOutput(BaseModel):
    total_score: float = Field(ge=0, le=100)
    dimensions: dict[str, float]
    issues: list[IssueOutput] = []
    strengths: list[str] = []
    summary: str = ""


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize()
    stop_event: asyncio.Event | None = None
    worker_task: asyncio.Task[None] | None = None
    if task_mode() == "embedded":
        stop_event = asyncio.Event()
        worker_task = asyncio.create_task(
            run_embedded_task_worker(stop_event),
            name="catti-embedded-task-worker",
        )
        LOGGER.info("Started embedded durable task worker")
    try:
        yield
    finally:
        try:
            if stop_event is not None:
                stop_event.set()
            if worker_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(worker_task), timeout=3)
                except asyncio.TimeoutError:
                    worker_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker_task
        finally:
            close_postgres_connection_pool()


async def run_embedded_task_worker(stop_event: asyncio.Event) -> None:
    """Run the durable queue in a cloud web process when no worker exists.

    ``backend.worker`` owns task leasing and heartbeats.  It creates its own
    event loop for handlers, so run it in a thread instead of nesting an event
    loop inside FastAPI's lifespan loop.  Multiple web instances are safe: the
    database lease still allows exactly one instance to process each task.
    """

    from backend import worker

    worker_id = f"embedded-{socket.gethostname()}-{os.getpid()}"
    poll_seconds = max(0.2, float(os.getenv("CATTI_WORKER_POLL_SECONDS", "1.5")))
    lease_seconds, heartbeat_seconds = worker.worker_timing_from_env()
    while not stop_event.is_set():
        try:
            processed = await asyncio.to_thread(
                worker.run_once,
                worker_id,
                lease_seconds=lease_seconds,
                heartbeat_interval_seconds=heartbeat_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            # A temporary database outage must not take down the API process;
            # the queued task remains durable and will be retried after polling.
            LOGGER.exception("Embedded task worker iteration failed")
            processed = False
        if processed:
            await asyncio.sleep(0)
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_seconds)
        except asyncio.TimeoutError:
            pass


app = FastAPI(
    title="CATTI 日语二笔训练平台 API",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(SETTINGS.allowed_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SESSION_COOKIE = "catti_local_session"
SESSION_DAYS = 30
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def request_id_for(request: Request) -> str:
    return getattr(request.state, "request_id", None) or identifier("request")


def api_error_payload(request: Request, code: str, message: str, field_errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "field_errors": field_errors or [],
        },
        "request_id": request_id_for(request),
    }


@app.exception_handler(HTTPException)
async def structured_http_error(request: Request, error: HTTPException) -> JSONResponse:
    if request.url.path.startswith("/api/v1/"):
        detail = error.detail
        if isinstance(detail, dict):
            code = str(detail.get("code") or "request_failed")
            message = str(detail.get("message") or "请求失败")
        else:
            code = {
                401: "authentication_required",
                403: "permission_denied",
                404: "not_found",
                409: "conflict",
                422: "validation_error",
            }.get(error.status_code, "request_failed")
            message = str(detail)
        return JSONResponse(
            status_code=error.status_code,
            content=api_error_payload(request, code, message),
        )
    return JSONResponse(status_code=error.status_code, content={"detail": error.detail})


@app.exception_handler(RequestValidationError)
async def structured_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    if request.url.path.startswith("/api/v1/"):
        fields = [
            {
                "field": ".".join(str(part) for part in item.get("loc", [])[1:]),
                "message": item.get("msg", "数据格式不正确"),
            }
            for item in error.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=api_error_payload(
                request,
                "validation_error",
                "提交的数据不符合要求",
                fields,
            ),
        )
    return JSONResponse(status_code=422, content={"detail": error.errors()})


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user["id"],
        "username": user.get("username"),
        "display_name": user["display_name"],
        "email": user.get("email"),
        "role": user["role"],
        "status": user.get("status") or ("active" if user.get("is_active") else "suspended"),
        "email_verified": bool(user.get("email_verified", 1)),
        "avatar_key": user.get("avatar_key"),
        "last_login_at": user.get("last_login_at"),
        "created_at": user.get("created_at"),
        "timezone": str(user.get("timezone") or TRAINING_DEFAULT_TIMEZONE),
        "timer_default_seconds": training_default_seconds_for_user(user),
        "timer_default_initialized": bool(user.get("timer_default_initialized_at")),
    }


def create_session(connection: sqlite3.Connection, user_id: str, request: Request | None = None) -> tuple[str, str]:
    session_id = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    created = now()
    user_agent = request.headers.get("user-agent", "")[:300] if request else ""
    client_host = request.client.host if request and request.client else ""
    ip_hash = hashlib.sha256(client_host.encode()).hexdigest() if client_host else None
    connection.execute(
        """INSERT INTO sessions
        (id, user_id, expires_at, created_at, csrf_token, user_agent, ip_hash, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            session_id,
            user_id,
            (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat(),
            created,
            csrf_token,
            user_agent,
            ip_hash,
            created,
        ),
    )
    return session_id, csrf_token


def set_session_cookie(response: Response, session_id: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=SETTINGS.cookie_secure,
    )


def audit_log(
    connection: sqlite3.Connection,
    action: str,
    target_type: str,
    target_id: str,
    reason: str,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> None:
    connection.execute(
        """INSERT INTO audit_logs
        (id, actor_id, action, target_type, target_id, reason, before_json,
         after_json, request_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            identifier("audit"),
            OWNER_ID,
            action,
            target_type,
            target_id,
            reason,
            json.dumps(before, ensure_ascii=False) if before is not None else None,
            json.dumps(after, ensure_ascii=False) if after is not None else None,
            request_id,
            now(),
        ),
    )


def platform_settings(connection: sqlite3.Connection) -> dict[str, bool]:
    saved = row(
        connection,
        "SELECT value_json FROM platform_settings WHERE setting_key = 'general'",
    )
    defaults = {
        "registration_enabled": True,
        "submissions_enabled": True,
        "anonymous_library_enabled": True,
    }
    if not saved:
        return defaults
    try:
        return {**defaults, **json.loads(saved["value_json"])}
    except (TypeError, json.JSONDecodeError):
        return defaults


@lru_cache(maxsize=8)
def cloud_auth_provider(
    supabase_url: str, audience: str, supabase_anon_key: str | None
) -> SupabaseJWTAuthProvider:
    """Keep PyJWKClient's built-in JWKS cache alive for this Python process."""

    return SupabaseJWTAuthProvider(
        supabase_url,
        audience,
        supabase_anon_key=supabase_anon_key,
    )


def authenticate_cloud_bearer(credential: str) -> dict[str, Any] | None:
    if not SETTINGS.supabase_url:
        return None
    with request_performance_stage("auth_ms"):
        return cloud_auth_provider(
            SETTINGS.supabase_url,
            SETTINGS.supabase_jwt_audience,
            SETTINGS.supabase_anon_key,
        ).authenticate(
            credential,
            timing_observer=record_request_timing,
            external_request_observer=record_external_http_request,
        )


def resolve_cloud_user(
    connection: sqlite3.Connection, identity: dict[str, Any]
) -> dict[str, Any] | None:
    subject = str(identity.get("subject") or "").strip()
    email = str(identity.get("email") or "").strip().lower() or None
    if not subject:
        return None
    verified = identity.get("email_verified") is True
    linked = row(
        connection,
        """SELECT users.* FROM user_identities
        JOIN users ON users.id = user_identities.user_id
        WHERE user_identities.provider = 'supabase' AND user_identities.subject = ?""",
        (subject,),
    )
    user = linked or (
        row(connection, "SELECT * FROM users WHERE lower(email) = ?", (email,))
        if verified and email
        else None
    )
    timestamp = now()
    candidate_id: str | None = None
    if not user:
        user_id = identifier("user")
        username = unique_username(
            connection, username_candidate(email, email.split("@", 1)[0] if email else None, user_id)
        )
        email_conflict = (
            row(connection, "SELECT id FROM users WHERE lower(email) = ?", (email,))
            if email
            else None
        )
        stored_email = email if verified or not email_conflict else None
        connection.execute(
            """INSERT INTO users
            (id, display_name, role, created_at, email, password_hash, is_active,
             username, status, email_verified, last_login_at, updated_at)
            VALUES (?, ?, 'learner', ?, ?, NULL, 1, ?, 'active', ?, ?, ?)""",
            (
                user_id,
                email.split("@", 1)[0] if email else username,
                timestamp,
                stored_email,
                username,
                1 if verified else 0,
                timestamp,
                timestamp,
            ),
        )
        candidate_id = user_id
        user = row(connection, "SELECT * FROM users WHERE id = ?", (user_id,))
    if not user or not user.get("is_active") or user.get("status") != "active":
        connection.commit()
        return None
    identity_error: Exception | None = None
    try:
        connection.execute(
            """INSERT INTO user_identities
            (id, user_id, provider, subject, email, created_at, linked_at)
            VALUES (?, ?, 'supabase', ?, ?, ?, ?)
            ON CONFLICT(provider, subject) DO NOTHING""",
            (identifier("identity"), user["id"], subject, email, timestamp, timestamp),
        )
    except (sqlite3.IntegrityError, SQLAlchemyIntegrityError) as error:
        identity_error = error
        connection.rollback()
    user = row(
        connection,
        """SELECT users.* FROM user_identities
        JOIN users ON users.id = user_identities.user_id
        WHERE user_identities.provider = 'supabase'
          AND user_identities.subject = ?""",
        (subject,),
    )
    if not user:
        if identity_error:
            raise identity_error
        raise RuntimeError("Cloud identity insert did not resolve a user")
    if candidate_id and candidate_id != user["id"]:
        connection.execute(
            """DELETE FROM users WHERE id = ? AND password_hash IS NULL
            AND NOT EXISTS (
              SELECT 1 FROM user_identities WHERE user_id = ?
            )""",
            (candidate_id, candidate_id),
        )
    if not user.get("is_active") or user.get("status") != "active":
        connection.commit()
        return None
    connection.execute(
        """UPDATE users SET email = COALESCE(?, email),
        email_verified = CASE WHEN ? = 1 THEN 1 ELSE email_verified END,
        last_login_at = ?, updated_at = ? WHERE id = ?""",
        (
            email if verified else None,
            1 if verified else 0,
            timestamp,
            timestamp,
            user["id"],
        ),
    )
    connection.commit()
    resolved = row(connection, "SELECT * FROM users WHERE id = ?", (user["id"],))
    if resolved:
        resolved["email_verified"] = 1 if verified else 0
    return resolved


def resolve_cloud_request_user(credential: str) -> dict[str, Any] | None:
    identity = authenticate_cloud_bearer(credential)
    if not identity:
        return None
    with request_performance_stage("user_lookup_ms"):
        connection = connect()
        try:
            return resolve_cloud_user(connection, identity)
        finally:
            connection.close()


def resolve_local_request_user(
    session_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    with request_performance_stage("user_lookup_ms"):
        connection = connect()
        try:
            connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now(),))
            active_session = row(
                connection,
                "SELECT * FROM sessions WHERE id = ? AND expires_at > ?",
                (session_id, now()),
            )
            user = None
            if active_session:
                user = row(
                    connection,
                    """SELECT * FROM users WHERE id = ? AND is_active = 1
                    AND COALESCE(status, 'active') = 'active'""",
                    (active_session["user_id"],),
                )
                connection.execute(
                    "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
                    (now(), session_id),
                )
            connection.commit()
            return user, active_session
        finally:
            connection.close()


def local_account_exists() -> bool:
    with request_performance_stage("other_db_ms"):
        connection = connect()
        try:
            return (
                connection.execute(
                    "SELECT COUNT(*) FROM users WHERE password_hash IS NOT NULL AND is_active = 1"
                ).fetchone()[0]
                > 0
            )
        finally:
            connection.close()


@app.middleware("http")
async def bind_local_account(request: Request, call_next: Any) -> Response:
    request.state.request_id = (
        getattr(request.state, "request_id", None)
        or request.headers.get("x-request-id")
        or identifier("request")
    )
    if request.method in UNSAFE_METHODS and re.fullmatch(
        r"/api/admin/(?:sources|materials|references|translations)/[^/]+/(?:approve|publish|unpublish)",
        request.url.path,
    ):
        return JSONResponse(
            status_code=410,
            content={
                "detail": "旧发布接口已停用，请使用 /api/v1/admin/content 并提交操作原因",
                "request_id": request.state.request_id,
            },
        )
    client_host = request.client.host if request.client else "unknown"
    route_group: tuple[str, int, int] | None = None
    if request.url.path == "/api/auth/register":
        route_group = ("register", 12, 600)
    elif request.url.path == "/api/auth/login":
        route_group = ("login", 30, 300)
    elif request.url.path in {"/api/evaluations", "/api/reference-generations"}:
        route_group = ("model", 30, 60)
    elif request.url.path.startswith("/api/v1/admin/") and request.method in UNSAFE_METHODS:
        route_group = ("admin", 120, 60)
    if route_group and not RATE_LIMITER.allow(
        f"{DB_PATH}:{route_group[0]}:{client_host}",
        limit=route_group[1],
        window_seconds=route_group[2],
    ):
        if request.url.path.startswith("/api/v1/"):
            return JSONResponse(
                status_code=429,
                content=api_error_payload(
                    request, "rate_limited", "请求过于频繁，请稍后再试"
                ),
            )
        return JSONResponse(status_code=429, content={"detail": "请求过于频繁，请稍后再试"})
    if request.method == "OPTIONS" or request.url.path.startswith("/api/auth/"):
        return await call_next(request)
    user: dict[str, Any] | None = None
    active_session: dict[str, Any] | None = None
    if SETTINGS.auth_mode == "supabase":
        user = await asyncio.to_thread(
            resolve_cloud_request_user,
            request.headers.get("authorization", ""),
        )
    else:
        session_id = request.cookies.get(SESSION_COOKIE)
    if SETTINGS.auth_mode != "supabase" and session_id:
        user, active_session = await asyncio.to_thread(
            resolve_local_request_user, session_id
        )
    request.state.user = user
    request.state.session = active_session
    if not user:
        is_public_v1 = request.method == "GET" and (
            request.url.path == "/api/v1/session"
            or request.url.path == "/api/v1/auth/config"
            or request.url.path == "/api/v1/health"
            or request.url.path.startswith("/api/v1/public/")
        )
        if is_public_v1:
            token = CURRENT_OWNER_ID.set(None)
            try:
                return await call_next(request)
            finally:
                CURRENT_OWNER_ID.reset(token)
        account_exists = SETTINGS.auth_mode == "supabase" or await asyncio.to_thread(
            local_account_exists
        )
        if account_exists and request.url.path.startswith("/api/"):
            if request.url.path.startswith("/api/v1/"):
                return JSONResponse(
                    status_code=401,
                    content=api_error_payload(request, "authentication_required", "请先登录账号"),
                )
            return JSONResponse(status_code=401, content={"detail": "请先登录本地账号"})
        token = CURRENT_OWNER_ID.set(DEFAULT_OWNER_ID)
    else:
        if (
            request.method in UNSAFE_METHODS
            and not bool(user.get("email_verified", 1))
            and not request.url.path.startswith("/api/v1/me")
        ):
            if request.url.path.startswith("/api/v1/"):
                return JSONResponse(
                    status_code=403,
                    content=api_error_payload(
                        request,
                        "email_verification_required",
                        "请先验证邮箱后再保存训练、上传资料、投稿或调用模型",
                    ),
                )
            return JSONResponse(status_code=403, content={"detail": "请先验证邮箱后再执行此操作"})
        if SETTINGS.auth_mode == "local" and request.method in UNSAFE_METHODS:
            supplied = request.headers.get("x-csrf-token")
            expected = (active_session or {}).get("csrf_token")
            if not expected or not secrets.compare_digest(supplied or "", expected):
                if request.url.path.startswith("/api/v1/"):
                    return JSONResponse(
                        status_code=403,
                        content=api_error_payload(request, "csrf_failed", "安全令牌已失效，请刷新后重试"),
                    )
                return JSONResponse(status_code=403, content={"detail": "安全令牌已失效，请刷新后重试"})
        token = CURRENT_OWNER_ID.set(user["id"])
    try:
        return await call_next(request)
    finally:
        CURRENT_OWNER_ID.reset(token)


@app.middleware("http")
async def measure_web_request(request: Request, call_next: Any) -> Response:
    request_id = request.headers.get("x-request-id") or identifier("request")
    request.state.request_id = request_id
    performance = {
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "sql_query_count": 0,
        "external_http_request_count": 0,
    }
    token = CURRENT_REQUEST_PERFORMANCE.set(performance)
    started_at = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        finished_at = time.perf_counter()
        payload_ready_at = performance.get("payload_ready_at")
        if isinstance(payload_ready_at, float):
            record_request_timing(
                "serialization_ms", (finished_at - payload_ready_at) * 1000
            )
        log_web_request_performance(
            performance,
            status_code=status_code,
            total_ms=(finished_at - started_at) * 1000,
        )
        CURRENT_REQUEST_PERFORMANCE.reset(token)


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict[str, Any]:
    session_id = request.cookies.get(SESSION_COOKIE)
    connection = connect()
    configured = connection.execute("SELECT COUNT(*) FROM users WHERE password_hash IS NOT NULL AND is_active = 1").fetchone()[0] > 0
    session = row(connection, """SELECT sessions.*, users.id AS active_user_id FROM sessions
        JOIN users ON users.id = sessions.user_id
        WHERE sessions.id = ? AND sessions.expires_at > ? AND users.is_active = 1
          AND COALESCE(users.status, 'active') = 'active'
    """, (session_id or "", now())) if session_id else None
    user = row(connection, "SELECT * FROM users WHERE id = ?", (session["user_id"],)) if session else None
    connection.close()
    return {
        "configured": configured,
        "authenticated": bool(user),
        "user": public_user(user) if user else None,
        "csrf_token": session.get("csrf_token") if session else None,
    }


@app.post("/api/auth/register")
def register_local_account(payload: RegisterInput, request: Request, response: Response) -> dict[str, Any]:
    if SETTINGS.auth_mode != "local":
        raise HTTPException(status_code=409, detail="云端模式请使用 Supabase Auth 注册")
    email = payload.email.strip().lower()
    connection = connect()
    lock_user_role_updates(connection)
    configured_accounts = connection.execute(
        "SELECT COUNT(*) FROM users WHERE password_hash IS NOT NULL"
    ).fetchone()[0]
    if configured_accounts and not platform_settings(connection)["registration_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="平台当前已暂停新账号注册")
    existing = row(connection, "SELECT * FROM users WHERE lower(email) = ?", (email,))
    initial = row(connection, "SELECT * FROM users WHERE id = ?", (DEFAULT_OWNER_ID,))
    if existing:
        connection.close()
        raise HTTPException(status_code=409, detail="该邮箱已经注册，请直接登录")
    password_hash = PASSWORDS.hash(payload.password)
    created = now()
    if initial and not initial.get("password_hash"):
        user_id = DEFAULT_OWNER_ID
        username = unique_username(connection, "mpw", user_id)
        connection.execute(
            """UPDATE users SET email = ?, password_hash = ?, display_name = ?, username = ?,
               role = 'owner', status = 'active', email_verified = 1, is_active = 1,
               last_login_at = ?, updated_at = ? WHERE id = ?""",
            (email, password_hash, payload.display_name.strip(), username, created, created, user_id),
        )
    else:
        user_id = identifier("user")
        username = unique_username(connection, username_candidate(email, payload.display_name, user_id))
        connection.execute(
            """INSERT INTO users
            (id, display_name, role, created_at, email, password_hash, is_active,
             username, status, email_verified, last_login_at, updated_at)
            VALUES (?, ?, 'learner', ?, ?, ?, 1, ?, 'active', 1, ?, ?)""",
            (user_id, payload.display_name.strip(), created, email, password_hash, username, created, created),
        )
    seed_prompt_templates(connection)
    session_id, csrf_token = create_session(connection, user_id, request)
    user = row(connection, "SELECT * FROM users WHERE id = ?", (user_id,))
    connection.commit()
    connection.close()
    set_session_cookie(response, session_id)
    return {"user": public_user(user or {}), "csrf_token": csrf_token}


@app.post("/api/auth/login")
def login_local_account(payload: LoginInput, request: Request, response: Response) -> dict[str, Any]:
    if SETTINGS.auth_mode != "local":
        raise HTTPException(status_code=409, detail="云端模式请使用 Supabase Auth 登录")
    connection = connect()
    user = row(connection, "SELECT * FROM users WHERE lower(email) = ? AND is_active = 1", (payload.email.strip().lower(),))
    if not user or not user.get("password_hash"):
        connection.close()
        raise HTTPException(status_code=401, detail="邮箱或密码不正确")
    try:
        PASSWORDS.verify(user["password_hash"], payload.password)
    except VerifyMismatchError as error:
        connection.close()
        raise HTTPException(status_code=401, detail="邮箱或密码不正确") from error
    previous_session_id = request.cookies.get(SESSION_COOKIE)
    if previous_session_id:
        connection.execute("DELETE FROM sessions WHERE id = ?", (previous_session_id,))
    logged_in_at = now()
    connection.execute("UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?", (logged_in_at, logged_in_at, user["id"]))
    session_id, csrf_token = create_session(connection, user["id"], request)
    user = row(connection, "SELECT * FROM users WHERE id = ?", (user["id"],)) or user
    connection.commit()
    connection.close()
    set_session_cookie(response, session_id)
    return {"user": public_user(user), "csrf_token": csrf_token}


@app.post("/api/auth/logout")
def logout_local_account(request: Request, response: Response) -> dict[str, bool]:
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        connection = connect()
        connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        connection.commit()
        connection.close()
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/v1/session")
def v1_session(request: Request) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    session = getattr(request.state, "session", None)
    if not user:
        return {
            "authenticated": False,
            "auth_mode": SETTINGS.auth_mode,
            "user": None,
            "permissions": ["public.read"],
            "csrf_token": None,
            "session": None,
        }
    return {
        "authenticated": True,
        "auth_mode": SETTINGS.auth_mode,
        "user": public_user(user),
        "permissions": permissions_for_role(user["role"]),
        "csrf_token": (session or {}).get("csrf_token"),
        "session": {
            "created_at": (session or {}).get("created_at"),
            "last_seen_at": (session or {}).get("last_seen_at"),
            "expires_at": (session or {}).get("expires_at"),
            "user_agent": (session or {}).get("user_agent"),
        },
    }


@app.get("/api/v1/auth/config")
def v1_auth_config() -> dict[str, Any]:
    return {
        "auth_mode": SETTINGS.auth_mode,
        "supabase_url": SETTINGS.supabase_url if SETTINGS.auth_mode == "supabase" else None,
        "supabase_anon_key": SETTINGS.supabase_anon_key if SETTINGS.auth_mode == "supabase" else None,
    }


@app.get("/api/v1/health")
def health() -> dict[str, Any]:
    connection = connect()
    connection.execute("SELECT 1").fetchone()
    database = getattr(connection, "dialect", "sqlite")
    connection.close()
    return {
        "status": "ok",
        "auth_mode": SETTINGS.auth_mode,
        "database": database,
        "storage": SETTINGS.storage_mode,
        "tasks": task_mode(),
    }


@app.get("/api/v1/tasks/{task_id}")
def get_my_processing_task(task_id: str) -> dict[str, Any]:
    connection = connect()
    task = row(
        connection,
        "SELECT * FROM processing_tasks WHERE id = ? AND owner_id = ?",
        (task_id, OWNER_ID),
    )
    if task:
        task_summary = task_center_item(connection, task)
        task["progress"] = task_summary["progress"]
        task["context"] = task_summary["context"]
    connection.close()
    if not task:
        raise HTTPException(status_code=404, detail="未找到任务")
    try:
        task["result"] = json.loads(task.get("result_json") or "null")
    except (TypeError, json.JSONDecodeError):
        task["result"] = None
    task.pop("payload_json", None)
    task.pop("result_json", None)
    return task


@app.get("/api/v1/task-center")
def list_my_processing_tasks(limit: int = 30) -> dict[str, Any]:
    """List the signed-in user's recent asynchronous work for the task center."""
    connection = connect()
    tasks = rows(
        connection,
        """SELECT * FROM processing_tasks
        WHERE owner_id = ?
        ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1
                             WHEN 'failed' THEN 2 ELSE 3 END,
                 updated_at DESC, created_at DESC
        LIMIT ?""",
        (OWNER_ID, min(max(limit, 1), 100)),
    )
    items = [task_center_item(connection, task) for task in tasks]
    connection.close()
    return {"items": items, "total": len(items)}


@app.post("/api/v1/task-center/{task_id}/retry")
def retry_my_processing_task(task_id: str, request: Request) -> dict[str, Any]:
    """Safely requeue one of the owner's failed, idempotent task kinds."""
    connection = connect()
    task = row(
        connection,
        "SELECT * FROM processing_tasks WHERE id = ? AND owner_id = ?",
        (task_id, OWNER_ID),
    )
    if not task:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到任务")
    if task["kind"] not in TASK_CENTER_RETRY_KINDS:
        connection.close()
        raise HTTPException(status_code=409, detail="该任务类型不能从任务中心重试")
    if task["status"] != "failed":
        connection.close()
        raise HTTPException(status_code=409, detail="只有失败任务可以重试")

    cursor = connection.execute(
        """UPDATE processing_tasks SET status = 'queued', error = NULL,
           attempt_count = 0, locked_by = NULL, lease_token = NULL,
           lease_expires_at = NULL, next_attempt_at = ?, updated_at = ?
           WHERE id = ? AND owner_id = ? AND status = 'failed'""",
        (now(), now(), task_id, OWNER_ID),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        connection.close()
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    audit_log(
        connection,
        "task.retried",
        "processing_task",
        task_id,
        "任务中心重试失败任务",
        before={"status": task["status"], "attempt_count": task["attempt_count"]},
        after={"status": "queued", "attempt_count": 0},
        request_id=request_id_for(request),
    )
    connection.commit()
    updated = row(
        connection,
        "SELECT * FROM processing_tasks WHERE id = ? AND owner_id = ?",
        (task_id, OWNER_ID),
    ) or task
    result = task_center_item(connection, updated)
    connection.close()
    return result


@app.get("/api/v1/me")
def get_my_profile(request: Request) -> dict[str, Any]:
    # The authentication middleware has already read and checked this user in
    # the same request.  Reusing it avoids a second connection and identical
    # SELECT without extending authentication state across requests.
    user = getattr(request.state, "user", None)
    if user is None:
        with request_performance_stage("profile_query_ms"):
            connection = connect()
            try:
                user = current_user(connection)
            finally:
                connection.close()
    if not user:
        raise HTTPException(status_code=404, detail="未找到当前账号")
    result = public_user(user)
    mark_response_payload_ready()
    return result


@app.patch("/api/v1/me")
def update_my_profile(payload: ProfileUpdateInput, request: Request) -> dict[str, Any]:
    connection = connect()
    before = current_user(connection)
    if not before:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到当前账号")
    username = payload.username if payload.username is not None else before.get("username")
    display_name = (
        payload.display_name.strip()
        if payload.display_name is not None
        else str(before.get("display_name") or "")
    )
    if not username:
        username = unique_username(
            connection,
            username_candidate(
                before.get("email"), display_name, str(CURRENT_OWNER_ID.get() or "")
            ),
            str(CURRENT_OWNER_ID.get() or ""),
        )
    existing = row(
        connection,
        "SELECT id FROM users WHERE username = ? AND id != ?",
        (username, OWNER_ID),
    )
    if existing:
        connection.close()
        raise HTTPException(
            status_code=409,
            detail={"code": "username_taken", "message": "该用户名已被使用"},
        )
    timezone_name = (
        validate_training_timezone(payload.timezone)
        if payload.timezone is not None
        else training_timezone_name(before)
    )
    timer_default = training_default_seconds_for_user(before)
    timer_initialized_at = before.get("timer_default_initialized_at")
    updated_at = now()
    if payload.timer_default_seconds is not None:
        timer_default = payload.timer_default_seconds
        timer_initialized_at = updated_at
    elif (
        payload.legacy_timer_default_seconds is not None
        and not timer_initialized_at
    ):
        timer_default = payload.legacy_timer_default_seconds
        timer_initialized_at = updated_at
    connection.execute(
        """UPDATE users SET username = ?, display_name = ?, timezone = ?,
           timer_default_seconds = ?, timer_default_initialized_at = ?,
           updated_at = ? WHERE id = ?""",
        (
            username,
            display_name,
            timezone_name,
            timer_default,
            timer_initialized_at,
            updated_at,
            OWNER_ID,
        ),
    )
    after = current_user(connection)
    audit_log(
        connection,
        "user.profile_updated",
        "user",
        str(CURRENT_OWNER_ID.get() or ""),
        "用户更新账号资料",
        before={
            "username": before.get("username"),
            "display_name": before.get("display_name"),
            "timezone": before.get("timezone"),
            "timer_default_seconds": training_default_seconds_for_user(before),
        },
        after={
            "username": after.get("username"),
            "display_name": after.get("display_name"),
            "timezone": after.get("timezone"),
            "timer_default_seconds": training_default_seconds_for_user(after),
        } if after else None,
        request_id=request_id_for(request),
    )
    connection.commit()
    connection.close()
    return public_user(after or before)


@app.patch("/api/v1/me/training-preferences")
def update_my_training_preferences(
    payload: TrainingPreferencesInput, request: Request
) -> dict[str, Any]:
    """Persist timer defaults without mutating an active timer session."""

    connection = connect()
    try:
        before = current_user(connection)
        if not before:
            raise HTTPException(status_code=404, detail="未找到当前账号")
        timezone_name = (
            validate_training_timezone(payload.timezone)
            if payload.timezone is not None
            else training_timezone_name(before)
        )
        timer_default = training_default_seconds_for_user(before)
        timer_initialized_at = before.get("timer_default_initialized_at")
        updated_at = now()
        if payload.timer_default_seconds is not None:
            timer_default = payload.timer_default_seconds
            timer_initialized_at = updated_at
        elif (
            payload.legacy_timer_default_seconds is not None
            and not timer_initialized_at
        ):
            timer_default = payload.legacy_timer_default_seconds
            timer_initialized_at = updated_at
        connection.execute(
            """UPDATE users SET timezone = ?, timer_default_seconds = ?,
               timer_default_initialized_at = ?, updated_at = ? WHERE id = ?""",
            (
                timezone_name,
                timer_default,
                timer_initialized_at,
                updated_at,
                OWNER_ID,
            ),
        )
        after = current_user(connection) or before
        audit_log(
            connection,
            "user.training_preferences_updated",
            "user",
            str(CURRENT_OWNER_ID.get() or ""),
            "用户更新训练计时偏好",
            before={
                "timezone": before.get("timezone"),
                "timer_default_seconds": training_default_seconds_for_user(before),
            },
            after={
                "timezone": after.get("timezone"),
                "timer_default_seconds": training_default_seconds_for_user(after),
            },
            request_id=request_id_for(request),
        )
        connection.commit()
        return {
            "timezone": training_timezone_name(after),
            "timer_default_seconds": training_default_seconds_for_user(after),
            "timer_default_initialized": bool(
                after.get("timer_default_initialized_at")
            ),
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


TRAINING_DEFAULT_TIMEZONE = "Asia/Shanghai"
TRAINING_DEFAULT_DURATION_SECONDS = 60 * 60
TRAINING_MIN_DURATION_SECONDS = 60
TRAINING_MAX_DURATION_SECONDS = 4 * 60 * 60
TRAINING_HEARTBEAT_SECONDS = 30
TRAINING_LEASE_SECONDS = 90
TRAINING_OPEN_STATUSES = ("running", "paused")


def training_test_delay_seconds(request: Request) -> float:
    """An opt-in local test hook; production never enables it by default."""

    client_host = str(request.client.host if request.client else "")
    if (
        os.getenv("CATTI_ALLOW_TEST_DELAYS", "").strip() != "1"
        or SETTINGS.auth_mode != "local"
        or (
            SETTINGS.database_url
            and not SETTINGS.database_url.startswith("sqlite")
        )
        or client_host not in {"127.0.0.1", "::1", "localhost"}
    ):
        return 0.0
    try:
        value = float(os.getenv("CATTI_TEST_TRAINING_MUTATION_DELAY_SECONDS", "0"))
    except (TypeError, ValueError):
        return 0.0
    return min(5.0, max(0.0, value))


def delay_training_mutation_response_for_test(request: Request) -> None:
    delay_seconds = training_test_delay_seconds(request)
    if delay_seconds:
        time.sleep(delay_seconds)


def training_now() -> datetime:
    """The only clock used to accrue training time; tests may replace it."""

    return datetime.now(timezone.utc)


def training_owner_id() -> str:
    return str(CURRENT_OWNER_ID.get() or "")


def training_utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_training_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def training_default_seconds_for_user(user: dict[str, Any] | None) -> int:
    try:
        value = int((user or {}).get("timer_default_seconds"))
    except (TypeError, ValueError):
        value = TRAINING_DEFAULT_DURATION_SECONDS
    return min(TRAINING_MAX_DURATION_SECONDS, max(TRAINING_MIN_DURATION_SECONDS, value))


def validate_training_timezone(value: str) -> str:
    candidate = str(value or "").strip()
    if not candidate:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_timezone", "message": "时区必须是有效的 IANA 时区名称"},
        )
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError as error:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_timezone", "message": "时区必须是有效的 IANA 时区名称"},
        ) from error
    return candidate


def training_timezone_name(user: dict[str, Any] | None) -> str:
    candidate = str((user or {}).get("timezone") or TRAINING_DEFAULT_TIMEZONE).strip()
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return TRAINING_DEFAULT_TIMEZONE
    return candidate


def training_session_timezone_name(
    session: dict[str, Any], user: dict[str, Any]
) -> str:
    candidate = str(session.get("timezone") or training_timezone_name(user)).strip()
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return training_timezone_name(user)
    return candidate


def training_milliseconds_between(start: datetime, end: datetime) -> int:
    if end <= start:
        return 0
    delta = end - start
    return (
        delta.days * 86_400_000
        + delta.seconds * 1_000
        + delta.microseconds // 1_000
    )


def training_daily_parts(
    start: datetime, end: datetime, timezone_name: str
) -> dict[str, int]:
    """Split a UTC interval into local calendar days using the session snapshot."""

    if end <= start:
        return {}
    zone = ZoneInfo(timezone_name)
    cursor = start
    parts: dict[str, int] = {}
    while cursor < end:
        local_cursor = cursor.astimezone(zone)
        next_local_date = local_cursor.date() + timedelta(days=1)
        next_midnight = datetime(
            next_local_date.year,
            next_local_date.month,
            next_local_date.day,
            tzinfo=zone,
        ).astimezone(timezone.utc)
        segment_end = min(end, next_midnight)
        milliseconds = training_milliseconds_between(cursor, segment_end)
        if milliseconds:
            local_date = local_cursor.date().isoformat()
            parts[local_date] = parts.get(local_date, 0) + milliseconds
        cursor = segment_end
    return parts


def training_settlement(
    session: dict[str, Any], until: datetime, user: dict[str, Any]
) -> dict[str, Any]:
    """Calculate, without writing, the unpersisted running interval."""

    empty = {
        "elapsed_ms": 0,
        "daily_parts": {},
        "settled_at": until,
        "should_pause": False,
    }
    if session.get("status") != "running":
        return empty
    started_at = parse_training_time(session.get("last_resumed_at"))
    lease_expires_at = parse_training_time(session.get("lease_expires_at"))
    duration_ms = max(0, int(session.get("duration_ms") or 0))
    elapsed_ms = max(0, int(session.get("elapsed_ms") or 0))
    if started_at is None or lease_expires_at is None:
        return {**empty, "should_pause": True}
    if elapsed_ms >= duration_ms:
        return {**empty, "settled_at": started_at, "should_pause": True}
    if until < started_at:
        return empty
    duration_expires_at = started_at + timedelta(
        milliseconds=duration_ms - elapsed_ms
    )
    settled_at = min(until, lease_expires_at, duration_expires_at)
    interval_ms = training_milliseconds_between(started_at, settled_at)
    return {
        "elapsed_ms": interval_ms,
        "daily_parts": training_daily_parts(
            started_at,
            settled_at,
            training_session_timezone_name(session, user),
        ),
        "settled_at": settled_at,
        "should_pause": until >= min(lease_expires_at, duration_expires_at),
    }


def record_training_daily_parts(
    connection: Any,
    owner_id: str,
    parts: dict[str, int],
    updated_at: datetime,
) -> None:
    timestamp = training_utc_text(updated_at)
    for local_date, elapsed_ms in parts.items():
        if elapsed_ms <= 0:
            continue
        connection.execute(
            """INSERT INTO training_daily_summaries
            (owner_id, local_date, elapsed_ms, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(owner_id, local_date) DO UPDATE SET
              elapsed_ms = training_daily_summaries.elapsed_ms + excluded.elapsed_ms,
              updated_at = excluded.updated_at""",
            (owner_id, local_date, elapsed_ms, timestamp),
        )


def training_open_session(connection: Any) -> dict[str, Any] | None:
    return row(
        connection,
        """SELECT * FROM training_sessions
        WHERE owner_id = ? AND status IN ('running', 'paused')
        ORDER BY updated_at DESC, created_at DESC LIMIT 1""",
        (training_owner_id(),),
    )


def training_session_for_owner(
    connection: Any, session_id: str
) -> dict[str, Any] | None:
    return row(
        connection,
        "SELECT * FROM training_sessions WHERE id = ? AND owner_id = ?",
        (session_id, training_owner_id()),
    )


def lock_training_owner(connection: Any) -> dict[str, Any]:
    """Serialize a user's timer writes on both SQLite and PostgreSQL."""

    if getattr(connection, "dialect", "sqlite") == "postgresql":
        user = row(
            connection,
            "SELECT * FROM users WHERE id = ? FOR UPDATE",
            (OWNER_ID,),
        )
    else:
        connection.execute("BEGIN IMMEDIATE")
        user = current_user(connection)
    if not user:
        raise HTTPException(status_code=404, detail="未找到当前账号")
    return user


def raise_training_conflict(message: str = "训练计时状态已变化，请刷新后重试") -> None:
    raise HTTPException(
        status_code=409,
        detail={"code": "training_state_conflict", "message": message},
    )


def require_open_training_session(
    connection: Any, session_id: str
) -> dict[str, Any]:
    session = training_session_for_owner(connection, session_id)
    if not session or session.get("status") not in TRAINING_OPEN_STATUSES:
        raise_training_conflict("训练会话已结束或在其他页面发生变化，请刷新后重试")
    return session


def assert_training_version(session: dict[str, Any], expected_version: int) -> None:
    if int(session.get("version") or 0) != expected_version:
        raise_training_conflict()


def pause_training_at_boundary(
    connection: Any,
    user: dict[str, Any],
    session: dict[str, Any],
    current: datetime,
) -> dict[str, Any]:
    """Persist a lease/duration cutoff exactly once and leave a paused session."""

    settlement = training_settlement(session, current, user)
    if not settlement["should_pause"]:
        return session
    owner_id = training_owner_id()
    record_training_daily_parts(
        connection, owner_id, settlement["daily_parts"], current
    )
    elapsed_ms = int(session.get("elapsed_ms") or 0) + int(
        settlement["elapsed_ms"]
    )
    cursor = connection.execute(
        """UPDATE training_sessions
        SET status = 'paused', elapsed_ms = ?, last_resumed_at = NULL,
            lease_expires_at = NULL, paused_at = ?, version = ?, updated_at = ?
        WHERE id = ? AND owner_id = ? AND version = ? AND status = 'running'""",
        (
            elapsed_ms,
            training_utc_text(settlement["settled_at"]),
            int(session.get("version") or 0) + 1,
            training_utc_text(current),
            session["id"],
            owner_id,
            session["version"],
        ),
    )
    if cursor.rowcount != 1:
        raise_training_conflict()
    return training_session_for_owner(connection, session["id"]) or session


def training_state_payload(
    connection: Any,
    user: dict[str, Any],
    session: dict[str, Any] | None,
    current: datetime,
) -> dict[str, Any]:
    user_timezone = training_timezone_name(user)
    today_date = current.astimezone(ZoneInfo(user_timezone)).date().isoformat()
    summary = row(
        connection,
        """SELECT elapsed_ms FROM training_daily_summaries
        WHERE owner_id = ? AND local_date = ?""",
        (training_owner_id(), today_date),
    )
    virtual = (
        training_settlement(session, current, user)
        if session and session.get("status") == "running"
        else {"elapsed_ms": 0, "daily_parts": {}, "should_pause": False}
    )
    today_elapsed_ms = int((summary or {}).get("elapsed_ms") or 0) + int(
        virtual["daily_parts"].get(today_date, 0)
    )
    if session is None:
        duration_ms = training_default_seconds_for_user(user) * 1_000
        timer = {
            "id": None,
            "session_id": None,
            "client_session_id": None,
            "status": "idle",
            "version": 0,
            "timezone": user_timezone,
            "duration_seconds": duration_ms // 1_000,
            "elapsed_ms": 0,
            "elapsed_seconds": 0,
            "remaining_ms": duration_ms,
            "remaining_seconds": duration_ms // 1_000,
            "last_heartbeat_at": None,
            "lease_expires_at": None,
            "updated_at": None,
        }
    else:
        duration_ms = max(0, int(session.get("duration_ms") or 0))
        elapsed_ms = min(
            duration_ms,
            max(0, int(session.get("elapsed_ms") or 0))
            + int(virtual["elapsed_ms"]),
        )
        remaining_ms = max(0, duration_ms - elapsed_ms)
        timer = {
            "id": session["id"],
            "session_id": session["id"],
            "client_session_id": session.get("client_session_id"),
            "status": "paused" if virtual.get("should_pause") else session["status"],
            "version": int(session.get("version") or 0),
            "timezone": training_session_timezone_name(session, user),
            "duration_seconds": duration_ms // 1_000,
            "elapsed_ms": elapsed_ms,
            "elapsed_seconds": elapsed_ms // 1_000,
            "remaining_ms": remaining_ms,
            "remaining_seconds": (remaining_ms + 999) // 1_000,
            "last_heartbeat_at": session.get("last_heartbeat_at"),
            "lease_expires_at": session.get("lease_expires_at"),
            "updated_at": session.get("updated_at"),
        }
    return {
        "server_now": training_utc_text(current),
        "timezone": user_timezone,
        "default_duration_seconds": training_default_seconds_for_user(user),
        "heartbeat_interval_seconds": TRAINING_HEARTBEAT_SECONDS,
        "lease_seconds": TRAINING_LEASE_SECONDS,
        "timer": timer,
        # Keep the compact fields at the top level for the global shell.  The
        # nested object remains useful to callers that need millisecond totals.
        "local_date": today_date,
        "today_training_ms": today_elapsed_ms,
        "today_training_seconds": today_elapsed_ms // 1_000,
        "today": {
            "local_date": today_date,
            "elapsed_ms": today_elapsed_ms,
            "elapsed_seconds": today_elapsed_ms // 1_000,
        },
    }


def training_mutation_payload(
    operation: str, state: dict[str, Any], effective_at: datetime, **extra: Any
) -> dict[str, Any]:
    """Attach the server's operation boundary to a mutation response."""

    return {
        "operation": operation,
        "effective_at_utc": training_utc_text(effective_at),
        **extra,
        **state,
    }


def locked_training_state() -> dict[str, Any]:
    connection = connect()
    try:
        user = lock_training_owner(connection)
        session = training_open_session(connection)
        current = training_now()
        if session and session.get("status") == "running":
            session = pause_training_at_boundary(connection, user, session, current)
        state = training_state_payload(connection, user, session, current)
        connection.commit()
        return state
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.get("/api/v1/training/state")
def get_training_state() -> dict[str, Any]:
    return locked_training_state()


@app.post("/api/v1/training/sessions")
def start_training_session(
    payload: TrainingSessionStartInput, request: Request
) -> dict[str, Any]:
    # Capture this before connection acquisition/owner locking, so a slow
    # request cannot silently credit time that elapsed only while waiting.
    effective_at = training_now()
    connection = connect()
    try:
        user = lock_training_owner(connection)
        current = effective_at
        existing = row(
            connection,
            """SELECT * FROM training_sessions
            WHERE owner_id = ? AND client_session_id = ?""",
            (training_owner_id(), payload.client_session_id),
        )
        if existing:
            open_session = training_open_session(connection)
            if open_session and open_session.get("status") == "running":
                open_session = pause_training_at_boundary(
                    connection, user, open_session, current
                )
            state = training_state_payload(connection, user, open_session, current)
            connection.commit()
            delay_training_mutation_response_for_test(request)
            return training_mutation_payload(
                "started",
                state,
                effective_at,
                created=False,
                idempotent=True,
                idempotent_session_id=existing["id"],
            )
        open_session = training_open_session(connection)
        if open_session and open_session.get("status") == "running":
            open_session = pause_training_at_boundary(
                connection, user, open_session, current
            )
        if open_session:
            state = training_state_payload(connection, user, open_session, current)
            connection.commit()
            delay_training_mutation_response_for_test(request)
            return training_mutation_payload(
                "started",
                state,
                effective_at,
                created=False,
                idempotent=False,
                reused_open_session=True,
            )
        session_id = identifier("training")
        timestamp = training_utc_text(current)
        session_timezone = training_timezone_name(user)
        connection.execute(
            """INSERT INTO training_sessions
            (id, owner_id, client_session_id, status, timezone, duration_ms,
             elapsed_ms, last_resumed_at, last_heartbeat_at, lease_expires_at,
             paused_at, completed_at, version, created_at, updated_at)
            VALUES (?, ?, ?, 'running', ?, ?, 0, ?, ?, ?, NULL, NULL, 1, ?, ?)""",
            (
                session_id,
                training_owner_id(),
                payload.client_session_id,
                session_timezone,
                (
                    payload.duration_seconds
                    if payload.duration_seconds is not None
                    else training_default_seconds_for_user(user)
                )
                * 1_000,
                timestamp,
                timestamp,
                training_utc_text(
                    current + timedelta(seconds=TRAINING_LEASE_SECONDS)
                ),
                timestamp,
                timestamp,
            ),
        )
        session = training_session_for_owner(connection, session_id)
        state = training_state_payload(connection, user, session, current)
        connection.commit()
        delay_training_mutation_response_for_test(request)
        return training_mutation_payload(
            "started", state, effective_at, created=True, idempotent=False
        )
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/v1/training/sessions/{session_id}/pause")
def pause_training_session(
    session_id: str, payload: TrainingExpectedVersionInput, request: Request
) -> dict[str, Any]:
    effective_at = training_now()
    connection = connect()
    try:
        user = lock_training_owner(connection)
        session = require_open_training_session(connection, session_id)
        current = effective_at
        assert_training_version(session, payload.expected_version)
        if session and session.get("status") == "running":
            session = pause_training_at_boundary(connection, user, session, current)
        if session.get("status") == "running":
            settlement = training_settlement(session, current, user)
            record_training_daily_parts(
                connection, training_owner_id(), settlement["daily_parts"], current
            )
            elapsed_ms = int(session.get("elapsed_ms") or 0) + int(
                settlement["elapsed_ms"]
            )
            cursor = connection.execute(
                """UPDATE training_sessions
                SET status = 'paused', elapsed_ms = ?, last_resumed_at = NULL,
                    lease_expires_at = NULL, paused_at = ?, version = ?, updated_at = ?
                WHERE id = ? AND owner_id = ? AND version = ?""",
                (
                    elapsed_ms,
                    training_utc_text(current),
                    int(session["version"]) + 1,
                    training_utc_text(current),
                    session_id,
                    training_owner_id(),
                    session["version"],
                ),
            )
            if cursor.rowcount != 1:
                raise_training_conflict()
            session = require_open_training_session(connection, session_id)
        state = training_state_payload(connection, user, session, current)
        connection.commit()
        delay_training_mutation_response_for_test(request)
        return training_mutation_payload("paused", state, effective_at)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/v1/training/sessions/{session_id}/resume")
def resume_training_session(
    session_id: str, payload: TrainingExpectedVersionInput, request: Request
) -> dict[str, Any]:
    effective_at = training_now()
    connection = connect()
    try:
        user = lock_training_owner(connection)
        session = require_open_training_session(connection, session_id)
        current = effective_at
        assert_training_version(session, payload.expected_version)
        if session.get("status") == "running":
            session = pause_training_at_boundary(connection, user, session, current)
        if session.get("status") == "paused":
            cursor = connection.execute(
                """UPDATE training_sessions
                SET status = 'running', last_resumed_at = ?,
                    last_heartbeat_at = ?, lease_expires_at = ?, paused_at = NULL,
                    version = ?, updated_at = ?
                WHERE id = ? AND owner_id = ? AND version = ? AND status = 'paused'""",
                (
                    training_utc_text(current),
                    training_utc_text(current),
                    training_utc_text(
                        current + timedelta(seconds=TRAINING_LEASE_SECONDS)
                    ),
                    int(session["version"]) + 1,
                    training_utc_text(current),
                    session_id,
                    training_owner_id(),
                    session["version"],
                ),
            )
            if cursor.rowcount != 1:
                raise_training_conflict()
            session = require_open_training_session(connection, session_id)
        state = training_state_payload(connection, user, session, current)
        connection.commit()
        delay_training_mutation_response_for_test(request)
        return training_mutation_payload("resumed", state, effective_at)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/v1/training/sessions/{session_id}/reset")
def reset_training_session(
    session_id: str, payload: TrainingExpectedVersionInput, request: Request
) -> dict[str, Any]:
    """End one timer after accounting time; a later start uses the new default."""

    effective_at = training_now()
    connection = connect()
    try:
        user = lock_training_owner(connection)
        session = require_open_training_session(connection, session_id)
        current = effective_at
        assert_training_version(session, payload.expected_version)
        if session.get("status") == "running":
            session = pause_training_at_boundary(connection, user, session, current)
        elapsed_ms = int(session.get("elapsed_ms") or 0)
        if session.get("status") == "running":
            settlement = training_settlement(session, current, user)
            record_training_daily_parts(
                connection, training_owner_id(), settlement["daily_parts"], current
            )
            elapsed_ms += int(settlement["elapsed_ms"])
        cursor = connection.execute(
            """UPDATE training_sessions
            SET status = 'completed', elapsed_ms = ?, last_resumed_at = NULL,
                lease_expires_at = NULL, completed_at = ?, version = ?, updated_at = ?
            WHERE id = ? AND owner_id = ? AND version = ?
              AND status IN ('running', 'paused')""",
            (
                elapsed_ms,
                training_utc_text(current),
                int(session["version"]) + 1,
                training_utc_text(current),
                session_id,
                training_owner_id(),
                session["version"],
            ),
        )
        if cursor.rowcount != 1:
            raise_training_conflict()
        state = training_state_payload(connection, user, None, current)
        connection.commit()
        delay_training_mutation_response_for_test(request)
        return training_mutation_payload("reset", state, effective_at)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/v1/training/state/sync")
def sync_training_state(payload: TrainingStateSyncInput) -> dict[str, Any]:
    """Return state for idle/paused timers and renew a running timer's lease.

    A heartbeat deliberately needs no elapsed timestamp or optimistic version:
    it is safe under the per-owner lock and lets a freshly reloaded page adopt
    the account's one active timer.  Explicit user actions remain versioned.
    """

    connection = connect()
    try:
        user = lock_training_owner(connection)
        current = training_now()
        if payload.session_id is not None:
            session = require_open_training_session(connection, payload.session_id)
        else:
            session = training_open_session(connection)
        if (
            session is not None
            and payload.expected_version is not None
        ):
            assert_training_version(session, payload.expected_version)
        if session and session.get("status") == "running":
            session = pause_training_at_boundary(connection, user, session, current)
        if session and session.get("status") == "running":
            settlement = training_settlement(session, current, user)
            record_training_daily_parts(
                connection, training_owner_id(), settlement["daily_parts"], current
            )
            elapsed_ms = int(session.get("elapsed_ms") or 0) + int(
                settlement["elapsed_ms"]
            )
            cursor = connection.execute(
                """UPDATE training_sessions
                SET elapsed_ms = ?, last_resumed_at = ?, last_heartbeat_at = ?,
                    lease_expires_at = ?, version = ?, updated_at = ?
                WHERE id = ? AND owner_id = ? AND version = ? AND status = 'running'""",
                (
                    elapsed_ms,
                    training_utc_text(current),
                    training_utc_text(current),
                    training_utc_text(
                        current + timedelta(seconds=TRAINING_LEASE_SECONDS)
                    ),
                    int(session["version"]) + 1,
                    training_utc_text(current),
                    session["id"],
                    training_owner_id(),
                    session["version"],
                ),
            )
            if cursor.rowcount != 1:
                raise_training_conflict()
            session = training_session_for_owner(connection, session["id"])
        state = training_state_payload(connection, user, session, current)
        connection.commit()
        return {"operation": "synced", **state}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/v1/me/avatar")
async def upload_my_avatar(request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=422, detail="头像仅支持 PNG、JPEG 或 WebP")
    content = await file.read()
    if not content or len(content) > AVATAR_MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=422, detail="头像文件不得超过 10 MB")
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[file.content_type]
    key = f"avatars/{str(CURRENT_OWNER_ID.get() or '')}-{hashlib.sha256(content).hexdigest()[:16]}{extension}"
    with managed_storage_provider() as storage:
        storage.put(key, content, file.content_type)
        connection = connect()
        try:
            user = current_user(connection)
            old_key = user.get("avatar_key") if user else None
            connection.execute("UPDATE users SET avatar_key = ?, updated_at = ? WHERE id = ?", (key, now(), OWNER_ID))
            audit_log(connection, "user.avatar_updated", "user", str(CURRENT_OWNER_ID.get() or ""), "用户更新头像", request_id=request_id_for(request))
            connection.commit()
        finally:
            connection.close()
        if old_key and old_key != key:
            storage.delete(old_key)
    return {"avatar_key": key, "avatar_url": f"/api/v1/me/avatar"}


@app.get("/api/v1/me/avatar")
def get_my_avatar() -> Response:
    connection = connect()
    user = current_user(connection)
    connection.close()
    key = user.get("avatar_key") if user else None
    with managed_storage_provider() as provider:
        content = provider.get(key) if key else None
    if content is None:
        raise HTTPException(status_code=404, detail="未设置头像")
    suffix = Path(key).suffix.lower()
    media_type = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix, "application/octet-stream")
    return Response(content=content, media_type=media_type)


@app.delete("/api/v1/me/avatar")
def delete_my_avatar(request: Request) -> dict[str, bool]:
    connection = connect()
    user = current_user(connection)
    key = user.get("avatar_key") if user else None
    connection.execute("UPDATE users SET avatar_key = NULL, updated_at = ? WHERE id = ?", (now(), OWNER_ID))
    audit_log(connection, "user.avatar_removed", "user", str(CURRENT_OWNER_ID.get() or ""), "用户删除头像", request_id=request_id_for(request))
    connection.commit()
    connection.close()
    if key:
        with managed_storage_provider() as provider:
            provider.delete(key)
    return {"ok": True}


@app.post("/api/v1/me/sign-out-all")
def sign_out_all(request: Request, response: Response) -> dict[str, bool]:
    connection = connect()
    connection.execute("DELETE FROM sessions WHERE user_id = ?", (OWNER_ID,))
    audit_log(connection, "user.sessions_revoked", "user", str(CURRENT_OWNER_ID.get() or ""), "用户退出全部设备", request_id=request_id_for(request))
    connection.commit()
    connection.close()
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/v1/me/sessions")
def list_my_sessions(request: Request) -> dict[str, Any]:
    if SETTINGS.auth_mode != "local":
        return {"items": [], "managed_by": "supabase"}
    current_session_id = request.cookies.get(SESSION_COOKIE)
    connection = connect()
    items = rows(
        connection,
        """SELECT id, created_at, last_seen_at, expires_at, user_agent
        FROM sessions WHERE user_id = ? AND expires_at > ? ORDER BY last_seen_at DESC""",
        (OWNER_ID, now()),
    )
    connection.close()
    for item in items:
        item["current"] = item["id"] == current_session_id
    return {"items": items, "managed_by": "local"}


@app.delete("/api/v1/me/sessions/{session_id}")
def revoke_my_session(session_id: str, request: Request, response: Response) -> dict[str, bool]:
    if SETTINGS.auth_mode != "local":
        raise HTTPException(status_code=409, detail="云端会话请通过 Supabase Auth 管理")
    connection = connect()
    cursor = connection.execute(
        "DELETE FROM sessions WHERE id = ? AND user_id = ?", (session_id, OWNER_ID)
    )
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到该会话")
    audit_log(
        connection,
        "user.session_revoked",
        "session",
        session_id,
        "用户撤销指定设备会话",
        request_id=request_id_for(request),
    )
    connection.commit()
    connection.close()
    if request.cookies.get(SESSION_COOKIE) == session_id:
        response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.post("/api/v1/me/password")
def change_my_password(payload: PasswordUpdateInput, request: Request) -> dict[str, bool]:
    if SETTINGS.auth_mode != "local":
        raise HTTPException(status_code=409, detail="云端密码请通过 Supabase 验证邮件重置")
    connection = connect()
    user = current_user(connection)
    if not user or not user.get("password_hash"):
        connection.close()
        raise HTTPException(status_code=404, detail="当前账号没有本地密码")
    try:
        PASSWORDS.verify(user["password_hash"], payload.current_password)
    except VerifyMismatchError as error:
        connection.close()
        raise HTTPException(status_code=403, detail="当前密码不正确") from error
    connection.execute(
        "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
        (PASSWORDS.hash(payload.new_password), now(), OWNER_ID),
    )
    current_session_id = request.cookies.get(SESSION_COOKIE)
    connection.execute(
        "DELETE FROM sessions WHERE user_id = ? AND id != ?",
        (OWNER_ID, current_session_id or ""),
    )
    audit_log(
        connection,
        "user.password_changed",
        "user",
        str(CURRENT_OWNER_ID.get() or ""),
        "用户修改本地密码并撤销其他会话",
        request_id=request_id_for(request),
    )
    connection.commit()
    connection.close()
    return {"ok": True}


def require_admin() -> None:
    connection = connect()
    user = row(connection, "SELECT role, is_active FROM users WHERE id = ?", (OWNER_ID,))
    connection.close()
    if not user or not user["is_active"] or user["role"] not in {"admin", "owner"}:
        raise HTTPException(status_code=403, detail="需要管理员权限")


def current_user(connection: sqlite3.Connection) -> dict[str, Any] | None:
    return row(connection, "SELECT * FROM users WHERE id = ?", (OWNER_ID,))


def require_permission(permission: str) -> dict[str, Any]:
    with request_performance_stage("admin_or_permission_ms"):
        connection = connect()
        try:
            user = current_user(connection)
        finally:
            connection.close()
    if not user or not user.get("is_active") or user.get("status") != "active":
        raise HTTPException(status_code=403, detail="账号当前不可用")
    if not has_permission(user["role"], permission):
        raise HTTPException(status_code=403, detail="当前账号没有执行此操作的权限")
    return user


def prompt_for_operation(
    connection: sqlite3.Connection,
    purpose: str,
    language_pair: str,
    prompt_id: str | None = None,
) -> dict[str, Any] | None:
    if prompt_id:
        return row(connection, """
            SELECT * FROM prompt_templates
            WHERE id = ? AND purpose = ? AND language_pair IN (?, 'any')
              AND ((scope = 'official' AND status = 'current') OR owner_id = ?)
        """, (prompt_id, purpose, language_pair, OWNER_ID))
    custom = row(connection, """
        SELECT * FROM prompt_templates
        WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair IN (?, 'any') AND is_default = 1
        ORDER BY CASE WHEN language_pair = ? THEN 0 ELSE 1 END, updated_at DESC LIMIT 1
    """, (OWNER_ID, purpose, language_pair, language_pair))
    if custom:
        return custom
    return row(connection, """
        SELECT * FROM prompt_templates
        WHERE scope = 'official' AND status = 'current' AND purpose = ? AND language_pair IN (?, 'any')
        ORDER BY CASE WHEN language_pair = ? THEN 0 ELSE 1 END, updated_at DESC LIMIT 1
    """, (purpose, language_pair, language_pair))


def can_read_material(material: dict[str, Any]) -> bool:
    is_public_snapshot = bool(material.get("is_public_snapshot"))
    return (
        material.get("owner_id") == str(CURRENT_OWNER_ID.get())
        and not is_public_snapshot
    ) or (
        is_public_snapshot
        and material.get("visibility") == "public"
        and material.get("status") == "published"
    )


def accessible_material(connection: sqlite3.Connection, material_id: str) -> dict[str, Any] | None:
    material = row(
        connection,
        "SELECT * FROM materials WHERE id = ? AND status NOT IN ('archived', 'deleted')",
        (material_id,),
    )
    return material if material and can_read_material(material) else None


def term_payload(term: dict[str, Any]) -> dict[str, Any]:
    value = term.get("issue_json")
    if isinstance(value, str):
        try:
            term["issue_json"] = json.loads(value)
        except json.JSONDecodeError:
            term["issue_json"] = None
    return term


def align_reference_segments(connection: sqlite3.Connection, revision_id: str, text: str) -> list[dict[str, Any]]:
    sources = rows(connection, "SELECT id, sort_order FROM segments WHERE revision_id = ? ORDER BY sort_order", (revision_id,))
    translated = split_into_segments(text, "paragraph")
    aligned = len(sources) == len(translated)
    return [
        {
            "sort_order": index + 1,
            "source_segment_id": sources[index]["id"] if aligned else None,
            "text": paragraph,
            "alignment_status": "aligned" if aligned else "unmatched",
        }
        for index, paragraph in enumerate(translated)
    ]


def reference_payload(connection: sqlite3.Connection, reference: dict[str, Any]) -> dict[str, Any]:
    current = None
    if reference.get("current_reference_revision_id"):
        current = row(connection, "SELECT * FROM reference_translation_revisions WHERE id = ?", (reference["current_reference_revision_id"],))
    if not current:
        current = row(connection, "SELECT * FROM reference_translation_revisions WHERE reference_id = ? ORDER BY version DESC LIMIT 1", (reference["id"],))
    if current:
        reference["text"] = current["text"]
        reference["version"] = current["version"]
        segments = json.loads(current.get("segments_json") or "[]")
        if not segments:
            segments = align_reference_segments(connection, reference.get("revision_id") or "", current["text"])
        reference["segments"] = segments
    else:
        reference["version"] = 1
        reference["segments"] = align_reference_segments(connection, reference.get("revision_id") or "", reference.get("text") or "")
    reference["version_count"] = connection.execute("SELECT COUNT(*) FROM reference_translation_revisions WHERE reference_id = ?", (reference["id"],)).fetchone()[0]
    return reference


def material_payload(connection: sqlite3.Connection, material: dict[str, Any]) -> dict[str, Any]:
    revision = row(connection, "SELECT * FROM material_revisions WHERE id = ?", (material["current_revision_id"],))
    is_public_snapshot = bool(material.get("is_public_snapshot"))
    is_owner = (
        material.get("owner_id") == str(CURRENT_OWNER_ID.get())
        and not is_public_snapshot
    )
    if is_owner:
        references = rows(connection, "SELECT * FROM reference_translations WHERE material_id = ? AND archived = 0 AND (revision_id = ? OR revision_id IS NULL) ORDER BY created_at", (material["id"], material["current_revision_id"]))
    else:
        references = rows(connection, """SELECT * FROM reference_translations
            WHERE material_id = ? AND archived = 0 AND revision_id = ? AND verification_status = 'verified'
              AND visibility = 'public' AND status = 'published' ORDER BY created_at""", (material["id"], material["current_revision_id"]))
    source = row(connection, "SELECT name FROM sources WHERE id = ?", (material.get("source_id"),)) if material.get("source_id") else None
    material["current_text"] = revision["text"] if revision else ""
    material["revision"] = revision
    material["references"] = [reference_payload(connection, item) for item in references]
    material["is_public_snapshot"] = is_public_snapshot
    material["is_owner"] = is_owner
    material["can_edit"] = is_owner
    material["ai_references"] = rows(connection, """
        SELECT reference_generation_results.*, reference_generation_runs.input_mode
        FROM reference_generation_results JOIN reference_generation_runs ON reference_generation_runs.id = reference_generation_results.run_id
        WHERE reference_generation_runs.material_id = ? AND reference_generation_runs.owner_id = ? AND reference_generation_results.status = 'completed'
        ORDER BY reference_generation_results.created_at DESC
    """, (material["id"], OWNER_ID))
    material["source_name"] = source["name"] if source else None
    material["segments"] = rows(connection, "SELECT id, sort_order, text, unit FROM segments WHERE revision_id = ? ORDER BY sort_order", (material["current_revision_id"],))
    material["segment_count"] = len(material["segments"])
    material["reference_count"] = len(material["references"])
    material["detail_loaded"] = True
    latest_draft = row(connection, "SELECT id, status, extraction_mode, quality_score, note, created_at FROM extraction_drafts WHERE material_id = ? AND applied_revision_id IS NULL ORDER BY created_at DESC LIMIT 1", (material["id"],))
    material["pending_extraction"] = latest_draft
    return material


def bootstrap_material_payloads(
    connection: sqlite3.Connection, material_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build bootstrap's full material shape with fixed-size preloads.

    Detail endpoints continue to use ``material_payload``.  This helper is
    deliberately scoped to the all-material bootstrap list, where invoking
    that detail helper once per item caused N+1 query growth.
    """

    if not material_rows:
        return []
    materials = [dict(item) for item in material_rows]
    material_ids = [str(item["id"]) for item in materials]
    revision_ids = [
        str(item["current_revision_id"])
        for item in materials
        if item.get("current_revision_id")
    ]
    source_ids = [str(item["source_id"]) for item in materials if item.get("source_id")]

    def placeholders(values: list[str]) -> str:
        return ", ".join("?" for _ in values)

    revisions_by_id = {
        str(item["id"]): item
        for item in rows(
            connection,
            f"SELECT * FROM material_revisions WHERE id IN ({placeholders(revision_ids)})",
            tuple(revision_ids),
        )
    } if revision_ids else {}
    source_names = {
        str(item["id"]): item["name"]
        for item in rows(
            connection,
            f"SELECT id, name FROM sources WHERE id IN ({placeholders(source_ids)})",
            tuple(source_ids),
        )
    } if source_ids else {}

    segment_rows = rows(
        connection,
        f"""SELECT id, revision_id, sort_order, text, unit FROM segments
        WHERE revision_id IN ({placeholders(revision_ids)})
        ORDER BY revision_id, sort_order""",
        tuple(revision_ids),
    ) if revision_ids else []
    segments_by_revision: dict[str, list[dict[str, Any]]] = {}
    for segment in segment_rows:
        revision_id = str(segment["revision_id"])
        segments_by_revision.setdefault(revision_id, []).append(
            {
                "id": segment["id"],
                "sort_order": segment["sort_order"],
                "text": segment["text"],
                "unit": segment["unit"],
            }
        )

    material_by_id = {str(item["id"]): item for item in materials}
    references_by_material: dict[str, list[dict[str, Any]]] = {
        material_id: [] for material_id in material_ids
    }
    current_owner_id = str(CURRENT_OWNER_ID.get())
    all_references = rows(
        connection,
        f"""SELECT * FROM reference_translations
        WHERE material_id IN ({placeholders(material_ids)}) AND archived = 0
        ORDER BY created_at""",
        tuple(material_ids),
    )
    for reference in all_references:
        material = material_by_id[str(reference["material_id"])]
        is_owner = (
            material.get("owner_id") == current_owner_id
            and not bool(material.get("is_public_snapshot"))
        )
        current_revision_id = material.get("current_revision_id")
        if is_owner:
            include = reference.get("revision_id") in {current_revision_id, None}
        else:
            include = (
                reference.get("revision_id") == current_revision_id
                and reference.get("verification_status") == "verified"
                and reference.get("visibility") == "public"
                and reference.get("status") == "published"
            )
        if include:
            references_by_material[str(reference["material_id"])].append(reference)

    reference_ids = [
        str(reference["id"])
        for references in references_by_material.values()
        for reference in references
    ]
    reference_revisions = rows(
        connection,
        f"""SELECT * FROM reference_translation_revisions
        WHERE reference_id IN ({placeholders(reference_ids)})
        ORDER BY reference_id, version DESC""",
        tuple(reference_ids),
    ) if reference_ids else []
    reference_revisions_by_id = {
        str(item["id"]): item for item in reference_revisions
    }
    latest_reference_revision: dict[str, dict[str, Any]] = {}
    reference_version_counts: dict[str, int] = {reference_id: 0 for reference_id in reference_ids}
    for revision in reference_revisions:
        reference_id = str(revision["reference_id"])
        latest_reference_revision.setdefault(reference_id, revision)
        reference_version_counts[reference_id] += 1

    def payload_reference(reference: dict[str, Any]) -> dict[str, Any]:
        result = dict(reference)
        current = reference_revisions_by_id.get(
            str(result.get("current_reference_revision_id") or "")
        ) or latest_reference_revision.get(str(result["id"]))
        if current:
            result["text"] = current["text"]
            result["version"] = current["version"]
            segments = json.loads(current.get("segments_json") or "[]")
            if not segments:
                source_segments = segments_by_revision.get(
                    str(result.get("revision_id") or ""), []
                )
                translated = split_into_segments(current["text"], "paragraph")
                aligned = len(source_segments) == len(translated)
                segments = [
                    {
                        "sort_order": index + 1,
                        "source_segment_id": source_segments[index]["id"] if aligned else None,
                        "text": paragraph,
                        "alignment_status": "aligned" if aligned else "unmatched",
                    }
                    for index, paragraph in enumerate(translated)
                ]
            result["segments"] = segments
        else:
            result["version"] = 1
            source_segments = segments_by_revision.get(
                str(result.get("revision_id") or ""), []
            )
            translated = split_into_segments(str(result.get("text") or ""), "paragraph")
            aligned = len(source_segments) == len(translated)
            result["segments"] = [
                {
                    "sort_order": index + 1,
                    "source_segment_id": source_segments[index]["id"] if aligned else None,
                    "text": paragraph,
                    "alignment_status": "aligned" if aligned else "unmatched",
                }
                for index, paragraph in enumerate(translated)
            ]
        result["version_count"] = reference_version_counts[str(result["id"])]
        return result

    ai_references_by_material: dict[str, list[dict[str, Any]]] = {
        material_id: [] for material_id in material_ids
    }
    ai_rows = rows(
        connection,
        f"""SELECT reference_generation_results.*, reference_generation_runs.input_mode,
               reference_generation_runs.material_id AS _material_id
        FROM reference_generation_results
        JOIN reference_generation_runs ON reference_generation_runs.id = reference_generation_results.run_id
        WHERE reference_generation_runs.material_id IN ({placeholders(material_ids)})
          AND reference_generation_runs.owner_id = ?
          AND reference_generation_results.status = 'completed'
        ORDER BY reference_generation_results.created_at DESC""",
        (*material_ids, OWNER_ID),
    )
    for item in ai_rows:
        material_id = str(item.pop("_material_id", "") or "")
        if material_id in ai_references_by_material:
            ai_references_by_material[material_id].append(item)

    draft_rows = rows(
        connection,
        f"""SELECT id, material_id, status, extraction_mode, quality_score, note, created_at
        FROM extraction_drafts
        WHERE material_id IN ({placeholders(material_ids)})
          AND applied_revision_id IS NULL
        ORDER BY material_id, created_at DESC""",
        tuple(material_ids),
    )
    latest_drafts: dict[str, dict[str, Any]] = {}
    for draft in draft_rows:
        latest_drafts.setdefault(str(draft["material_id"]), draft)

    payloads: list[dict[str, Any]] = []
    for material in materials:
        material_id = str(material["id"])
        revision_id = str(material.get("current_revision_id") or "")
        revision = revisions_by_id.get(revision_id)
        is_public_snapshot = bool(material.get("is_public_snapshot"))
        is_owner = (
            material.get("owner_id") == current_owner_id and not is_public_snapshot
        )
        references = [
            payload_reference(reference)
            for reference in references_by_material[material_id]
        ]
        material["current_text"] = (revision or {}).get("text") or ""
        material["revision"] = revision
        material["references"] = references
        material["is_public_snapshot"] = is_public_snapshot
        material["is_owner"] = is_owner
        material["can_edit"] = is_owner
        material["ai_references"] = ai_references_by_material[material_id]
        material["source_name"] = source_names.get(str(material.get("source_id") or ""))
        material["segments"] = segments_by_revision.get(revision_id, [])
        material["segment_count"] = len(material["segments"])
        material["reference_count"] = len(references)
        material["detail_loaded"] = True
        material["pending_extraction"] = latest_drafts.get(material_id)
        payloads.append(material)
    return payloads


def material_summary_payload(
    connection: sqlite3.Connection, material: dict[str, Any]
) -> dict[str, Any]:
    """Return the data needed for library cards without downloading a document."""
    revision = row(
        connection,
        """SELECT id, version, created_at, substr(text, 1, 280) AS preview
        FROM material_revisions WHERE id = ?""",
        (material["current_revision_id"],),
    )
    is_owner = (
        material.get("owner_id") == str(CURRENT_OWNER_ID.get())
        and not bool(material.get("is_public_snapshot"))
    )
    source = (
        row(connection, "SELECT name FROM sources WHERE id = ?", (material["source_id"],))
        if material.get("source_id")
        else None
    )
    segment_count = connection.execute(
        "SELECT COUNT(*) FROM segments WHERE revision_id = ?",
        (material["current_revision_id"],),
    ).fetchone()[0]
    if is_owner:
        reference_count = connection.execute(
            """SELECT COUNT(*) FROM reference_translations
            WHERE material_id = ? AND archived = 0
              AND (revision_id = ? OR revision_id IS NULL)""",
            (material["id"], material["current_revision_id"]),
        ).fetchone()[0]
    else:
        reference_count = connection.execute(
            """SELECT COUNT(*) FROM reference_translations
            WHERE material_id = ? AND archived = 0 AND revision_id = ?
              AND verification_status = 'verified'
              AND visibility = 'public' AND status = 'published'""",
            (material["id"], material["current_revision_id"]),
        ).fetchone()[0]
    latest_draft = row(
        connection,
        """SELECT id, status, extraction_mode, quality_score, note, created_at
        FROM extraction_drafts
        WHERE material_id = ? AND applied_revision_id IS NULL
        ORDER BY created_at DESC LIMIT 1""",
        (material["id"],),
    )
    return {
        "id": material["id"],
        "source_id": material.get("source_id"),
        "title": material["title"],
        "topic": material.get("topic") or "",
        "difficulty": material.get("difficulty") or "",
        "catti_type": material.get("catti_type") or "",
        "language_pair": material.get("language_pair") or "ja-zh",
        "visibility": material.get("visibility") or "private",
        "status": material.get("status") or "draft",
        "source_url": material.get("source_url"),
        "source_name": source["name"] if source else None,
        "current_text": (revision or {}).get("preview") or "",
        "current_revision_id": material["current_revision_id"],
        "created_at": material.get("created_at"),
        "updated_at": material.get("updated_at"),
        "revision": (
            {
                "version": revision["version"],
                "created_at": revision["created_at"],
            }
            if revision
            else None
        ),
        "references": [],
        "segments": [],
        "segment_count": segment_count,
        "reference_count": reference_count,
        "pending_extraction": latest_draft,
        "is_owner": is_owner,
        "can_edit": is_owner,
        "detail_loaded": False,
    }


def material_summary_payloads(
    connection: sqlite3.Connection, material_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build material-library cards without per-card database reads."""

    if not material_rows:
        return []
    materials = [dict(item) for item in material_rows]
    material_ids = [str(item["id"]) for item in materials]
    revision_ids = [
        str(item["current_revision_id"])
        for item in materials
        if item.get("current_revision_id")
    ]
    source_ids = [str(item["source_id"]) for item in materials if item.get("source_id")]

    def placeholders(values: list[str]) -> str:
        return ", ".join("?" for _ in values)

    revisions_by_id = {
        str(item["id"]): item
        for item in rows(
            connection,
            f"""SELECT id, version, created_at, substr(text, 1, 280) AS preview
            FROM material_revisions WHERE id IN ({placeholders(revision_ids)})""",
            tuple(revision_ids),
        )
    } if revision_ids else {}
    source_names = {
        str(item["id"]): item["name"]
        for item in rows(
            connection,
            f"SELECT id, name FROM sources WHERE id IN ({placeholders(source_ids)})",
            tuple(source_ids),
        )
    } if source_ids else {}
    segment_counts = {
        str(item["revision_id"]): int(item["count"])
        for item in rows(
            connection,
            f"""SELECT revision_id, COUNT(*) AS count FROM segments
            WHERE revision_id IN ({placeholders(revision_ids)}) GROUP BY revision_id""",
            tuple(revision_ids),
        )
    } if revision_ids else {}
    reference_rows = rows(
        connection,
        f"""SELECT material_id, revision_id, verification_status, visibility, status
        FROM reference_translations
        WHERE material_id IN ({placeholders(material_ids)}) AND archived = 0""",
        tuple(material_ids),
    )
    references_by_material: dict[str, list[dict[str, Any]]] = {
        material_id: [] for material_id in material_ids
    }
    for reference in reference_rows:
        references_by_material[str(reference["material_id"])].append(reference)
    draft_rows = rows(
        connection,
        f"""SELECT id, material_id, status, extraction_mode, quality_score, note, created_at
        FROM extraction_drafts
        WHERE material_id IN ({placeholders(material_ids)})
          AND applied_revision_id IS NULL
        ORDER BY material_id, created_at DESC""",
        tuple(material_ids),
    )
    latest_drafts: dict[str, dict[str, Any]] = {}
    for draft in draft_rows:
        latest_drafts.setdefault(str(draft["material_id"]), draft)

    current_owner_id = str(CURRENT_OWNER_ID.get())
    summaries: list[dict[str, Any]] = []
    for material in materials:
        material_id = str(material["id"])
        revision_id = str(material.get("current_revision_id") or "")
        is_owner = (
            material.get("owner_id") == current_owner_id
            and not bool(material.get("is_public_snapshot"))
        )
        if is_owner:
            reference_count = sum(
                item.get("revision_id") in {material.get("current_revision_id"), None}
                for item in references_by_material[material_id]
            )
        else:
            reference_count = sum(
                item.get("revision_id") == material.get("current_revision_id")
                and item.get("verification_status") == "verified"
                and item.get("visibility") == "public"
                and item.get("status") == "published"
                for item in references_by_material[material_id]
            )
        revision = revisions_by_id.get(revision_id)
        summaries.append(
            {
                "id": material["id"],
                "source_id": material.get("source_id"),
                "title": material["title"],
                "topic": material.get("topic") or "",
                "difficulty": material.get("difficulty") or "",
                "catti_type": material.get("catti_type") or "",
                "language_pair": material.get("language_pair") or "ja-zh",
                "visibility": material.get("visibility") or "private",
                "status": material.get("status") or "draft",
                "source_url": material.get("source_url"),
                "source_name": source_names.get(str(material.get("source_id") or "")),
                "current_text": (revision or {}).get("preview") or "",
                "current_revision_id": material.get("current_revision_id"),
                "created_at": material.get("created_at"),
                "updated_at": material.get("updated_at"),
                "revision": (
                    {
                        "version": revision["version"],
                        "created_at": revision["created_at"],
                    }
                    if revision
                    else None
                ),
                "references": [],
                "segments": [],
                "segment_count": segment_counts.get(revision_id, 0),
                "reference_count": reference_count,
                "pending_extraction": latest_drafts.get(material_id),
                "is_owner": is_owner,
                "can_edit": is_owner,
                "detail_loaded": False,
            }
        )
    return summaries


def workspace_owner_payload(connection: sqlite3.Connection) -> dict[str, Any]:
    return current_user(connection) or {
        "id": CURRENT_OWNER_ID.get(),
        "display_name": "本地用户",
        "role": "learner",
    }


def workspace_material_summaries(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    return material_summary_payloads(
        connection,
        rows(
            connection,
            """SELECT * FROM materials
            WHERE status != 'archived'
              AND (owner_id = ? OR (visibility = 'public' AND status = 'published'))
            ORDER BY CASE WHEN owner_id = ? THEN 0 ELSE 1 END, updated_at DESC""",
            (OWNER_ID, OWNER_ID),
        ),
    )


def workspace_providers(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows(
        connection,
        """SELECT id, owner_id, label, provider_type, model, base_url, key_present,
        is_demo, enabled, timeout_seconds, thinking_mode, reasoning_effort,
        api_style, created_at, connection_status, last_test_at, last_error
        FROM provider_profiles
        WHERE owner_id = ? AND is_demo = 0 ORDER BY created_at""",
        (OWNER_ID,),
    )


def workspace_reviews(
    connection: sqlite3.Connection, *, include_events: bool
) -> list[dict[str, Any]]:
    reviews = rows(
        connection,
        """SELECT * FROM review_items
        WHERE owner_id = ? AND merged_into IS NULL AND archived = 0
        ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'learning' THEN 1
        WHEN 'mastered' THEN 2 ELSE 3 END, next_review_at""",
        (OWNER_ID,),
    )
    if include_events:
        for review in reviews:
            review["events"] = rows(
                connection,
                "SELECT * FROM review_events WHERE review_item_id = ? ORDER BY created_at DESC",
                (review["id"],),
            )
    return reviews


def workspace_prompts(
    connection: sqlite3.Connection, owner: dict[str, Any]
) -> list[dict[str, Any]]:
    if owner.get("role") in {"admin", "owner"}:
        return rows(
            connection,
            """SELECT id, owner_id, name, version, body, is_system, purpose,
            parent_id, is_default, created_at, updated_at, scope, language_pair,
            status, supersedes_id
            FROM prompt_templates WHERE scope = 'official' OR owner_id = ?
            ORDER BY purpose, language_pair, scope DESC, status DESC, created_at DESC""",
            (OWNER_ID,),
        )
    return rows(
        connection,
        """SELECT id, owner_id, name, version, body, is_system, purpose,
        parent_id, is_default, created_at, updated_at, scope, language_pair,
        status, supersedes_id
        FROM prompt_templates
        WHERE (scope = 'official' AND status = 'current')
           OR (scope = 'custom' AND owner_id = ?)
        ORDER BY purpose, language_pair, scope DESC, created_at DESC""",
        (OWNER_ID,),
    )


@app.get("/api/workspace")
def workspace(section: str = "home") -> dict[str, Any]:
    """Load only the data required by the active workspace surface."""
    if section not in {"home", "library", "translations", "review", "terms", "settings", "admin"}:
        raise HTTPException(status_code=422, detail="未知的工作区数据范围")
    with request_performance_stage("query_ms"):
        connection = connect()
        try:
            owner = workspace_owner_payload(connection)
            payload: dict[str, Any] = {"owner": owner}
            if section in {"home", "library"}:
                payload["materials"] = workspace_material_summaries(connection)
            if section in {"library", "settings"}:
                payload["sources"] = rows(
                    connection,
                    """SELECT * FROM sources
                    WHERE owner_id = ? AND status != 'archived' ORDER BY created_at DESC""",
                    (OWNER_ID,),
                )
            if section in {"home", "settings"}:
                payload["providers"] = workspace_providers(connection)
            if section == "translations":
                payload["translations"] = translation_payloads(
                    connection,
                    rows(
                        connection,
                        """SELECT * FROM translation_records
                        WHERE owner_id = ? AND archived = 0
                        ORDER BY updated_at DESC, created_at DESC""",
                        (OWNER_ID,),
                    ),
                )
            if section == "home":
                payload["reviewItems"] = workspace_reviews(connection, include_events=False)
            if section == "review":
                payload["reviewItems"] = workspace_reviews(connection, include_events=True)
                payload["terms"] = [
                    term_payload(item)
                    for item in rows(
                        connection,
                        """SELECT * FROM terms
                        WHERE owner_id = ? AND archived = 0
                        ORDER BY updated_at DESC, created_at DESC""",
                        (OWNER_ID,),
                    )
                ]
            if section in {"terms", "settings"}:
                payload["terms"] = [
                    term_payload(item)
                    for item in rows(
                        connection,
                        """SELECT * FROM terms
                        WHERE owner_id = ? AND archived = 0
                        ORDER BY updated_at DESC, created_at DESC""",
                        (OWNER_ID,),
                    )
                ]
            if section in {"settings", "admin"}:
                payload["prompts"] = workspace_prompts(connection, owner)
            if section == "settings":
                subscriptions = rows(
                    connection,
                    "SELECT * FROM subscriptions WHERE owner_id = ? ORDER BY created_at DESC",
                    (OWNER_ID,),
                )
                for subscription in subscriptions:
                    subscription["pending_count"] = connection.execute(
                        """SELECT COUNT(*) FROM subscription_items
                        WHERE subscription_id = ? AND status = 'pending_review'""",
                        (subscription["id"],),
                    ).fetchone()[0]
                payload["subscriptions"] = subscriptions
                payload["subscriptionItems"] = rows(
                    connection,
                    """SELECT * FROM subscription_items
                    WHERE owner_id = ? AND status = 'pending_review'
                    ORDER BY created_at DESC LIMIT 30""",
                    (OWNER_ID,),
                )
        finally:
            connection.close()
    mark_response_payload_ready()
    return payload


def recovered_translation_source_snapshot(
    connection: sqlite3.Connection, translation: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    """Recover a durable source snapshot for legacy translation rows.

    New writes always persist these fields.  The fallback preserves older
    records by reading their revision first and an evaluation snapshot second.
    It never reads a different user's live material content.
    """

    source_text = str(translation.get("source_snapshot") or "").strip() or None
    source_title = (
        str(translation.get("source_title_snapshot") or "").strip() or None
    )
    material_id = translation.get("material_id")
    revision_id = translation.get("revision_id")
    material = (
        row(connection, "SELECT title, current_revision_id FROM materials WHERE id = ?", (material_id,))
        if material_id
        else None
    )
    if material and not source_title:
        source_title = str(material.get("title") or "").strip() or None
    if not source_text:
        revision = row(
            connection,
            "SELECT text FROM material_revisions WHERE id = ?",
            (revision_id or (material or {}).get("current_revision_id"),),
        )
        source_text = str((revision or {}).get("text") or "").strip() or None
    if not source_text and translation.get("attempt_id"):
        evaluation = row(
            connection,
            """SELECT snapshot_json FROM evaluation_runs WHERE attempt_id = ?
            ORDER BY created_at DESC LIMIT 1""",
            (translation["attempt_id"],),
        )
        try:
            source_text = str(
                json.loads((evaluation or {}).get("snapshot_json") or "{}").get(
                    "source"
                )
                or ""
            ).strip() or None
        except (TypeError, json.JSONDecodeError):
            pass
    return source_text, source_title, str(revision_id) if revision_id else None


def backfill_translation_source_snapshots(connection: sqlite3.Connection) -> None:
    for translation in rows(
        connection,
        """SELECT * FROM translation_records
        WHERE source_snapshot IS NULL OR trim(source_snapshot) = ''
           OR source_title_snapshot IS NULL OR trim(source_title_snapshot) = ''""",
    ):
        source_text, source_title, _ = recovered_translation_source_snapshot(
            connection, translation
        )
        if source_text or source_title:
            connection.execute(
                """UPDATE translation_records
                SET source_snapshot = COALESCE(NULLIF(source_snapshot, ''), ?),
                    source_title_snapshot = COALESCE(NULLIF(source_title_snapshot, ''), ?)
                WHERE id = ?""",
                (source_text, source_title, translation["id"]),
            )


def translation_payload(connection: sqlite3.Connection, translation: dict[str, Any]) -> dict[str, Any]:
    source_snapshot, source_title_snapshot, _ = recovered_translation_source_snapshot(
        connection, translation
    )
    material = row(connection, "SELECT title FROM materials WHERE id = ?", (translation.get("material_id"),)) if translation.get("material_id") else None
    translation["source_snapshot"] = source_snapshot
    translation["source_title_snapshot"] = source_title_snapshot
    translation["material_title"] = material["title"] if material else source_title_snapshot
    translation["source_available"] = bool(source_snapshot)
    current = None
    if translation.get("current_translation_revision_id"):
        current = row(connection, "SELECT * FROM translation_revisions WHERE id = ?", (translation["current_translation_revision_id"],))
    if not current:
        current = row(connection, "SELECT * FROM translation_revisions WHERE translation_id = ? ORDER BY version DESC LIMIT 1", (translation["id"],))
    if current:
        translation["text"] = current["text"]
        translation["answer_mode"] = current.get("answer_mode") or translation.get("answer_mode") or "full"
        translation["segment_translations_json"] = current.get("segment_translations_json") or "[]"
        translation["attempt_id"] = current.get("attempt_id") or translation.get("attempt_id")
        translation["translation_revision"] = current
    translation["version_count"] = connection.execute("SELECT COUNT(*) FROM translation_revisions WHERE translation_id = ?", (translation["id"],)).fetchone()[0]
    is_public_snapshot = bool(translation.get("is_public_snapshot"))
    translation["is_owner"] = (
        translation.get("owner_id") == str(CURRENT_OWNER_ID.get())
        and not is_public_snapshot
    )
    translation["can_edit"] = translation["is_owner"]
    return translation


def translation_payloads(
    connection: sqlite3.Connection, translation_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Build list payloads with batched material/revision lookups.

    Legacy rows that need durable snapshot recovery retain the existing
    per-record recovery function.  Current writes already carry snapshots and
    use the fixed-query preload path.
    """

    if not translation_rows:
        return []
    translations = [dict(item) for item in translation_rows]
    translation_ids = [str(item["id"]) for item in translations]
    material_ids = [
        str(item["material_id"]) for item in translations if item.get("material_id")
    ]

    def placeholders(values: list[str]) -> str:
        return ", ".join("?" for _ in values)

    materials_by_id = {
        str(item["id"]): item
        for item in rows(
            connection,
            f"SELECT id, title, current_revision_id FROM materials WHERE id IN ({placeholders(material_ids)})",
            tuple(material_ids),
        )
    } if material_ids else {}
    revisions = rows(
        connection,
        f"""SELECT * FROM translation_revisions
        WHERE translation_id IN ({placeholders(translation_ids)})
        ORDER BY translation_id, version DESC""",
        tuple(translation_ids),
    )
    revisions_by_id = {str(item["id"]): item for item in revisions}
    latest_revisions: dict[str, dict[str, Any]] = {}
    version_counts: dict[str, int] = {translation_id: 0 for translation_id in translation_ids}
    for revision in revisions:
        translation_id = str(revision["translation_id"])
        latest_revisions.setdefault(translation_id, revision)
        version_counts[translation_id] += 1

    current_owner_id = str(CURRENT_OWNER_ID.get())
    payloads: list[dict[str, Any]] = []
    for translation in translations:
        translation_id = str(translation["id"])
        material = materials_by_id.get(str(translation.get("material_id") or ""))
        source_snapshot = str(translation.get("source_snapshot") or "").strip() or None
        source_title_snapshot = (
            str(translation.get("source_title_snapshot") or "").strip() or None
        )
        if not source_snapshot or not source_title_snapshot:
            recovered_source, recovered_title, _ = recovered_translation_source_snapshot(
                connection, translation
            )
            source_snapshot = source_snapshot or recovered_source
            source_title_snapshot = source_title_snapshot or recovered_title
        translation["source_snapshot"] = source_snapshot
        translation["source_title_snapshot"] = source_title_snapshot
        translation["material_title"] = (
            (material or {}).get("title") or source_title_snapshot
        )
        translation["source_available"] = bool(source_snapshot)
        current = revisions_by_id.get(
            str(translation.get("current_translation_revision_id") or "")
        ) or latest_revisions.get(translation_id)
        if current:
            translation["text"] = current["text"]
            translation["answer_mode"] = (
                current.get("answer_mode")
                or translation.get("answer_mode")
                or "full"
            )
            translation["segment_translations_json"] = (
                current.get("segment_translations_json") or "[]"
            )
            translation["attempt_id"] = current.get("attempt_id") or translation.get(
                "attempt_id"
            )
            translation["translation_revision"] = current
        translation["version_count"] = version_counts[translation_id]
        is_public_snapshot = bool(translation.get("is_public_snapshot"))
        translation["is_owner"] = (
            translation.get("owner_id") == current_owner_id and not is_public_snapshot
        )
        translation["can_edit"] = translation["is_owner"]
        payloads.append(translation)
    return payloads


def create_translation_revision(connection: sqlite3.Connection, translation_id: str, owner_id: str, payload: TranslationInput) -> str:
    latest = row(connection, "SELECT MAX(version) AS version FROM translation_revisions WHERE translation_id = ?", (translation_id,))
    revision_id = identifier("translation_revision")
    connection.execute(
        """INSERT INTO translation_revisions
        (id, translation_id, owner_id, version, text, answer_mode, segment_translations_json, attempt_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (revision_id, translation_id, owner_id, int((latest or {}).get("version") or 0) + 1, payload.text.strip(), payload.answer_mode,
         json.dumps(payload.segment_translations, ensure_ascii=False), payload.attempt_id or None, payload.reason.strip() or "更新译文", now()),
    )
    return revision_id


def split_into_segments(text: str, unit: str = "paragraph") -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n+", text.replace("\r\n", "\n")) if part.strip()]
    if len(paragraphs) <= 1:
        sentences = [part.strip() for part in re.split(r"(?<=[。！？])\s*", text) if part.strip()]
        chunks: list[str] = []
        current = ""
        for sentence in sentences:
            if unit == "sentence":
                chunks.append(sentence)
                continue
            if current and len(current) + len(sentence) > 260:
                chunks.append(current)
                current = sentence
            else:
                current += sentence
        if current:
            chunks.append(current)
        return chunks or [text.strip()]
    if unit == "sentence":
        return [sentence.strip() for paragraph in paragraphs for sentence in re.split(r"(?<=[。！？])\s*", paragraph) if sentence.strip()]
    return paragraphs


def replace_segments(connection: sqlite3.Connection, material_id: str, revision_id: str, owner_id: str, text: str, unit: str = "paragraph", source_block_ids: list[str] | None = None) -> None:
    connection.execute("DELETE FROM segments WHERE revision_id = ?", (revision_id,))
    for sort_order, segment_text in enumerate(split_into_segments(text, unit), 1):
        connection.execute(
            "INSERT INTO segments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (identifier("segment"), material_id, revision_id, owner_id, sort_order, segment_text, unit, json.dumps(source_block_ids or [], ensure_ascii=False), now()),
        )


def normalised_block(text: str) -> str:
    """Return a stable comparison key without deleting ordinary numbers.

    This is intentionally conservative.  Removing every digit made a long
    body block such as ``2024 ... 2025 ...`` look like a repeated header.
    Page-number normalisation is handled separately by ``_edge_signature``
    and only for explicit page-number-shaped strings.
    """

    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip().casefold()


class PDFPageLimitExceeded(ValueError):
    def __init__(self, page_count: int, maximum: int) -> None:
        self.page_count = page_count
        self.maximum = maximum
        super().__init__(
            f"PDF 共 {page_count} 页，超过当前上限 {maximum} 页。请拆分 PDF 后再导入。"
        )


def ensure_pdf_page_limit(page_count: int) -> None:
    if page_count > SETTINGS.pdf_max_pages:
        raise PDFPageLimitExceeded(page_count, SETTINGS.pdf_max_pages)


def pdf_page_count(pdf_path: Path) -> int:
    document = fitz.open(pdf_path)
    try:
        page_count = document.page_count
    finally:
        document.close()
    ensure_pdf_page_limit(page_count)
    return page_count


class ClassifiedBlocks(list[dict[str, Any]]):
    """List-compatible result carrying the internal page analysis metadata."""

    def __init__(self, blocks: list[dict[str, Any]], analysis: dict[str, Any]) -> None:
        super().__init__(blocks)
        self.analysis = analysis


def _compact_text(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def _nonspace_chars(text: str) -> int:
    return sum(1 for char in text if not char.isspace())


def _native_signal_chars(text: str) -> int:
    """Count printable extracted glyphs, including CJK fallback glyphs.

    PyMuPDF can return a printable placeholder glyph for an embedded font that
    has no usable Unicode map.  It is still evidence that a native text layer
    exists, so it must not be discarded by the OCR decision solely because it
    is not ``isalnum()``.  Hard replacement/control characters are excluded.
    """

    return sum(
        1
        for char in text
        if not char.isspace()
        and char != "\ufffd"
        and not unicodedata.category(char).startswith("C")
        and char.isprintable()
    )


def _edge_kind(block: dict[str, Any]) -> str | None:
    height = float(block.get("page_height") or 0)
    if not height:
        return None
    if float(block.get("y0") or 0) <= height * 0.16:
        return "header"
    if float(block.get("y1") or 0) >= height * 0.84:
        return "footer"
    return None


def _edge_signature(block: dict[str, Any]) -> tuple[str, str] | None:
    """Return a conservative repeated-edge key, or ``None`` for body text."""

    edge = _edge_kind(block)
    text = _compact_text(str(block.get("text") or ""))
    if edge is None or not text:
        return None
    lines = [line.strip() for line in str(block.get("text") or "").splitlines() if line.strip()]
    # A long/multi-line block at the top is much more likely to be body text
    # than a page chrome element.  This guard is what protects the B0 fixture.
    if len(text) > 160 or len(lines) > 3:
        return None
    signature = text.casefold()
    # Only normalise explicit page-number forms.  Ordinary numbers in a short
    # body block remain part of the key and therefore do not imply repetition.
    signature = re.sub(
        r"\bpage\s+\d{1,5}\s*(?:of|/)\s*\d{1,5}\b",
        "page #",
        signature,
        flags=re.IGNORECASE,
    )
    signature = re.sub(r"第\s*\d{1,5}\s*页(?:\s*(?:/|of)\s*\d{1,5})?", "第 # 页", signature)
    if re.fullmatch(r"[\d\s/\-]+", signature):
        signature = "#"
    if _nonspace_chars(signature) < 3:
        return None
    return edge, signature


def _page_quality(page_number: int, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    native_chars = sum(_nonspace_chars(str(block.get("text") or "")) for block in blocks)
    signal_chars = sum(_native_signal_chars(str(block.get("text") or "")) for block in blocks)
    body_chars = sum(
        _nonspace_chars(str(block.get("text") or ""))
        for block in blocks
        if block.get("included") and block.get("role") in {"body", "title"}
    )
    replacement_chars = sum(
        sum(
            1
            for char in str(block.get("text") or "")
            if not char.isspace()
            and (char == "\ufffd" or unicodedata.category(char).startswith("C"))
        )
        for block in blocks
    )
    signal_ratio = round(signal_chars / native_chars, 4) if native_chars else 0.0
    body_ratio = round(body_chars / native_chars, 4) if native_chars else 0.0
    replacement_ratio = round(replacement_chars / native_chars, 4) if native_chars else 0.0
    quality = round(min(1.0, signal_ratio, body_ratio), 2) if native_chars else 0.0
    reasons: list[str] = []
    if not native_chars:
        reasons.append("no_native_text")
    if not body_chars:
        reasons.append("no_included_body")
    if native_chars and signal_ratio < 0.35:
        reasons.append("low_native_signal")
    if native_chars and replacement_ratio > 0.20:
        reasons.append("abnormal_control_or_replacement_chars")
    if native_chars and body_ratio < 0.35:
        reasons.append("low_included_body_ratio")
    candidate = (
        not native_chars
        or not body_chars
        or signal_ratio < 0.35
        or replacement_ratio > 0.20
        or body_ratio < 0.35
    )
    return {
        "page_number": page_number,
        "native_chars": native_chars,
        "useful_chars": signal_chars,
        "body_chars": body_chars,
        "replacement_chars": replacement_chars,
        "useful_ratio": signal_ratio,
        "body_ratio": body_ratio,
        "replacement_ratio": replacement_ratio,
        "quality_score": quality,
        "ocr_candidate": candidate,
        "candidate_reasons": reasons,
    }


def _merge_native_blocks(
    page_blocks: dict[int, list[dict[str, Any]]],
    *,
    blocked_pages: set[int] | frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    """Merge visual native blocks only after page quality was calculated.

    Cross-page merging is disabled across OCR candidate pages so a native
    paragraph from page N cannot hide a missing page N+1 from the replacement
    step.  The existing same-page and punctuation-aware continuation behaviour
    remains otherwise intact.
    """

    ordered = [
        block
        for page_number in sorted(page_blocks)
        for block in sorted(
            page_blocks[page_number], key=lambda item: (item.get("y0") or 0, item.get("x0") or 0)
        )
    ]
    merged: list[dict[str, Any]] = []
    current_body: dict[str, Any] | None = None
    for block in ordered:
        page_number = int(block["page_number"])
        is_body = block.get("included") and block.get("role") == "body"
        if not is_body:
            merged.append(block)
            if current_body and page_number == int(current_body.get("page_number") or 0):
                current_body = None
            continue
        starts_paragraph = float(block.get("x0") or 0) >= 98
        previous_page = int(current_body["page_number"]) if current_body else None
        previous_y = float(current_body.get("y1") or 0) if current_body else 0.0
        same_page = current_body is not None and page_number == previous_page
        close_to_previous = same_page and float(block.get("y0") or 0) - previous_y < 38
        cross_page_continuation = (
            current_body is not None
            and page_number == previous_page + 1
            and previous_page not in blocked_pages
            and page_number not in blocked_pages
            and not re.search(r"[。！？!?\.]$", str(current_body.get("text") or ""))
        )
        if current_body and (cross_page_continuation or (close_to_previous and not starts_paragraph)):
            current_body["text"] += block["text"]
            current_body["x1"] = max(float(current_body.get("x1") or 0), float(block.get("x1") or 0))
            current_body["y1"] = block.get("y1")
            current_body["_page_numbers"] = sorted(
                set(current_body.get("_page_numbers") or []) | {page_number}
            )
            continue
        current_body = block
        block.setdefault("_page_numbers", [page_number])
        merged.append(block)
    return merged


def classify_pdf_pages(pdf_path: Path) -> dict[str, Any]:
    """Classify native PDF text page-by-page before any cross-page merge."""

    document = fitz.open(pdf_path)
    try:
        ensure_pdf_page_limit(document.page_count)
        page_blocks: dict[int, list[dict[str, Any]]] = {
            page_number: [] for page_number in range(1, document.page_count + 1)
        }
        for page_number, page in enumerate(document, 1):
            page_height = float(page.rect.height)
            for block_index, block in enumerate(page.get_text("blocks")):
                x0, y0, x1, y1, block_text, *_ = block
                text = re.sub(r"[ \t]+\n", "\n", str(block_text)).strip()
                if not text:
                    continue
                page_blocks[page_number].append(
                    {
                        "page_number": page_number,
                        "sort_order": block_index,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "page_height": page_height,
                        "text": text,
                        "role": "body",
                        "included": True,
                        "confidence": 0.85,
                        "_page_numbers": [page_number],
                    }
                )

        edge_occurrences: dict[tuple[str, str], set[int]] = {}
        for page_number, blocks in page_blocks.items():
            for block in blocks:
                key = _edge_signature(block)
                if key:
                    edge_occurrences.setdefault(key, set()).add(page_number)
        stable_edges = {key for key, pages in edge_occurrences.items() if len(pages) >= 2}

        unwanted_markers = (
            "官方微博",
            "如需获取点评",
            "提交译文",
            "全文字数",
            "本文选自",
            "本文作者",
            "本文标题",
            "作业原文",
            "瑞译学苑",
        )
        metadata_prefixes = (
            "字数",
            "作者",
            "来源",
            "出处",
            "原文标题",
            "日文标题",
            "中文标题",
        )
        for page_number, blocks in page_blocks.items():
            for block in blocks:
                text = str(block["text"])
                label_text = unicodedata.normalize("NFKC", text)
                compact = _compact_text(label_text)
                edge = _edge_kind(block)
                short_edge = _edge_signature(block) is not None
                short_block = len(compact) <= 160 and len(
                    [line for line in text.splitlines() if line.strip()]
                ) <= 3
                stable_edge = _edge_signature(block) in stable_edges if short_edge else False
                if edge == "footer" and re.fullmatch(r"[\d\s/\-]+", compact):
                    block.update(role="footer", included=False, confidence=0.99)
                elif (
                    (short_edge or page_number == 1)
                    and any(compact.startswith(prefix) for prefix in metadata_prefixes)
                ):
                    cleaned = re.split(r"[:：]", label_text, maxsplit=1)[-1].strip()
                    is_title = "标题" in label_text
                    block.update(
                        text=cleaned or label_text,
                        role="title" if is_title else "metadata",
                        included=is_title,
                        confidence=0.97,
                    )
                elif (
                    short_edge
                    and edge == "header"
                    and (
                        "Vol." in label_text
                        or "本文" in label_text
                        or "作业原文" in label_text
                        or re.search(r"[（(]作业原文[）)]", label_text)
                    )
                ):
                    block.update(role="metadata", included=False, confidence=0.94)
                elif (
                    short_block
                    and (
                        edge is not None
                        or (page_number == 1 and float(block.get("y0") or 0) < 255)
                    )
                    and any(marker in label_text for marker in unwanted_markers)
                ):
                    block.update(role="metadata", included=False, confidence=0.94)
                elif stable_edge:
                    block.update(
                        role="header" if edge == "header" else "footer",
                        included=False,
                        confidence=0.92,
                    )

        page_metrics = [
            _page_quality(page_number, page_blocks[page_number])
            for page_number in sorted(page_blocks)
        ]
        candidate_pages = {
            int(metric["page_number"])
            for metric in page_metrics
            if metric["ocr_candidate"]
        }
        weighted_quality_total = 0.0
        weighted_quality_chars = 0
        for metric in page_metrics:
            weight = max(1, int(metric["native_chars"]))
            weighted_quality_total += float(metric["quality_score"]) * weight
            weighted_quality_chars += weight
        quality = round(weighted_quality_total / weighted_quality_chars, 2) if weighted_quality_chars else 0.0
        blocks = _merge_native_blocks(page_blocks, blocked_pages=candidate_pages)
        return {
            "blocks": blocks,
            "page_blocks": page_blocks,
            "page_metrics": page_metrics,
            "ocr_candidate_pages": sorted(candidate_pages),
            "quality": quality,
            "mode": "native_layout",
        }
    finally:
        document.close()


def classify_blocks(pdf_path: Path) -> tuple[list[dict[str, Any]], float, str]:
    """Backward-compatible tuple wrapper around the page-level classifier."""

    analysis = classify_pdf_pages(pdf_path)
    blocks = ClassifiedBlocks(analysis["blocks"], analysis)
    return blocks, float(analysis["quality"]), str(analysis["mode"])


MAX_IMPORT_BYTES = 20 * 1024 * 1024
DNS_RESOLUTION_TIMEOUT_SECONDS = 5.0
IMPORT_SUFFIXES = {".txt", ".md", ".markdown", ".docx", ".pdf"}


def extract_document(
    filename: str,
    content: bytes,
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    suffix = Path(filename).suffix.lower()
    if suffix not in IMPORT_SUFFIXES:
        raise HTTPException(status_code=415, detail="仅支持 TXT、Markdown、DOCX 和文本型 PDF")
    if suffix in {".txt", ".md", ".markdown"}:
        return content.decode("utf-8-sig", errors="replace").strip(), "file_text"
    if suffix == ".docx":
        document = Document(io.BytesIO(content))
        blocks = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for table_row in table.rows:
                cells = [cell.text.strip() for cell in table_row.cells if cell.text.strip()]
                if cells:
                    blocks.append(" | ".join(cells))
        return "\n\n".join(blocks), "file_docx"
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted:
            raise HTTPException(status_code=422, detail="加密 PDF 暂不能导入")
        page_count = len(reader.pages)
        if metadata is not None:
            metadata["pdf_pages"] = page_count
        ensure_pdf_page_limit(page_count)
        return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages).strip(), "file_pdf"
    except PDFPageLimitExceeded as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=422, detail=f"无法读取 PDF：{error}") from error


def extract_html(content: bytes) -> str:
    soup = BeautifulSoup(content, "html.parser")
    for element in soup.select("script, style, noscript, svg, nav, footer, header, aside, form"):
        element.decompose()
    candidates = soup.select(
        "article, main, [role='main'], .article-content, .j-d2txt, "
        ".rm_txt_con, .show_text, #content, #js_content, .rich_media_content, "
        ".article, .content"
    )
    if candidates:
        root = max(
            candidates,
            key=lambda item: len(item.get_text("", strip=True))
            - 2 * sum(len(link.get_text("", strip=True)) for link in item.select("a")),
        )
    else:
        root = soup.body or soup
    blocks = [
        element.get_text(" ", strip=True)
        for element in root.select("h1, h2, h3, p, li")
        if element.get_text("", strip=True)
    ]
    if blocks:
        return "\n\n".join(dict.fromkeys(blocks))
    text = root.get_text("\n", strip=True)
    return "\n".join(line for line in (part.strip() for part in text.splitlines()) if line)


def detect_web_language(text: str) -> Literal["ja", "zh"]:
    kana = sum("\u3040" <= character <= "\u30ff" for character in text)
    return "ja" if kana >= 1 else "zh"


WECHAT_BLOCK_TAGS = ("p", "section", "div", "blockquote", "li")
WECHAT_NOISE_PATTERN = re.compile(
    r"^(?:注[：:]|免责声明|本文仅供|原文和翻译内容不代表|感谢.*(?:供稿|提供)|"
    r"(?:欢迎|请).*(?:关注|扫码)|公众号|微信号|编辑[：:]|校对[：:]|词汇[：:])"
)


def clean_web_block_text(value: str) -> str:
    return re.sub(r"[\t\f\v\u00a0 ]+", " ", value).strip()


TEXT_IMPORT_AI_MAX_CHARACTERS = 60_000
TEXT_IMPORT_METADATA_LABELS = (
    "来源",
    "出处",
    "作者",
    "编辑",
    "校对",
    "发布时间",
    "发布",
    "日期",
    "字数",
    "版权",
    "版权声明",
    "免责声明",
    "微信公众号",
    "微信号",
    "参考译文",
    "译文",
    "翻译",
)
TEXT_IMPORT_TITLE_LABELS = ("标题", "原文标题", "日文标题", "中文标题")
TEXT_IMPORT_NOISE_PATTERN = re.compile(
    r"^(?:注[：:]|免责声明|本文仅供|原文和翻译内容不代表|"
    r"(?:欢迎|请).*(?:关注|扫码)|公众号|微信号|编辑[：:]|校对[：:]|"
    r"转载(?:请|需)|版权(?:归|所有)|阅读原文)"
)


def clean_text_import_block(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[\t\f\v\u00a0 ]+", " ", line).strip() for line in normalized.split("\n")]
    return "\n".join(line for line in lines if line).strip()


def split_text_import_blocks(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", value).replace("\r\n", "\n").replace("\r", "\n").strip()
    paragraphs = [clean_text_import_block(item) for item in re.split(r"\n\s*\n+", normalized)]
    paragraphs = [item for item in paragraphs if item]
    # A copied web or PDF excerpt frequently has only physical line breaks.
    # Keep each line reviewable instead of guessing how to merge it; the user
    # can combine or reorder blocks in the confirmation panel.
    if len(paragraphs) <= 1:
        paragraphs = [clean_text_import_block(item) for item in normalized.splitlines()]
        paragraphs = [item for item in paragraphs if item]
    return paragraphs


def compact_text_import_block(value: str) -> str:
    return re.sub(r"\s+|\d+", "", value).lower()


def text_import_block_role(text: str, index: int, repeated: bool, has_title: bool) -> tuple[str, bool, float, str]:
    normalized = text.strip()
    one_line = normalized.replace("\n", " ")
    label_match = re.match(r"^([^：:]{1,20})[：:]\s*(.*)$", one_line)
    if label_match:
        label, value = label_match.group(1).strip(), label_match.group(2).strip()
        if label in TEXT_IMPORT_TITLE_LABELS and value:
            return "title", True, 0.98, value
        if label in TEXT_IMPORT_METADATA_LABELS:
            return "metadata", False, 0.98, value or one_line
    if re.fullmatch(r"(?:第?\s*\d+\s*(?:页|/\s*\d+)?|\d+)", one_line):
        return "footer", False, 0.99, normalized
    if TEXT_IMPORT_NOISE_PATTERN.search(one_line):
        return "metadata", False, 0.93, normalized
    if repeated:
        return ("header" if index == 0 else "footer"), False, 0.88, normalized
    compact = re.sub(r"\s+", "", one_line)
    if not has_title and index <= 1 and 1 <= len(compact) <= 120 and not re.search(r"[。！？!?]$", compact):
        return "title", True, 0.74, normalized
    return "body", True, 0.76, normalized


def smart_text_import_preview(text: str) -> dict[str, Any]:
    raw_blocks = split_text_import_blocks(text)
    occurrences: dict[str, int] = {}
    for item in raw_blocks:
        key = compact_text_import_block(item)
        if key:
            occurrences[key] = occurrences.get(key, 0) + 1
    blocks: list[dict[str, Any]] = []
    detected_title = ""
    has_title = False
    excluded_count = 0
    for index, item in enumerate(raw_blocks, 1):
        key = compact_text_import_block(item)
        role, included, confidence, cleaned = text_import_block_role(
            item,
            index - 1,
            occurrences.get(key, 0) >= 2,
            has_title,
        )
        if not cleaned:
            continue
        if role == "title" and not detected_title:
            detected_title = cleaned.replace("\n", " ")
            has_title = True
        if not included:
            excluded_count += 1
        blocks.append(
            {
                "id": f"smart-text-{len(blocks) + 1}",
                "sort_order": len(blocks) + 1,
                "text": cleaned,
                "role": role,
                "included": included,
                "confidence": confidence,
            }
        )
    if not blocks:
        raise HTTPException(status_code=422, detail="未识别到可确认的文本块")
    body_characters = sum(
        len(block["text"]) for block in blocks if block["included"] and block["role"] in {"title", "body"}
    )
    total_characters = sum(len(block["text"]) for block in blocks) or 1
    quality_score = round(min(1, (body_characters / total_characters) * min(1, body_characters / 350)), 2)
    warnings = [
        f"已按段落整理为 {len(blocks)} 个可编辑文本块；确认前请逐段检查内容和顺序。"
    ]
    if excluded_count:
        warnings.append(f"已将 {excluded_count} 个疑似页眉、页脚、来源或说明块默认排除；如识别有误可改回正文。")
    if not detected_title:
        warnings.append("未可靠识别标题；可继续使用你填写的材料标题。")
    return {
        "mode": "smart",
        "detected_title": detected_title,
        "blocks": blocks,
        "warnings": warnings,
        "quality_score": quality_score,
    }


def normalize_ai_text_import_preview(data: dict[str, Any], source_text: str) -> dict[str, Any]:
    raw_blocks = data.get("blocks")
    if not isinstance(raw_blocks, list):
        raise ValueError("模型没有返回 blocks 数组")
    blocks: list[dict[str, Any]] = []
    total_output_length = 0
    allowed_roles = {"title", "body", "header", "footer", "metadata"}
    for item in raw_blocks:
        if not isinstance(item, dict):
            continue
        cleaned = clean_text_import_block(str(item.get("text") or ""))
        if not cleaned:
            continue
        total_output_length += len(cleaned)
        if total_output_length > max(2_000, len(source_text) * 2):
            raise ValueError("模型返回的校准内容异常过长")
        role = str(item.get("role") or "body")
        if role not in allowed_roles:
            role = "body"
        confidence_value = item.get("confidence", 0.7)
        try:
            confidence = max(0.0, min(1.0, float(confidence_value)))
        except (TypeError, ValueError):
            confidence = 0.7
        included_value = item.get("included", role in {"title", "body"})
        included = included_value if isinstance(included_value, bool) else str(included_value).lower() not in {"0", "false", "no"}
        blocks.append(
            {
                "id": f"ai-text-{len(blocks) + 1}",
                "sort_order": len(blocks) + 1,
                "text": cleaned,
                "role": role,
                "included": included,
                "confidence": round(confidence, 2),
            }
        )
    if not blocks or not any(block["included"] and block["role"] in {"title", "body"} for block in blocks):
        raise ValueError("模型没有返回可导入的标题或正文块")
    detected_title = clean_text_import_block(str(data.get("detected_title") or "")).replace("\n", " ")
    if not detected_title:
        detected_title = next((block["text"].replace("\n", " ") for block in blocks if block["role"] == "title"), "")
    warnings = [str(item).strip() for item in data.get("warnings", []) if str(item).strip()][:6]
    warnings.insert(0, "AI 仅提供校准建议；请逐段确认，不会自动保存或替你提交。")
    return {
        "mode": "ai",
        "detected_title": detected_title,
        "blocks": blocks,
        "warnings": warnings,
        "quality_score": round(
            sum(block["confidence"] for block in blocks) / len(blocks), 2
        ),
    }


def normalize_ai_bilingual_text_import_preview(
    data: dict[str, Any],
    source_text: str,
) -> dict[str, Any]:
    raw_pairs = data.get("pairs")
    if not isinstance(raw_pairs, list):
        raise ValueError("模型没有返回 pairs 数组")

    source_compact = re.sub(r"\s+", "", source_text)
    pairs: list[dict[str, Any]] = []
    total_output_length = 0
    for item in raw_pairs:
        if not isinstance(item, dict):
            continue
        source = clean_web_block_text(str(item.get("source_text") or ""))
        reference = clean_web_block_text(str(item.get("reference_text") or ""))
        if not source:
            continue
        for value in (source, reference):
            compact = re.sub(r"\s+", "", value)
            if compact and compact not in source_compact:
                raise ValueError("模型返回了输入中不存在的段落，已拒绝该结果")
        total_output_length += len(source) + len(reference)
        if total_output_length > max(4_000, len(source_text) * 2):
            raise ValueError("模型返回的双语配对内容异常过长")
        pairs.append(
            {
                "id": f"ai-pair-{len(pairs) + 1}",
                "source_text": source,
                "reference_text": reference,
                "included": item.get("included", True) is not False,
            }
        )
    if not pairs:
        raise ValueError("模型没有返回可确认的双语段落")

    detected_source_languages = [detect_web_language(pair["source_text"]) for pair in pairs]
    source_language: Literal["ja", "zh"] = (
        "ja"
        if detected_source_languages.count("ja") > detected_source_languages.count("zh")
        else "zh"
    )
    requested_pair = "ja-zh" if source_language == "ja" else "zh-ja"
    target_language: Literal["ja", "zh"] = "zh" if source_language == "ja" else "ja"
    for pair in pairs:
        pair["source_language"] = source_language
        pair["target_language"] = target_language

    detected_title = clean_web_block_text(str(data.get("detected_title") or ""))[:160]
    warnings = [str(item).strip() for item in data.get("warnings", []) if str(item).strip()][:6]
    warnings.insert(0, "AI 仅提供双语段落配对建议；请逐组确认，不会自动保存或替你提交。")
    return {
        "mode": "ai",
        "language_pair": requested_pair,
        "detected_title": detected_title,
        "reference_label": "粘贴双语文本（AI 配对，用户确认的参考译文）",
        "pairs": pairs,
        "warnings": warnings,
    }


def is_wechat_noise(text: str) -> bool:
    normalized = re.sub(r"^[▲△■●◆◇▶▷▼▽※*#\-\s]+", "", text)
    return len(normalized) < 160 and bool(WECHAT_NOISE_PATTERN.search(normalized))


def element_text_lines(element: Any) -> list[str]:
    clone = BeautifulSoup(str(element), "html.parser")
    for line_break in clone.select("br"):
        line_break.replace_with("\n")
    raw = clone.get_text("", strip=False)
    return [
        clean_web_block_text(line)
        for line in raw.splitlines()
        if clean_web_block_text(line)
    ]


def wechat_html_blocks(root: Any) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for element in root.select(", ".join(WECHAT_BLOCK_TAGS)):
        has_block_child = any(
            len(re.sub(r"\s+", "", child.get_text("", strip=True))) >= 20
            for child in element.find_all(WECHAT_BLOCK_TAGS)
        )
        if has_block_child:
            continue
        for text in element_text_lines(element):
            normalized = re.sub(r"\s+", "", text)
            if len(normalized) < 20 or normalized in seen or is_wechat_noise(text):
                continue
            seen.add(normalized)
            blocks.append(
                {
                    "order": len(blocks),
                    "text": text,
                    "language": detect_web_language(text),
                }
            )
    return blocks


def wechat_text_blocks(content: str) -> tuple[str, list[dict[str, Any]]]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    chunks = [clean_web_block_text(item) for item in re.split(r"\n\s*\n+", normalized)]
    if len(chunks) < 3:
        chunks = [clean_web_block_text(item) for item in normalized.splitlines()]
    chunks = [item for item in chunks if item]
    detected_title = chunks[0] if chunks and len(chunks[0]) <= 120 else ""
    blocks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for text in chunks:
        compact = re.sub(r"\s+", "", text)
        if len(compact) < 20 or compact in seen or is_wechat_noise(text):
            continue
        seen.add(compact)
        blocks.append(
            {
                "order": len(blocks),
                "text": text,
                "language": detect_web_language(text),
            }
        )
    return detected_title, blocks


def best_alternating_bilingual_run(
    blocks: list[dict[str, Any]], source_language: Literal["ja", "zh"]
) -> list[dict[str, Any]]:
    target_language: Literal["ja", "zh"] = "zh" if source_language == "ja" else "ja"
    candidates: list[dict[str, Any]] = []
    for index, paragraph in enumerate(blocks):
        if paragraph["language"] != source_language:
            continue
        for reference in blocks[index + 1 :]:
            if reference["order"] - paragraph["order"] > 3:
                break
            if reference["language"] != target_language:
                continue
            ratio = len(reference["text"]) / max(len(paragraph["text"]), 1)
            if 0.25 <= ratio <= 4:
                candidates.append(
                    {
                        "source_order": paragraph["order"],
                        "reference_order": reference["order"],
                        "source_text": paragraph["text"],
                        "reference_text": reference["text"],
                    }
                )
            break

    runs: list[list[dict[str, Any]]] = []
    for candidate in candidates:
        if (
            not runs
            or candidate["source_order"] - runs[-1][-1]["source_order"] > 4
            or candidate["source_order"] <= runs[-1][-1]["reference_order"]
        ):
            runs.append([candidate])
        else:
            runs[-1].append(candidate)
    return max(
        runs,
        key=lambda run: (
            len(run),
            sum(len(item["source_text"]) + len(item["reference_text"]) for item in run),
        ),
        default=[],
    )


def best_grouped_bilingual_run(
    blocks: list[dict[str, Any]], source_language: Literal["ja", "zh"]
) -> list[dict[str, Any]]:
    groups: list[list[dict[str, Any]]] = []
    for block in blocks:
        if not groups or groups[-1][-1]["language"] != block["language"]:
            groups.append([block])
        else:
            groups[-1].append(block)

    candidates: list[list[dict[str, Any]]] = []
    target_language = "zh" if source_language == "ja" else "ja"
    for source_group, target_group in zip(groups, groups[1:]):
        if (
            source_group[0]["language"] != source_language
            or target_group[0]["language"] != target_language
            or min(len(source_group), len(target_group)) < 2
            or abs(len(source_group) - len(target_group)) > 1
        ):
            continue
        paired: list[dict[str, Any]] = []
        for source, reference in zip(source_group, target_group):
            ratio = len(reference["text"]) / max(len(source["text"]), 1)
            if not 0.25 <= ratio <= 4:
                continue
            paired.append(
                {
                    "source_order": source["order"],
                    "reference_order": reference["order"],
                    "source_text": source["text"],
                    "reference_text": reference["text"],
                }
            )
        if len(paired) >= min(len(source_group), len(target_group)) - 1:
            candidates.append(paired)
    return max(
        candidates,
        key=lambda run: (
            len(run),
            sum(len(item["source_text"]) + len(item["reference_text"]) for item in run),
        ),
        default=[],
    )


def build_wechat_bilingual_result(
    blocks: list[dict[str, Any]],
    detected_title: str,
    *,
    adapter: str = "wechat_bilingual",
    minimum_pairs: int = 2,
) -> dict[str, Any] | None:
    options = []
    for language in ("ja", "zh"):
        alternating = best_alternating_bilingual_run(blocks, language)
        grouped = best_grouped_bilingual_run(blocks, language)
        options.append(
            (
                language,
                max(
                    (alternating, grouped),
                    key=lambda run: (
                        len(run),
                        sum(
                            len(item["source_text"]) + len(item["reference_text"])
                            for item in run
                        ),
                    ),
                ),
            )
        )
    source_language, best_run = max(
        options,
        key=lambda option: (
            len(option[1]),
            sum(
                len(item["source_text"]) + len(item["reference_text"])
                for item in option[1]
            ),
            option[0] == detect_web_language(detected_title) if detected_title else False,
        ),
    )
    if len(best_run) < minimum_pairs:
        return None
    target_language: Literal["ja", "zh"] = "zh" if source_language == "ja" else "ja"
    pairs = [
        {
            "id": f"pair-{index}",
            "source_text": candidate["source_text"],
            "reference_text": candidate["reference_text"],
            "source_language": source_language,
            "target_language": target_language,
            "included": True,
        }
        for index, candidate in enumerate(best_run, 1)
    ]
    return {
        "adapter": adapter,
        "language_pair": "ja-zh" if source_language == "ja" else "zh-ja",
        "detected_title": detected_title,
        "source_text": "\n\n".join(pair["source_text"] for pair in pairs),
        "reference_text": "\n\n".join(pair["reference_text"] for pair in pairs),
        "reference_label": "微信公众号双语译文（自动识别）",
        "pairs": pairs,
        "warnings": ["已识别公众号中的连续双语正文，请在保存前核对段落配对。"],
    }


def extract_wechat_bilingual(soup: BeautifulSoup) -> dict[str, Any] | None:
    root = soup.select_one("#js_content, .rich_media_content")
    if root is None:
        return None
    title_node = soup.select_one("#activity-name")
    detected_title = title_node.get_text(" ", strip=True) if title_node else ""
    if not detected_title:
        meta_title = soup.select_one("meta[property='og:title']")
        detected_title = str(meta_title.get("content", "")).strip() if meta_title else ""
    return build_wechat_bilingual_result(
        wechat_html_blocks(root), detected_title, adapter="wechat_bilingual"
    )


def extract_wechat_captured_bilingual(content: str) -> dict[str, Any] | None:
    if "<" in content and ">" in content:
        soup = BeautifulSoup(content, "html.parser")
        root = soup.select_one("#js_content, .rich_media_content") or soup.body or soup
        detected_title_node = soup.select_one("#activity-name, h1")
        detected_title = (
            detected_title_node.get_text(" ", strip=True) if detected_title_node else ""
        )
        blocks = wechat_html_blocks(root)
    else:
        detected_title, blocks = wechat_text_blocks(content)
    return build_wechat_bilingual_result(
        blocks,
        detected_title,
        adapter="wechat_captured_bilingual",
        minimum_pairs=1,
    )


def pasted_bilingual_text_blocks(content: str) -> tuple[str, list[dict[str, Any]]]:
    """Keep pasted bilingual paragraphs intact for local source/reference pairing."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    chunks = [clean_web_block_text(item) for item in re.split(r"\n\s*\n+", normalized)]
    if len(chunks) < 3:
        chunks = [clean_web_block_text(item) for item in normalized.splitlines()]

    detected_title = ""
    blocks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in chunks:
        text = clean_web_block_text(item)
        if not text:
            continue
        labelled = re.match(r"^([^：:]{1,20})[：:]\s*(.+)$", text)
        if labelled and labelled.group(1).strip() in TEXT_IMPORT_TITLE_LABELS:
            if not detected_title:
                detected_title = labelled.group(2).strip()
            continue
        if labelled and labelled.group(1).strip() in TEXT_IMPORT_METADATA_LABELS:
            continue
        compact = re.sub(r"\s+", "", text)
        if len(compact) < 2 or compact in seen:
            continue
        if is_wechat_noise(text):
            continue
        seen.add(compact)
        blocks.append(
            {
                "order": len(blocks),
                "text": text,
                "language": detect_web_language(text),
            }
        )
    return detected_title, blocks


def smart_pasted_bilingual_preview(text: str) -> dict[str, Any]:
    """Recognize alternating Japanese/Chinese paragraphs without persisting anything."""
    detected_title, blocks = pasted_bilingual_text_blocks(text)
    result = build_wechat_bilingual_result(
        blocks,
        detected_title,
        adapter="pasted_bilingual",
        minimum_pairs=1,
    )
    if result is None:
        raise HTTPException(
            status_code=422,
            detail="未能识别出连续的中日双语段落。请保留原文和译文之间的换行，并确保每段原文后紧跟对应译文。",
        )
    result["mode"] = "smart"
    result["reference_label"] = "粘贴双语文本（用户确认的参考译文）"
    result["warnings"] = [
        f"已识别 {len(result['pairs'])} 组中日原文与译文段落。确认前请逐组核对对应关系。",
        "确认保留的原文会进入练习资料库，右侧译文会保存为该材料的参考译文。",
    ]
    return result


def extract_web_content(content: bytes, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(content, "html.parser")
    hostname = (urlparse(url).hostname or "").lower()
    if hostname == "mp.weixin.qq.com" or hostname.endswith(".weixin.qq.com"):
        wechat_result = extract_wechat_bilingual(soup)
        if wechat_result is not None:
            return wechat_result
    if hostname == "j.people.com.cn":
        root = soup.select_one(".j-d2txt.j-d2txt-fanyi, .j-d2txt-fanyi")
        paragraphs = (
            [item.get_text(" ", strip=True) for item in root.find_all("p", recursive=False)]
            if root
            else []
        )
        paragraphs = [text for text in paragraphs if len(re.sub(r"\s+", "", text)) >= 8]
        pairs: list[dict[str, Any]] = []
        pending: tuple[str, Literal["ja", "zh"]] | None = None
        for text in paragraphs:
            language = detect_web_language(text)
            if pending is None:
                pending = (text, language)
                continue
            if pending[1] != language:
                pairs.append(
                    {
                        "id": f"pair-{len(pairs) + 1}",
                        "source_text": pending[0],
                        "reference_text": text,
                        "source_language": pending[1],
                        "target_language": language,
                        "included": True,
                    }
                )
                pending = None
            else:
                pairs.append(
                    {
                        "id": f"pair-{len(pairs) + 1}",
                        "source_text": pending[0],
                        "reference_text": "",
                        "source_language": pending[1],
                        "target_language": "ja" if pending[1] == "zh" else "zh",
                        "included": True,
                    }
                )
                pending = (text, language)
        warnings: list[str] = []
        if pending:
            warnings.append("检测到一个没有对应译文的末尾段落，请人工确认。")
            pairs.append(
                {
                    "id": f"pair-{len(pairs) + 1}",
                    "source_text": pending[0],
                    "reference_text": "",
                    "source_language": pending[1],
                    "target_language": "ja" if pending[1] == "zh" else "zh",
                    "included": True,
                }
            )
        if pairs:
            source_language = pairs[0]["source_language"]
            title_candidates = [
                item.get_text(" ", strip=True)
                for item in [soup.select_one("h1"), soup.select_one("h2.sub")]
                if item and item.get_text("", strip=True)
            ]
            if len(title_candidates) >= 2:
                source_title = next(
                    (text for text in title_candidates if detect_web_language(text) == source_language),
                    "",
                )
                reference_title = next(
                    (text for text in title_candidates if detect_web_language(text) != source_language),
                    "",
                )
                if source_title and reference_title:
                    pairs.insert(
                        0,
                        {
                            "id": "pair-title",
                            "source_text": source_title,
                            "reference_text": reference_title,
                            "source_language": source_language,
                            "target_language": "ja" if source_language == "zh" else "zh",
                            "included": True,
                        },
                    )
            for index, pair in enumerate(pairs, 1):
                if pair["id"] != "pair-title":
                    pair["id"] = f"pair-{index}"
            included = [pair for pair in pairs if pair["included"]]
            language_pair = "zh-ja" if source_language == "zh" else "ja-zh"
            return {
                "adapter": "people_japanese_bilingual",
                "language_pair": language_pair,
                "detected_title": next(
                    (pair["source_text"] for pair in pairs if pair["id"] == "pair-title"),
                    "",
                ),
                "source_text": "\n\n".join(pair["source_text"] for pair in included),
                "reference_text": "\n\n".join(
                    pair["reference_text"] for pair in included if pair["reference_text"]
                ),
                "reference_label": "人民网日文版·中日对译（自动识别）",
                "pairs": pairs,
                "warnings": warnings,
            }
    text = extract_html(content)
    language_pair = "ja-zh" if detect_web_language(text) == "ja" else "zh-ja"
    return {
        "adapter": "generic_article",
        "language_pair": language_pair,
        "detected_title": "",
        "source_text": text,
        "reference_text": "",
        "reference_label": "网页正文（未检测到对译）",
        "pairs": [
            {
                "id": "pair-1",
                "source_text": text,
                "reference_text": "",
                "source_language": "ja" if language_pair == "ja-zh" else "zh",
                "target_language": "zh" if language_pair == "ja-zh" else "ja",
                "included": True,
            }
        ],
        "warnings": ["未检测到成对译文，请在导入前人工校准正文。"],
    }


def validate_remote_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(status_code=422, detail="请输入以 http:// 或 https:// 开头的网页地址")
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise HTTPException(status_code=422, detail="不允许导入本机或内网地址")
    try:
        literal_ip = ip_address(hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise HTTPException(status_code=422, detail="不允许导入本机或内网地址")
    return value


def resolve_public_addresses(hostname: str, port: int) -> list[tuple[int, str]]:
    try:
        resolved = socket.getaddrinfo(
            hostname, port, type=socket.SOCK_STREAM
        )
    except socket.gaierror as error:
        raise HTTPException(status_code=422, detail="无法解析该网页地址") from error
    addresses: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for family, _type, _proto, _canonical, socket_address in resolved:
        if family not in {socket.AF_INET, socket.AF_INET6}:
            continue
        address = str(socket_address[0])
        ip = ip_address(address)
        if not ip.is_global:
            raise HTTPException(status_code=422, detail="不允许导入本机或内网地址")
        candidate = (family, address)
        if candidate not in seen:
            seen.add(candidate)
            addresses.append(candidate)
    if not addresses:
        raise HTTPException(status_code=422, detail="无法解析该网页地址")
    return addresses


class PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolve one request hostname only to addresses validated by the API."""

    def __init__(self, hostname: str, addresses: list[tuple[int, str]]) -> None:
        self.hostname = hostname.lower().rstrip(".")
        self.addresses = list(addresses)

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_UNSPEC
    ) -> list[dict[str, Any]]:
        if host.lower().rstrip(".") != self.hostname:
            raise OSError("Pinned resolver refused an unexpected hostname")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": address_family,
                "proto": 0,
                "flags": 0,
            }
            for address_family, address in self.addresses
            if family in {socket.AF_UNSPEC, address_family}
        ]

    async def close(self) -> None:
        return None


def persist_material(
    payload: MaterialInput,
    extraction_method: str = "manual_import",
    original_name: str | None = None,
    original_bytes: bytes | None = None,
    mime_type: str | None = None,
    asset_kind: str = "upload",
    performance: dict[str, Any] | None = None,
    material_status: str = "draft",
) -> dict[str, Any]:
    if material_status not in {"draft", "processing", "failed"}:
        raise ValueError("Unsupported material status")
    material_id = identifier("material")
    revision_id = identifier("revision")
    created = now()
    connection = connect()
    database_started_at = time.perf_counter()
    try:
        connection.execute(
            """INSERT INTO materials
            (id, owner_id, source_id, title, topic, difficulty, catti_type,
             language_pair, visibility, status, source_url, content_hash,
             current_revision_id, created_at, updated_at, is_public_snapshot,
             public_content_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'private', ?, ?, ?, ?, ?, ?, 0, NULL)""",
            (
                material_id,
                OWNER_ID,
                payload.source_id or None,
                payload.title,
                payload.topic,
                payload.difficulty,
                payload.catti_type,
                payload.language_pair,
                material_status,
                payload.source_url or None,
                hashlib.sha256(payload.text.encode()).hexdigest(),
                revision_id,
                created,
                created,
            ),
        )
        connection.execute(
            "INSERT INTO material_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (revision_id, material_id, 1, payload.text, extraction_method, "首次导入", created),
        )
        replace_segments(connection, material_id, revision_id, OWNER_ID, payload.text)
        if original_name and original_bytes is not None:
            asset_id = identifier("asset")
            safe_name = Path(original_name).name or "material"
            storage_started_at = time.perf_counter()
            stored_path, storage_key = store_material_asset(
                material_id, asset_id, safe_name, original_bytes, mime_type
            )
            if performance is not None:
                performance["storage_ms"] = pdf_elapsed_ms(storage_started_at)
            connection.execute(
                """INSERT INTO material_assets
                (id, material_id, owner_id, kind, original_name, stored_path,
                 mime_type, content_hash, created_at, storage_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (asset_id, material_id, OWNER_ID, asset_kind, safe_name, stored_path, mime_type, hashlib.sha256(original_bytes).hexdigest(), created, storage_key),
            )
        if payload.reference_text:
            reference_id = identifier("reference")
            reference_revision_id = identifier("reference_revision")
            connection.execute(
                """INSERT INTO reference_translations
                (id, material_id, text, source_label, source_url, verification_status, created_at, owner_id, kind, generation_result_id,
                 revision_id, current_reference_revision_id, visibility, status, archived, updated_at)
                 VALUES (?, ?, ?, ?, ?, 'unverified', ?, ?, 'manual', NULL, ?, ?, 'private', 'draft', 0, ?)""",
                (reference_id, material_id, payload.reference_text, payload.reference_label, payload.reference_source_url, created, OWNER_ID, revision_id, reference_revision_id, created),
            )
            connection.execute(
                """INSERT INTO reference_translation_revisions
                (id, reference_id, owner_id, version, text, segments_json, reason, created_at)
                VALUES (?, ?, ?, 1, ?, ?, '首次录入参考译文', ?)""",
                (reference_revision_id, reference_id, OWNER_ID, payload.reference_text, json.dumps(align_reference_segments(connection, revision_id, payload.reference_text), ensure_ascii=False), created),
            )
        connection.commit()
        if performance is not None:
            performance["database_write_ms"] = round(
                max(
                    0.0,
                    pdf_elapsed_ms(database_started_at)
                    - float(performance.get("storage_ms") or 0.0),
                ),
                2,
            )
        return material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def mark_material_processing_failed(
    material_id: str,
    owner_id: str,
) -> None:
    """Mark an OCR-pending material failed without changing the schema."""

    connection = connect()
    try:
        connection.execute(
            """UPDATE materials SET status = 'failed', updated_at = ?
            WHERE id = ? AND owner_id = ? AND status = 'processing'""",
            (now(), material_id, owner_id),
        )
        connection.commit()
    finally:
        connection.close()


@app.get("/api/bootstrap")
def bootstrap() -> dict[str, Any]:
    connection = connect()
    try:
        with request_performance_stage("user_lookup_ms"):
            owner = current_user(connection)
        with request_performance_stage("materials_ms"):
            materials = bootstrap_material_payloads(connection, rows(connection, """
                SELECT * FROM materials
                WHERE status NOT IN ('archived', 'deleted')
                  AND ((owner_id = ? AND COALESCE(is_public_snapshot, 0) = 0)
                       OR (COALESCE(is_public_snapshot, 0) = 1
                           AND visibility = 'public' AND status = 'published'))
                ORDER BY CASE WHEN owner_id = ? AND COALESCE(is_public_snapshot, 0) = 0 THEN 0 ELSE 1 END,
                         updated_at DESC
            """, (OWNER_ID, OWNER_ID)))
        with request_performance_stage("other_db_ms"):
            source_rows = rows(connection, "SELECT * FROM sources WHERE owner_id = ? AND status != 'archived' ORDER BY created_at DESC", (OWNER_ID,))
            providers = rows(connection, "SELECT id, owner_id, label, provider_type, model, base_url, key_present, is_demo, enabled, timeout_seconds, thinking_mode, reasoning_effort, api_style, created_at, connection_status, last_test_at, last_error FROM provider_profiles WHERE owner_id = ? AND is_demo = 0 ORDER BY created_at", (OWNER_ID,))
            terms = [term_payload(item) for item in rows(connection, "SELECT * FROM terms WHERE owner_id = ? AND archived = 0 ORDER BY updated_at DESC, created_at DESC", (OWNER_ID,))]
        with request_performance_stage("translations_ms"):
            translations = translation_payloads(connection, rows(connection, """
                SELECT * FROM translation_records WHERE owner_id = ? AND archived = 0
                  AND COALESCE(is_public_snapshot, 0) = 0
                ORDER BY updated_at DESC, created_at DESC""", (OWNER_ID,)))
        with request_performance_stage("reviews_query_ms"):
            reviews = rows(connection, "SELECT * FROM review_items WHERE owner_id = ? AND merged_into IS NULL AND archived = 0 ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'learning' THEN 1 WHEN 'mastered' THEN 2 ELSE 3 END, next_review_at", (OWNER_ID,))
            events_by_review = {str(review["id"]): [] for review in reviews}
            if reviews:
                review_ids = [str(review["id"]) for review in reviews]
                placeholders = ", ".join("?" for _ in review_ids)
                for event in rows(
                    connection,
                    f"""SELECT * FROM review_events
                    WHERE review_item_id IN ({placeholders})
                    ORDER BY review_item_id, created_at DESC""",
                    tuple(review_ids),
                ):
                    events_by_review[str(event["review_item_id"])].append(event)
            for review in reviews:
                review["events"] = events_by_review[str(review["id"])]
        with request_performance_stage("settings_ms"):
            if owner and owner.get("role") in {"admin", "owner"}:
                prompts = rows(connection, """
                    SELECT id, owner_id, name, version, body, is_system, purpose, parent_id, is_default,
                           created_at, updated_at, scope, language_pair, status, supersedes_id
                    FROM prompt_templates WHERE scope = 'official' OR owner_id = ?
                    ORDER BY purpose, language_pair, scope DESC, status DESC, created_at DESC
                """, (OWNER_ID,))
            else:
                prompts = rows(connection, """
                    SELECT id, owner_id, name, version, body, is_system, purpose, parent_id, is_default,
                           created_at, updated_at, scope, language_pair, status, supersedes_id
                    FROM prompt_templates
                    WHERE (scope = 'official' AND status = 'current') OR (scope = 'custom' AND owner_id = ?)
                    ORDER BY purpose, language_pair, scope DESC, created_at DESC
                """, (OWNER_ID,))
            subscriptions = rows(connection, "SELECT * FROM subscriptions WHERE owner_id = ? ORDER BY created_at DESC", (OWNER_ID,))
            pending_counts_by_subscription = {
                str(subscription["id"]): 0 for subscription in subscriptions
            }
            if subscriptions:
                subscription_ids = [str(subscription["id"]) for subscription in subscriptions]
                subscription_placeholders = ", ".join(
                    "?" for _ in subscription_ids
                )
                for item in rows(
                    connection,
                    f"""SELECT subscription_id, COUNT(*) AS pending_count
                    FROM subscription_items
                    WHERE subscription_id IN ({subscription_placeholders})
                      AND status = 'pending_review'
                    GROUP BY subscription_id""",
                    tuple(subscription_ids),
                ):
                    pending_counts_by_subscription[str(item["subscription_id"])] = int(
                        item["pending_count"]
                    )
            for subscription in subscriptions:
                subscription["pending_count"] = pending_counts_by_subscription[
                    str(subscription["id"])
                ]
            subscription_items = rows(connection, "SELECT * FROM subscription_items WHERE owner_id = ? AND status = 'pending_review' ORDER BY created_at DESC LIMIT 30", (OWNER_ID,))
            recent_runs = rows(connection, """
                SELECT evaluation_runs.* FROM evaluation_runs
                JOIN attempts ON attempts.id = evaluation_runs.attempt_id
                WHERE attempts.owner_id = ? ORDER BY evaluation_runs.created_at DESC LIMIT 8
            """, (OWNER_ID,))
            results_by_run = {str(run["id"]): [] for run in recent_runs}
            if recent_runs:
                run_ids = [str(run["id"]) for run in recent_runs]
                run_placeholders = ", ".join("?" for _ in run_ids)
                for result in rows(
                    connection,
                    f"""SELECT * FROM model_results
                    WHERE evaluation_run_id IN ({run_placeholders})""",
                    tuple(run_ids),
                ):
                    results_by_run[str(result["evaluation_run_id"])].append(result)
            for run in recent_runs:
                run["results"] = results_by_run[str(run["id"])]
    finally:
        connection.close()
    payload = {"owner": owner or {"id": CURRENT_OWNER_ID.get(), "display_name": "本地用户", "role": "learner"}, "materials": materials, "sources": source_rows, "providers": providers, "terms": terms, "translations": translations, "reviewItems": reviews, "prompts": prompts, "subscriptions": subscriptions, "subscriptionItems": subscription_items, "recentRuns": recent_runs}
    mark_response_payload_ready()
    return payload


def public_material_payload(connection: sqlite3.Connection, material: dict[str, Any]) -> dict[str, Any]:
    revision = row(connection, "SELECT id, version, text, created_at FROM material_revisions WHERE id = ?", (material.get("current_revision_id"),))
    references = rows(
        connection,
        """SELECT id, source_label, text, verification_status, updated_at
        FROM reference_translations WHERE material_id = ? AND archived = 0
          AND visibility = 'public' AND status = 'published'
          AND verification_status = 'verified'
          AND COALESCE(is_public_snapshot, 0) = 1 ORDER BY updated_at DESC""",
        (material["id"],),
    )
    return {
        "id": material["id"],
        "title": material["title"],
        "topic": material.get("topic"),
        "difficulty": material.get("difficulty"),
        "catti_type": material.get("catti_type"),
        "language_pair": material.get("language_pair"),
        "source_url": material.get("source_url"),
        "updated_at": material.get("updated_at"),
        "revision": revision,
        "references": references,
    }


def public_material_summary(material: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": material["id"],
        "title": material["title"],
        "topic": material.get("topic"),
        "difficulty": material.get("difficulty"),
        "catti_type": material.get("catti_type"),
        "language_pair": material.get("language_pair"),
        "source_url": material.get("source_url"),
        "updated_at": material.get("updated_at"),
    }


@app.get("/api/v1/public/materials")
def list_public_materials() -> dict[str, Any]:
    connection = connect()
    if not platform_settings(connection)["anonymous_library_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="公共资料浏览当前已暂停")
    materials = rows(
        connection,
        """SELECT materials.* FROM materials
        JOIN public_content_records ON public_content_records.public_resource_id = materials.id
        WHERE materials.visibility = 'public' AND materials.status = 'published'
          AND COALESCE(materials.is_public_snapshot, 0) = 1
          AND public_content_records.public_resource_type = 'material'
          AND public_content_records.status = 'published'
        ORDER BY materials.updated_at DESC""",
    )
    result = [public_material_summary(material) for material in materials]
    connection.close()
    return {"items": result, "total": len(result)}


@app.get("/api/v1/public/materials/{material_id}")
def get_public_material(material_id: str) -> dict[str, Any]:
    connection = connect()
    if not platform_settings(connection)["anonymous_library_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="公共资料浏览当前已暂停")
    material = row(
        connection,
        """SELECT materials.* FROM materials
        JOIN public_content_records ON public_content_records.public_resource_id = materials.id
        WHERE (materials.id = ? OR public_content_records.id = ?
               OR public_content_records.resource_id = ?)
          AND materials.visibility = 'public' AND materials.status = 'published'
          AND COALESCE(materials.is_public_snapshot, 0) = 1
          AND public_content_records.public_resource_type = 'material'
          AND public_content_records.status = 'published'
        ORDER BY public_content_records.created_at DESC LIMIT 1""",
        (material_id, material_id, material_id),
    )
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到公共材料")
    result = public_material_payload(connection, material)
    connection.close()
    return result


def public_translation_payload(
    connection: sqlite3.Connection, translation: dict[str, Any]
) -> dict[str, Any]:
    revision = row(
        connection,
        """SELECT text, answer_mode FROM translation_revisions
        WHERE id = ?""",
        (translation.get("current_translation_revision_id"),),
    ) or row(
        connection,
        """SELECT text, answer_mode FROM translation_revisions
        WHERE translation_id = ? ORDER BY version DESC LIMIT 1""",
        (translation["id"],),
    ) or {}
    source_text, source_title, _ = recovered_translation_source_snapshot(
        connection, translation
    )
    return {
        "id": translation["id"],
        "title": translation.get("title"),
        "category": translation.get("category"),
        "tags": snapshot_tags(translation.get("tags_json")),
        "source_label": translation.get("source_label"),
        "source_title": source_title,
        "source_text": source_text,
        "translation_text": revision.get("text") or translation.get("text"),
        "text": revision.get("text") or translation.get("text"),
        "answer_mode": revision.get("answer_mode") or translation.get("answer_mode") or "full",
        "updated_at": translation.get("updated_at"),
        "public_content_id": translation.get("public_content_id"),
    }


@app.get("/api/v1/public/translations")
def list_public_translations() -> dict[str, Any]:
    connection = connect()
    if not platform_settings(connection)["anonymous_library_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="公共译文浏览当前已暂停")
    translations = rows(
        connection,
        """SELECT translation_records.* FROM translation_records
        JOIN public_content_records
          ON public_content_records.public_resource_id = translation_records.id
        WHERE translation_records.visibility = 'public'
          AND translation_records.status = 'published'
          AND translation_records.archived = 0
          AND COALESCE(translation_records.is_public_snapshot, 0) = 1
          AND public_content_records.public_resource_type = 'translation'
          AND public_content_records.status = 'published'
        ORDER BY translation_records.updated_at DESC""",
    )
    result = [public_translation_payload(connection, item) for item in translations]
    connection.close()
    return {"items": result, "total": len(result)}


@app.get("/api/v1/public/translations/{translation_id}")
def get_public_translation(translation_id: str) -> dict[str, Any]:
    connection = connect()
    if not platform_settings(connection)["anonymous_library_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="公共译文浏览当前已暂停")
    translation = row(
        connection,
        """SELECT translation_records.* FROM translation_records
        JOIN public_content_records
          ON public_content_records.public_resource_id = translation_records.id
        WHERE (translation_records.id = ? OR public_content_records.id = ?
               OR public_content_records.resource_id = ?)
          AND translation_records.visibility = 'public'
          AND translation_records.status = 'published'
          AND translation_records.archived = 0
          AND COALESCE(translation_records.is_public_snapshot, 0) = 1
          AND public_content_records.public_resource_type = 'translation'
          AND public_content_records.status = 'published'
        ORDER BY public_content_records.created_at DESC LIMIT 1""",
        (translation_id, translation_id, translation_id),
    )
    if not translation:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到公共译文")
    result = public_translation_payload(connection, translation)
    connection.close()
    return result


def admin_user_metadata_counts(
    connection: sqlite3.Connection, user_ids: list[str]
) -> dict[str, dict[str, int]]:
    """Return all admin list counters with fixed query count, not 5 per user."""

    counts = {
        user_id: {
            "private_material_count": 0,
            "submission_count": 0,
            "published_content_count": 0,
            "translation_count": 0,
            "evaluation_count": 0,
        }
        for user_id in user_ids
    }
    if not user_ids:
        return counts
    placeholders = ", ".join("?" for _ in user_ids)
    aggregates = (
        (
            "private_material_count",
            f"""SELECT owner_id, COUNT(*) AS count FROM materials
            WHERE owner_id IN ({placeholders}) AND visibility = 'private'
              AND status != 'archived' GROUP BY owner_id""",
        ),
        (
            "submission_count",
            f"SELECT owner_id, COUNT(*) AS count FROM submissions WHERE owner_id IN ({placeholders}) GROUP BY owner_id",
        ),
        (
            "published_content_count",
            f"""SELECT owner_id, COUNT(*) AS count FROM materials
            WHERE owner_id IN ({placeholders}) AND visibility = 'public'
              AND status = 'published' GROUP BY owner_id""",
        ),
        (
            "translation_count",
            f"""SELECT owner_id, COUNT(*) AS count FROM translation_records
            WHERE owner_id IN ({placeholders}) AND archived = 0 GROUP BY owner_id""",
        ),
        (
            "evaluation_count",
            f"SELECT owner_id, COUNT(*) AS count FROM attempts WHERE owner_id IN ({placeholders}) GROUP BY owner_id",
        ),
    )
    for field, query in aggregates:
        for item in rows(connection, query, tuple(user_ids)):
            counts[str(item["owner_id"])][field] = int(item["count"])
    return counts


def admin_user_metadata(
    connection: sqlite3.Connection,
    user: dict[str, Any],
    counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    if counts is None:
        counts = {
            "private_material_count": connection.execute(
                "SELECT COUNT(*) FROM materials WHERE owner_id = ? AND visibility = 'private' AND status != 'archived'",
                (user["id"],),
            ).fetchone()[0],
            "submission_count": connection.execute(
                "SELECT COUNT(*) FROM submissions WHERE owner_id = ?",
                (user["id"],),
            ).fetchone()[0],
            "published_content_count": connection.execute(
                "SELECT COUNT(*) FROM materials WHERE owner_id = ? AND visibility = 'public' AND status = 'published'",
                (user["id"],),
            ).fetchone()[0],
            "translation_count": connection.execute(
                "SELECT COUNT(*) FROM translation_records WHERE owner_id = ? AND archived = 0",
                (user["id"],),
            ).fetchone()[0],
            "evaluation_count": connection.execute(
                "SELECT COUNT(*) FROM attempts WHERE owner_id = ?",
                (user["id"],),
            ).fetchone()[0],
        }
    return {
        **public_user(user),
        "updated_at": user.get("updated_at"),
        "private_material_count": int(counts["private_material_count"]),
        "submission_count": int(counts["submission_count"]),
        "published_content_count": int(counts["published_content_count"]),
        "translation_count": int(counts["translation_count"]),
        "evaluation_count": int(counts["evaluation_count"]),
    }


@app.get("/api/v1/admin/users")
def list_admin_users(query: str = "", role: str = "", status: str = "") -> dict[str, Any]:
    require_permission("users.read_metadata")
    with request_performance_stage("users_query_ms"):
        connection = connect()
        try:
            users = rows(connection, """
                SELECT id, display_name, role, created_at, email, is_active,
                       username, avatar_key, status, email_verified,
                       last_login_at, updated_at
                FROM users ORDER BY created_at DESC""")
            normalized = query.strip().lower()
            filtered = [
                user
                for user in users
                if (not normalized or normalized in str(user.get("email") or "").lower() or normalized in str(user.get("username") or "").lower() or normalized in str(user.get("display_name") or "").lower())
                and (not role or user.get("role") == role)
                and (not status or user.get("status") == status)
            ]
            counts_by_user = admin_user_metadata_counts(
                connection, [str(user["id"]) for user in filtered]
            )
            result = [
                admin_user_metadata(
                    connection, user, counts_by_user[str(user["id"])]
                )
                for user in filtered
            ]
        finally:
            connection.close()
    payload = {"items": result, "total": len(result)}
    mark_response_payload_ready()
    return payload


@app.get("/api/v1/admin/users/{user_id}")
def get_admin_user(user_id: str) -> dict[str, Any]:
    require_permission("users.read_metadata")
    connection = connect()
    user = row(connection, "SELECT * FROM users WHERE id = ?", (user_id,))
    if not user:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到用户")
    result = admin_user_metadata(connection, user)
    connection.close()
    return result


@app.patch("/api/v1/admin/users/{user_id}")
def update_admin_user(user_id: str, payload: AdminUserUpdateInput, request: Request) -> dict[str, Any]:
    actor = require_permission("users.manage_roles")
    connection = connect()
    lock_user_role_updates(connection)
    target = row(connection, "SELECT * FROM users WHERE id = ?", (user_id,))
    if not target:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到用户")
    if not can_assign_role(actor["role"], payload.role):
        connection.close()
        raise HTTPException(status_code=403, detail="只有 Owner 可以授予或撤销管理员权限")
    if target["role"] in {"admin", "owner"} and actor["role"] != "owner":
        connection.close()
        raise HTTPException(status_code=403, detail="只有 Owner 可以管理管理员账号")
    removes_owner = target["role"] == "owner" and (payload.role != "owner" or payload.status != "active")
    if removes_owner:
        owner_count = connection.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'owner' AND status = 'active' AND is_active = 1"
        ).fetchone()[0]
        if owner_count <= 1:
            connection.close()
            raise HTTPException(
                status_code=409,
                detail={"code": "last_owner_protected", "message": "系统必须保留至少一个可用的 Owner"},
            )
    before = public_user(target)
    changed_at = now()
    connection.execute(
        "UPDATE users SET role = ?, status = ?, is_active = ?, updated_at = ? WHERE id = ?",
        (payload.role, payload.status, 1 if payload.status == "active" else 0, changed_at, user_id),
    )
    if payload.status != "active":
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    updated = row(connection, "SELECT * FROM users WHERE id = ?", (user_id,)) or target
    audit_log(
        connection,
        "user.role_or_status_changed",
        "user",
        user_id,
        payload.reason,
        before=before,
        after=public_user(updated),
        request_id=request_id_for(request),
    )
    connection.commit()
    result = admin_user_metadata(connection, updated)
    connection.close()
    return result


@app.get("/api/v1/admin/audit")
def list_audit_logs(action: str = "", target_type: str = "", limit: int = 200) -> dict[str, Any]:
    require_permission("audit.read")
    connection = connect()
    logs = rows(connection, "SELECT * FROM audit_logs ORDER BY created_at DESC LIMIT ?", (min(max(limit, 1), 500),))
    connection.close()
    filtered = [
        item for item in logs
        if (not action or item["action"] == action)
        and (not target_type or item["target_type"] == target_type)
    ]
    return {"items": filtered, "total": len(filtered)}


@app.patch("/api/v1/admin/audit/{audit_id}")
@app.delete("/api/v1/admin/audit/{audit_id}")
def reject_audit_log_mutation(audit_id: str) -> None:
    require_permission("audit.read")
    raise HTTPException(status_code=405, detail="Audit logs are immutable")


CONTENT_SNAPSHOT_FIELDS: dict[str, tuple[str, ...]] = {
    "material": (
        "id",
        "title",
        "text",
        "revision_version",
        "topic",
        "language_pair",
        "source_url",
    ),
    # Keep lifecycle timestamps, publication state, and evaluation linkage out
    # of the approval contract. They can change without changing public text.
    "translation": (
        "id",
        "owner_id",
        "material_id",
        "revision_id",
        "title",
        "text",
        "category",
        "tags_json",
        "source_label",
        "answer_mode",
    ),
    "reference": (
        "id",
        "owner_id",
        "material_id",
        "revision_id",
        "text",
        "source_label",
        "source_url",
        "kind",
        "generation_result_id",
    ),
    "source": (
        "id",
        "owner_id",
        "name",
        "kind",
        "base_url",
        "trust_level",
        "fetch_mode",
        "rights_status",
        "notes",
    ),
}


def normalize_content_snapshot(
    resource_type: str, snapshot: dict[str, Any] | None
) -> dict[str, Any]:
    """Normalize current and legacy snapshots to the public content contract."""
    if not isinstance(snapshot, dict):
        return {}
    defaults = {"tags_json": "[]", "answer_mode": "full"}
    normalized: dict[str, Any] = {}
    for field in CONTENT_SNAPSHOT_FIELDS.get(resource_type, ()):
        value = snapshot.get(field, defaults.get(field))
        if field == "tags_json":
            if value is None:
                value = "[]"
            elif not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                try:
                    value = json.dumps(
                        json.loads(value), ensure_ascii=False, sort_keys=True
                    )
                except (TypeError, json.JSONDecodeError):
                    pass
        normalized[field] = value
    return normalized


def latest_submission_for_resource(
    connection: Any, resource_type: str, resource_id: str
) -> dict[str, Any] | None:
    """Return the newest submission, including a newer pending/withdrawn one."""
    return row(
        connection,
        """SELECT * FROM submissions
        WHERE resource_type = ? AND resource_id = ?
        ORDER BY created_at DESC, id DESC LIMIT 1""",
        (resource_type, resource_id),
    )


SUBMISSION_RESOURCE_TYPES = frozenset({"material", "translation", "reference"})


def snapshot_text(value: Any, *, required: bool = False) -> str | None:
    """Return a normalised public text field without leaking implementation data."""

    text = str(value or "").strip()
    if text:
        return text
    return "" if required else None


def snapshot_tags(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            value = [value]
    if not isinstance(value, list):
        return []
    tags: list[str] = []
    for item in value:
        tag = str(item or "").strip()
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:60]


def canonical_submission_snapshot(
    resource_type: str, snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Keep exactly the frozen, displayable fields used by moderation/publication."""

    if resource_type == "material":
        return {
            "kind": "material",
            "title": snapshot_text(snapshot.get("title"), required=True),
            "text": snapshot_text(snapshot.get("text"), required=True),
            "topic": snapshot_text(snapshot.get("topic")),
            "difficulty": snapshot_text(snapshot.get("difficulty")),
            "catti_type": snapshot_text(snapshot.get("catti_type")),
            "language_pair": snapshot_text(snapshot.get("language_pair")) or "ja-zh",
            "source_url": snapshot_text(snapshot.get("source_url")),
        }
    if resource_type == "translation":
        return {
            "kind": "translation",
            "title": snapshot_text(snapshot.get("title"), required=True),
            "source_title": snapshot_text(snapshot.get("source_title")),
            "source_text": snapshot_text(snapshot.get("source_text"), required=True),
            "translation_text": snapshot_text(
                snapshot.get("translation_text"), required=True
            ),
            "category": snapshot_text(snapshot.get("category")),
            "tags": snapshot_tags(snapshot.get("tags")),
            "source_label": snapshot_text(snapshot.get("source_label")),
            "answer_mode": snapshot_text(snapshot.get("answer_mode")) or "full",
            "language_pair": snapshot_text(snapshot.get("language_pair")),
        }
    if resource_type == "reference":
        return {
            "kind": "reference",
            "title": snapshot_text(snapshot.get("title"), required=True),
            "source_text": snapshot_text(snapshot.get("source_text"), required=True),
            "reference_text": snapshot_text(snapshot.get("reference_text"), required=True),
            "topic": snapshot_text(snapshot.get("topic")),
            "difficulty": snapshot_text(snapshot.get("difficulty")),
            "catti_type": snapshot_text(snapshot.get("catti_type")),
            "language_pair": snapshot_text(snapshot.get("language_pair")) or "ja-zh",
            "source_url": snapshot_text(snapshot.get("source_url")),
            "source_label": snapshot_text(snapshot.get("source_label")),
        }
    raise HTTPException(status_code=422, detail="不支持的投稿类型")


def submission_snapshot(
    connection: sqlite3.Connection, resource_type: str, resource_id: str
) -> dict[str, Any] | None:
    """Read a private resource once and turn it into a safe frozen submission copy."""

    if resource_type == "material":
        material = row(
            connection,
            """SELECT * FROM materials
            WHERE id = ? AND owner_id = ? AND status NOT IN ('archived', 'deleted')
              AND COALESCE(is_public_snapshot, 0) = 0""",
            (resource_id, OWNER_ID),
        )
        if not material:
            return None
        revision = row(
            connection,
            "SELECT text FROM material_revisions WHERE id = ?",
            (material.get("current_revision_id"),),
        ) or {}
        return canonical_submission_snapshot(
            "material",
            {
                "title": material.get("title"),
                "text": revision.get("text"),
                "topic": material.get("topic"),
                "difficulty": material.get("difficulty"),
                "catti_type": material.get("catti_type"),
                "language_pair": material.get("language_pair"),
                "source_url": material.get("source_url"),
            },
        )
    if resource_type == "translation":
        translation = row(
            connection,
            """SELECT * FROM translation_records
            WHERE id = ? AND owner_id = ? AND archived = 0
              AND COALESCE(is_public_snapshot, 0) = 0""",
            (resource_id, OWNER_ID),
        )
        if not translation:
            return None
        source_text, source_title, _ = recovered_translation_source_snapshot(
            connection, translation
        )
        current = row(
            connection,
            """SELECT text, answer_mode FROM translation_revisions
            WHERE id = ?""",
            (translation.get("current_translation_revision_id"),),
        ) or row(
            connection,
            """SELECT text, answer_mode FROM translation_revisions
            WHERE translation_id = ? ORDER BY version DESC LIMIT 1""",
            (translation["id"],),
        ) or {}
        material = (
            row(
                connection,
                "SELECT language_pair FROM materials WHERE id = ?",
                (translation.get("material_id"),),
            )
            if translation.get("material_id")
            else None
        )
        return canonical_submission_snapshot(
            "translation",
            {
                "title": translation.get("title"),
                "source_title": source_title,
                "source_text": source_text,
                "translation_text": current.get("text") or translation.get("text"),
                "category": translation.get("category"),
                "tags": translation.get("tags_json"),
                "source_label": translation.get("source_label"),
                "answer_mode": current.get("answer_mode") or translation.get("answer_mode"),
                "language_pair": (material or {}).get("language_pair"),
            },
        )
    if resource_type == "reference":
        reference = row(
            connection,
            """SELECT * FROM reference_translations
            WHERE id = ? AND owner_id = ? AND archived = 0
              AND COALESCE(is_public_snapshot, 0) = 0""",
            (resource_id, OWNER_ID),
        )
        if not reference:
            return None
        material = row(
            connection,
            """SELECT * FROM materials
            WHERE id = ? AND owner_id = ? AND status NOT IN ('archived', 'deleted')
              AND COALESCE(is_public_snapshot, 0) = 0""",
            (reference.get("material_id"), OWNER_ID),
        )
        if not material:
            return None
        revision = row(
            connection,
            "SELECT text FROM material_revisions WHERE id = ?",
            (reference.get("revision_id") or material.get("current_revision_id"),),
        ) or {}
        reference_content = reference_payload(connection, reference)
        return canonical_submission_snapshot(
            "reference",
            {
                "title": material.get("title"),
                "source_text": revision.get("text"),
                "reference_text": reference_content.get("text"),
                "topic": material.get("topic"),
                "difficulty": material.get("difficulty"),
                "catti_type": material.get("catti_type"),
                "language_pair": material.get("language_pair"),
                "source_url": material.get("source_url"),
                "source_label": reference.get("source_label"),
            },
        )
    return None


def apply_submission_snapshot_override(
    resource_type: str,
    snapshot: dict[str, Any],
    override: SubmissionSnapshotOverride | None,
) -> dict[str, Any]:
    """Overlay only whitelisted editor values then re-normalise the frozen copy."""

    if override is None:
        return canonical_submission_snapshot(resource_type, snapshot)
    values = override.model_dump(exclude_none=True)
    merged = dict(snapshot)
    if resource_type == "material":
        allowed = {
            "title", "text", "topic", "difficulty", "catti_type",
            "language_pair", "source_url",
        }
        if "source_text" in values and "text" not in values:
            values["text"] = values["source_text"]
    elif resource_type == "translation":
        allowed = {
            "title", "source_title", "source_text", "translation_text",
            "category", "tags", "source_label", "answer_mode", "language_pair",
        }
        if "text" in values and "translation_text" not in values:
            values["translation_text"] = values["text"]
    else:
        allowed = {
            "title", "source_text", "reference_text", "topic", "difficulty",
            "catti_type", "language_pair", "source_url", "source_label",
        }
        if "text" in values and "reference_text" not in values:
            values["reference_text"] = values["text"]
    for key, value in values.items():
        if key in allowed:
            merged[key] = value
    return canonical_submission_snapshot(resource_type, merged)


def validate_submission_snapshot(
    resource_type: str, snapshot: dict[str, Any]
) -> dict[str, Any]:
    required_by_type = {
        "material": ("title", "text"),
        "translation": ("title", "source_text", "translation_text"),
        "reference": ("title", "source_text", "reference_text"),
    }
    missing = [
        field
        for field in required_by_type[resource_type]
        if not str(snapshot.get(field) or "").strip()
    ]
    if missing:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "submission_snapshot_incomplete",
                "message": "投稿前请补齐标题及必要的原文/译文内容",
                "fields": missing,
            },
        )
    return snapshot


def publication_snapshot(
    connection: Any, resource_type: str, resource_id: str
) -> dict[str, Any] | None:
    if resource_type == "material":
        material = row(
            connection,
            "SELECT * FROM materials WHERE id = ? AND status != 'archived'",
            (resource_id,),
        )
        if not material:
            return None
        revision = row(
            connection,
            "SELECT text, version FROM material_revisions WHERE id = ?",
            (material.get("current_revision_id"),),
        ) or {}
        return normalize_content_snapshot(
            "material",
            {
                "id": material["id"],
                "title": material["title"],
                "text": revision.get("text", ""),
                "revision_version": revision.get("version"),
                "topic": material.get("topic"),
                "language_pair": material.get("language_pair"),
                "source_url": material.get("source_url"),
            },
        )
    table_map = {
        "translation": ("translation_records", "archived = 0"),
        "reference": ("reference_translations", "archived = 0"),
        "source": ("sources", "status != 'archived'"),
    }
    config = table_map.get(resource_type)
    if not config:
        return None
    table, predicate = config
    item = row(
        connection,
        f"SELECT * FROM {table} WHERE id = ? AND {predicate}",
        (resource_id,),
    )
    return normalize_content_snapshot(resource_type, item) if item else None


def require_approved_current_snapshot(
    connection: Any, resource_type: str, resource_id: str
) -> dict[str, Any]:
    latest = latest_submission_for_resource(connection, resource_type, resource_id)
    if not latest or latest.get("status") != "approved":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "approved_submission_required",
                "message": "公共发布前必须先通过投稿快照审核",
            },
        )
    try:
        approved_snapshot = json.loads(latest.get("snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        approved_snapshot = {}
    current_snapshot = publication_snapshot(connection, resource_type, resource_id)
    if not current_snapshot or normalize_content_snapshot(
        resource_type, approved_snapshot
    ) != normalize_content_snapshot(resource_type, current_snapshot):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "approved_snapshot_changed",
                "message": "内容在审核后发生变化，请重新投稿并审核当前版本",
            },
        )
    return latest


def begin_content_publication_write(
    connection: Any, resource_type: str, resource_id: str
) -> None:
    """Serialize snapshot validation, publication, and concurrent edits."""
    table = {
        "material": "materials",
        "translation": "translation_records",
        "reference": "reference_translations",
        "source": "sources",
    }.get(resource_type)
    if table is None:
        raise ValueError("Unsupported publication resource type")
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        connection.execute(
            f"SELECT id FROM {table} WHERE id = ? FOR UPDATE", (resource_id,)
        ).fetchone()
    else:
        connection.execute("BEGIN IMMEDIATE")


def submission_payload(item: dict[str, Any]) -> dict[str, Any]:
    result = dict(item)
    try:
        result["snapshot"] = json.loads(result.pop("snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        result["snapshot"] = {}
    snapshot = result["snapshot"]
    result["review"] = {
        "title": snapshot.get("title") or "未命名投稿",
        "resource_type": result.get("resource_type"),
        "metadata": {
            key: snapshot.get(key)
            for key in (
                "topic",
                "category",
                "difficulty",
                "catti_type",
                "language_pair",
                "source_label",
                "tags",
            )
            if snapshot.get(key) not in (None, "", [])
        },
        "snapshot": snapshot,
    }
    return result


def public_content_record_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    try:
        snapshot = json.loads(record.get("snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        snapshot = {}
    return snapshot if isinstance(snapshot, dict) else {}


def public_content_record_payload(record: dict[str, Any]) -> dict[str, Any]:
    snapshot = public_content_record_snapshot(record)
    result = {
        key: record.get(key)
        for key in (
            "id",
            "submission_id",
            "owner_id",
            "resource_type",
            "resource_id",
            "public_resource_type",
            "public_resource_id",
            "title",
            "topic",
            "language_pair",
            "visibility",
            "status",
            "created_at",
            "updated_at",
            "published_at",
            "deleted_at",
        )
    }
    result["origin_resource_type"] = record.get("resource_type")
    # The management UI works with inventory buckets, not the originating
    # private object type.  A reference submission becomes a material item.
    result["resource_type"] = f"{record.get('public_resource_type')}s"
    result["has_reference"] = record.get("resource_type") == "reference"
    result["snapshot"] = snapshot
    return result


def find_public_content_record(
    connection: sqlite3.Connection, resource_id: str, *, include_deleted: bool = False
) -> dict[str, Any] | None:
    """Resolve a public inventory item by inventory id, public clone id, or legacy source id."""

    predicate = "" if include_deleted else "AND status IN ('draft', 'published')"
    return row(
        connection,
        f"""SELECT * FROM public_content_records
        WHERE (id = ? OR public_resource_id = ? OR resource_id = ?) {predicate}
        ORDER BY created_at DESC, id DESC LIMIT 1""",
        (resource_id, resource_id, resource_id),
    )


def create_public_material_snapshot(
    connection: sqlite3.Connection,
    *,
    content_id: str,
    owner_id: str,
    snapshot: dict[str, Any],
    reference_text: str | None = None,
    reference_label: str | None = None,
) -> tuple[str, str | None]:
    """Create an independent material copy which can safely outlive private rows."""

    material_id = identifier("public_material")
    revision_id = identifier("public_revision")
    created = now()
    source_text = str(snapshot.get("text") or snapshot.get("source_text") or "")
    connection.execute(
        """INSERT INTO materials
        (id, owner_id, source_id, title, topic, difficulty, catti_type,
         language_pair, visibility, status, source_url, content_hash,
         current_revision_id, created_at, updated_at, is_public_snapshot,
         public_content_id)
        VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'private', 'draft', ?, ?, ?, ?, ?, 1, ?)""",
        (
            material_id,
            owner_id,
            str(snapshot.get("title") or "未命名资料"),
            snapshot.get("topic"),
            str(snapshot.get("difficulty") or "未分类"),
            str(snapshot.get("catti_type") or "日译中"),
            str(snapshot.get("language_pair") or "ja-zh"),
            snapshot.get("source_url"),
            hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
            revision_id,
            created,
            created,
            content_id,
        ),
    )
    connection.execute(
        """INSERT INTO material_revisions
        (id, material_id, version, text, extraction_method, reason, created_at)
        VALUES (?, ?, 1, ?, 'submission_snapshot', '审核通过的冻结投稿快照', ?)""",
        (revision_id, material_id, source_text, created),
    )
    replace_segments(connection, material_id, revision_id, owner_id, source_text)
    if not reference_text:
        return material_id, None
    reference_id = identifier("public_reference")
    reference_revision_id = identifier("public_reference_revision")
    reference_content = str(reference_text)
    connection.execute(
        """INSERT INTO reference_translations
        (id, material_id, text, source_label, source_url, verification_status,
         created_at, owner_id, kind, generation_result_id, revision_id,
         current_reference_revision_id, visibility, status, archived, updated_at,
         is_public_snapshot, public_content_id)
        VALUES (?, ?, ?, ?, ?, 'verified', ?, ?, 'submission_snapshot', NULL, ?,
                ?, 'private', 'draft', 0, ?, 1, ?)""",
        (
            reference_id,
            material_id,
            reference_content,
            str(reference_label or "已核验参考译文"),
            snapshot.get("source_url"),
            created,
            owner_id,
            revision_id,
            reference_revision_id,
            created,
            content_id,
        ),
    )
    connection.execute(
        """INSERT INTO reference_translation_revisions
        (id, reference_id, owner_id, version, text, segments_json, reason, created_at)
        VALUES (?, ?, ?, 1, ?, ?, '审核通过的冻结投稿快照', ?)""",
        (
            reference_revision_id,
            reference_id,
            owner_id,
            reference_content,
            json.dumps(
                align_reference_segments(connection, revision_id, reference_content),
                ensure_ascii=False,
            ),
            created,
        ),
    )
    return material_id, reference_id


def create_public_translation_snapshot(
    connection: sqlite3.Connection,
    *,
    content_id: str,
    owner_id: str,
    snapshot: dict[str, Any],
) -> str:
    translation_id = identifier("public_translation")
    revision_id = identifier("public_translation_revision")
    created = now()
    translation_text = str(snapshot.get("translation_text") or "")
    connection.execute(
        """INSERT INTO translation_records
        (id, owner_id, material_id, revision_id, attempt_id, title, text, category,
         tags_json, source_label, visibility, status, archived, source_snapshot,
         source_title_snapshot, is_public_snapshot, public_content_id, created_at,
         updated_at, answer_mode)
        VALUES (?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?, 'private', 'draft', 0,
                ?, ?, 1, ?, ?, ?, ?)""",
        (
            translation_id,
            owner_id,
            str(snapshot.get("title") or "未命名译文"),
            translation_text,
            str(snapshot.get("category") or "未分类"),
            json.dumps(snapshot_tags(snapshot.get("tags")), ensure_ascii=False),
            snapshot.get("source_label"),
            str(snapshot.get("source_text") or ""),
            snapshot.get("source_title") or snapshot.get("title"),
            content_id,
            created,
            created,
            str(snapshot.get("answer_mode") or "full"),
        ),
    )
    connection.execute(
        """INSERT INTO translation_revisions
        (id, translation_id, owner_id, version, text, answer_mode,
         segment_translations_json, attempt_id, reason, created_at)
        VALUES (?, ?, ?, 1, ?, ?, '[]', NULL, '审核通过的冻结投稿快照', ?)""",
        (
            revision_id,
            translation_id,
            owner_id,
            translation_text,
            str(snapshot.get("answer_mode") or "full"),
            created,
        ),
    )
    connection.execute(
        """UPDATE translation_records SET current_translation_revision_id = ?
        WHERE id = ?""",
        (revision_id, translation_id),
    )
    return translation_id


def create_public_content_record_from_submission(
    connection: sqlite3.Connection, submission: dict[str, Any]
) -> dict[str, Any]:
    existing = row(
        connection,
        "SELECT * FROM public_content_records WHERE submission_id = ?",
        (submission["id"],),
    )
    if existing:
        return existing
    resource_type = str(submission.get("resource_type") or "")
    if resource_type not in SUBMISSION_RESOURCE_TYPES:
        raise HTTPException(status_code=422, detail="该历史投稿类型不能进入新版公共内容库")
    snapshot = validate_submission_snapshot(
        resource_type,
        canonical_submission_snapshot(
            resource_type, public_content_record_snapshot(submission)
        ),
    )
    content_id = identifier("public_content")
    if resource_type == "translation":
        public_resource_type = "translation"
        public_resource_id = create_public_translation_snapshot(
            connection,
            content_id=content_id,
            owner_id=str(submission["owner_id"]),
            snapshot=snapshot,
        )
    elif resource_type == "reference":
        # A reference translation is deliberately represented as a material
        # carrying a verified reference, never as a second public translation card.
        public_resource_type = "material"
        public_resource_id, _ = create_public_material_snapshot(
            connection,
            content_id=content_id,
            owner_id=str(submission["owner_id"]),
            snapshot=snapshot,
            reference_text=str(snapshot.get("reference_text") or ""),
            reference_label=snapshot.get("source_label"),
        )
    else:
        public_resource_type = "material"
        public_resource_id, _ = create_public_material_snapshot(
            connection,
            content_id=content_id,
            owner_id=str(submission["owner_id"]),
            snapshot=snapshot,
        )
    created = now()
    connection.execute(
        """INSERT INTO public_content_records
        (id, submission_id, owner_id, resource_type, resource_id,
         public_resource_type, public_resource_id, title, topic, language_pair,
         snapshot_json, visibility, status, created_at, updated_at, published_at,
         deleted_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'private', 'draft', ?, ?, NULL, NULL)""",
        (
            content_id,
            submission["id"],
            submission["owner_id"],
            resource_type,
            submission["resource_id"],
            public_resource_type,
            public_resource_id,
            str(snapshot.get("title") or "未命名投稿"),
            snapshot.get("topic") or snapshot.get("category"),
            snapshot.get("language_pair"),
            json.dumps(snapshot, ensure_ascii=False),
            created,
            created,
        ),
    )
    return row(
        connection, "SELECT * FROM public_content_records WHERE id = ?", (content_id,)
    ) or {}


def set_public_content_record_publication(
    connection: sqlite3.Connection,
    record: dict[str, Any],
    *,
    published: bool,
) -> dict[str, Any]:
    """Publish/unpublish only the public snapshot clone, never its private origin."""

    timestamp = now()
    visibility = "public" if published else "private"
    status = "published" if published else "draft"
    if record["public_resource_type"] == "material":
        material = row(
            connection,
            """SELECT * FROM materials WHERE id = ?
            AND COALESCE(is_public_snapshot, 0) = 1""",
            (record["public_resource_id"],),
        )
        if not material:
            raise HTTPException(status_code=409, detail="公共资料快照已损坏")
        connection.execute(
            """UPDATE materials SET visibility = ?, status = ?, updated_at = ?
            WHERE id = ?""",
            (visibility, status, timestamp, material["id"]),
        )
        connection.execute(
            """UPDATE reference_translations
            SET visibility = ?, status = ?, verification_status = 'verified', updated_at = ?
            WHERE material_id = ? AND COALESCE(is_public_snapshot, 0) = 1
              AND archived = 0""",
            (visibility, status, timestamp, material["id"]),
        )
    elif record["public_resource_type"] == "translation":
        translation = row(
            connection,
            """SELECT * FROM translation_records WHERE id = ?
            AND COALESCE(is_public_snapshot, 0) = 1""",
            (record["public_resource_id"],),
        )
        if not translation:
            raise HTTPException(status_code=409, detail="公共译文快照已损坏")
        connection.execute(
            """UPDATE translation_records SET visibility = ?, status = ?, updated_at = ?
            WHERE id = ?""",
            (visibility, status, timestamp, translation["id"]),
        )
    else:
        raise HTTPException(status_code=409, detail="未知的公共内容快照类型")
    # Keep the two updates separate instead of relying on SQLite's integer
    # truthiness in ``CASE WHEN ?``. PostgreSQL correctly requires a real
    # boolean there, and this explicit form works on both database engines.
    if published:
        connection.execute(
            """UPDATE public_content_records
            SET visibility = ?, status = ?, updated_at = ?, published_at = ?
            WHERE id = ?""",
            (visibility, status, timestamp, timestamp, record["id"]),
        )
    else:
        connection.execute(
            """UPDATE public_content_records
            SET visibility = ?, status = ?, updated_at = ?
            WHERE id = ?""",
            (visibility, status, timestamp, record["id"]),
        )
    return row(
        connection, "SELECT * FROM public_content_records WHERE id = ?", (record["id"],)
    ) or record


def delete_public_content_record(
    connection: sqlite3.Connection, record: dict[str, Any]
) -> dict[str, Any]:
    timestamp = now()
    if record["public_resource_type"] == "material":
        connection.execute(
            """UPDATE materials SET visibility = 'private', status = 'archived',
            updated_at = ? WHERE id = ? AND COALESCE(is_public_snapshot, 0) = 1""",
            (timestamp, record["public_resource_id"]),
        )
        connection.execute(
            """UPDATE reference_translations SET visibility = 'private', status = 'draft',
            archived = 1, updated_at = ? WHERE material_id = ?
              AND COALESCE(is_public_snapshot, 0) = 1""",
            (timestamp, record["public_resource_id"]),
        )
    elif record["public_resource_type"] == "translation":
        connection.execute(
            """UPDATE translation_records SET visibility = 'private', status = 'draft',
            archived = 1, updated_at = ? WHERE id = ?
              AND COALESCE(is_public_snapshot, 0) = 1""",
            (timestamp, record["public_resource_id"]),
        )
    connection.execute(
        """UPDATE public_content_records
        SET visibility = 'private', status = 'deleted', deleted_at = ?, updated_at = ?
        WHERE id = ?""",
        (timestamp, timestamp, record["id"]),
    )
    return row(
        connection, "SELECT * FROM public_content_records WHERE id = ?", (record["id"],)
    ) or record


def supersede_public_content_for_resubmission(
    connection: sqlite3.Connection,
    *,
    owner_id: str,
    resource_type: str,
    resource_id: str,
) -> list[dict[str, Any]]:
    """Retire prior public snapshots when a newer submission takes priority.

    A user may submit a newer version of the same private resource.  Its
    pending/withdrawn state must not silently leave an older approval eligible
    for publication.  The old frozen clone stays in storage for auditability,
    but is removed from the active inventory and public routes.
    """

    records = rows(
        connection,
        """SELECT * FROM public_content_records
        WHERE owner_id = ? AND resource_type = ? AND resource_id = ?
          AND status IN ('draft', 'published')
        ORDER BY created_at DESC, id DESC""",
        (owner_id, resource_type, resource_id),
    )
    timestamp = now()
    for record in records:
        set_public_content_record_publication(connection, record, published=False)
        connection.execute(
            """UPDATE public_content_records
            SET visibility = 'private', status = 'superseded', updated_at = ?
            WHERE id = ?""",
            (timestamp, record["id"]),
        )
    return records


@app.post("/api/v1/submissions")
def create_submission(payload: SubmissionInput, request: Request) -> dict[str, Any]:
    require_permission("submissions.create")
    connection = connect()
    if not platform_settings(connection)["submissions_enabled"]:
        connection.close()
        raise HTTPException(status_code=403, detail="平台当前已暂停内容投稿")
    existing = row(connection, "SELECT * FROM submissions WHERE owner_id = ? AND resource_type = ? AND resource_id = ? AND status = 'pending'", (OWNER_ID, payload.resource_type, payload.resource_id))
    if existing:
        connection.close()
        return submission_payload(existing)
    base_snapshot = submission_snapshot(
        connection, payload.resource_type, payload.resource_id
    )
    if not base_snapshot:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可投稿的内容")
    snapshot = validate_submission_snapshot(
        payload.resource_type,
        apply_submission_snapshot_override(
            payload.resource_type, base_snapshot, payload.snapshot_override
        ),
    )
    submission_id = identifier("submission")
    created = now()
    superseded_records = supersede_public_content_for_resubmission(
        connection,
        owner_id=OWNER_ID,
        resource_type=payload.resource_type,
        resource_id=payload.resource_id,
    )
    connection.execute(
        """INSERT INTO submissions
        (id, owner_id, resource_type, resource_id, snapshot_json, status,
         reviewer_id, decision_reason, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, ?)""",
        (submission_id, OWNER_ID, payload.resource_type, payload.resource_id, json.dumps(snapshot, ensure_ascii=False), created, created),
    )
    for record in superseded_records:
        audit_log(
            connection,
            "content.superseded",
            "public_content",
            record["id"],
            "已提交同一内容的较新投稿版本",
            before={
                "visibility": record.get("visibility"),
                "status": record.get("status"),
            },
            after={"visibility": "private", "status": "superseded"},
            request_id=request_id_for(request),
        )
    connection.commit()
    result = row(connection, "SELECT * FROM submissions WHERE id = ?", (submission_id,)) or {}
    connection.close()
    return submission_payload(result)


@app.get("/api/v1/submissions/mine")
def list_my_submissions(
    status: str = "", page: int = 1, page_size: int = 8
) -> dict[str, Any]:
    require_permission("submissions.create")
    page = max(1, page)
    page_size = min(50, max(1, page_size))
    connection = connect()
    where = """owner_id = ?
        AND resource_type IN ('material', 'translation', 'reference')"""
    parameters: list[Any] = [OWNER_ID]
    if status:
        where += " AND status = ?"
        parameters.append(status)
    total_row = row(
        connection,
        f"SELECT COUNT(*) AS total FROM submissions WHERE {where}",
        tuple(parameters),
    ) or {"total": 0}
    total = int(total_row.get("total") or 0)
    offset = (page - 1) * page_size
    items = rows(
        connection,
        f"""SELECT * FROM submissions WHERE {where}
        ORDER BY created_at DESC LIMIT ? OFFSET ?""",
        (*parameters, page_size, offset),
    )
    connection.close()
    return {
        "items": [submission_payload(item) for item in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


@app.post("/api/v1/submissions/{submission_id}/withdraw")
def withdraw_my_submission(
    submission_id: str, payload: AdminReasonInput, request: Request
) -> dict[str, Any]:
    require_permission("submissions.withdraw_own")
    connection = connect()
    submission = row(
        connection,
        "SELECT * FROM submissions WHERE id = ? AND owner_id = ?",
        (submission_id, OWNER_ID),
    )
    if not submission:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到自己的投稿")
    if submission["status"] != "pending":
        connection.close()
        raise HTTPException(status_code=409, detail="只有待审核投稿可以撤回")
    if not transition_pending_submission(
        connection,
        submission_id,
        status="withdrawn",
        reviewer_id=None,
        reason=payload.reason,
        updated_at=now(),
    ):
        connection.rollback()
        connection.close()
        raise HTTPException(status_code=409, detail="Submission is no longer pending")
    audit_log(
        connection,
        "submission.withdrawn",
        "submission",
        submission_id,
        payload.reason,
        before={"status": "pending"},
        after={"status": "withdrawn"},
        request_id=request_id_for(request),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM submissions WHERE id = ?", (submission_id,)) or submission
    connection.close()
    return submission_payload(result)


@app.get("/api/v1/admin/submissions")
def list_admin_submissions(status: str = "pending", resource_type: str = "") -> dict[str, Any]:
    require_permission("moderation.review")
    connection = connect()
    items = rows(
        connection,
        """SELECT * FROM submissions
        WHERE resource_type IN ('material', 'translation', 'reference')
        ORDER BY created_at DESC""",
    )
    connection.close()
    result = [
        submission_payload(item) for item in items
        if (not status or item["status"] == status)
        and (not resource_type or item["resource_type"] == resource_type)
    ]
    return {"items": result, "total": len(result)}


@app.post("/api/v1/admin/submissions/{submission_id}/decision")
def decide_submission(submission_id: str, payload: SubmissionDecisionInput, request: Request) -> dict[str, Any]:
    require_permission("moderation.review")
    connection = connect()
    submission = row(connection, "SELECT * FROM submissions WHERE id = ?", (submission_id,))
    if not submission:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到投稿")
    if submission["status"] != "pending":
        connection.close()
        raise HTTPException(status_code=409, detail="该投稿已经处理")
    updated_at = now()
    if not transition_pending_submission(
        connection,
        submission_id,
        status=payload.decision,
        reviewer_id=OWNER_ID,
        reason=payload.reason,
        updated_at=updated_at,
    ):
        connection.rollback()
        connection.close()
        raise HTTPException(status_code=409, detail="Submission is no longer pending")
    public_record: dict[str, Any] | None = None
    if payload.decision == "approved":
        try:
            public_record = create_public_content_record_from_submission(
                connection, submission
            )
        except Exception:
            connection.rollback()
            connection.close()
            raise
    audit_log(
        connection,
        f"submission.{payload.decision}",
        "submission",
        submission_id,
        payload.reason,
        before={"status": submission["status"]},
        after={
            "status": payload.decision,
            "public_content_id": (public_record or {}).get("id"),
        },
        request_id=request_id_for(request),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM submissions WHERE id = ?", (submission_id,)) or submission
    connection.close()
    response = submission_payload(result)
    if public_record:
        response["public_content"] = public_content_record_payload(public_record)
    return response


@app.get("/api/v1/admin/dashboard")
def admin_dashboard() -> dict[str, Any]:
    require_permission("users.read_metadata")
    with request_performance_stage("stats_query_ms"):
        connection = connect()
        try:
            users = {item["role"]: item["count"] for item in rows(connection, "SELECT role, COUNT(*) AS count FROM users GROUP BY role")}
            submissions = {item["status"]: item["count"] for item in rows(connection, "SELECT status, COUNT(*) AS count FROM submissions GROUP BY status")}
            jobs = {item["status"]: item["count"] for item in rows(connection, "SELECT status, COUNT(*) AS count FROM processing_tasks GROUP BY status")}
            public_content = connection.execute(
                "SELECT COUNT(*) FROM public_content_records WHERE status = 'published'"
            ).fetchone()[0]
        finally:
            connection.close()
    payload = {"users": users, "submissions": submissions, "jobs": jobs, "public_content": public_content}
    mark_response_payload_ready()
    return payload


def admin_task_metadata(task: dict[str, Any]) -> dict[str, Any]:
    result = dict(task)
    result.pop("payload_json", None)
    result.pop("result_json", None)
    return result


@app.get("/api/v1/admin/jobs")
def list_admin_jobs(status: str = "", kind: str = "", limit: int = 100) -> dict[str, Any]:
    require_permission("jobs.manage")
    connection = connect()
    jobs = rows(connection, "SELECT * FROM processing_tasks ORDER BY created_at DESC LIMIT ?", (min(max(limit, 1), 300),))
    connection.close()
    filtered = [
        admin_task_metadata(item)
        for item in jobs
        if (not status or item["status"] == status)
        and (not kind or item["kind"] == kind)
    ]
    return {"items": filtered, "total": len(filtered)}


@app.post("/api/v1/admin/jobs/{task_id}/retry")
def retry_admin_job(task_id: str, payload: AdminReasonInput, request: Request) -> dict[str, Any]:
    require_permission("jobs.manage")
    connection = connect()
    task = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,))
    if not task:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到任务")
    if task["status"] != "failed":
        connection.close()
        raise HTTPException(status_code=409, detail="只有失败任务可以重试")
    cursor = connection.execute(
        """UPDATE processing_tasks SET status = 'queued', error = NULL,
           attempt_count = 0, locked_by = NULL,
           lease_token = NULL, lease_expires_at = NULL,
           next_attempt_at = ?, updated_at = ?
           WHERE id = ? AND status = 'failed'""",
        (now(), now(), task_id),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        connection.close()
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    audit_log(connection, "job.retried", "processing_task", task_id, payload.reason, before={"status": task["status"]}, after={"status": "queued"}, request_id=request_id_for(request))
    connection.commit()
    result = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,)) or task
    connection.close()
    return admin_task_metadata(result)


@app.post("/api/v1/admin/jobs/{task_id}/cancel")
def cancel_admin_job(task_id: str, payload: AdminReasonInput, request: Request) -> dict[str, Any]:
    require_permission("jobs.manage")
    connection = connect()
    task = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,))
    if not task:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到任务")
    if task["status"] not in {"queued", "running"}:
        connection.close()
        raise HTTPException(status_code=409, detail="只有排队中或运行中的任务可以取消")
    connection.execute(
        """UPDATE processing_tasks SET status = 'cancelled', locked_by = NULL,
        lease_token = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?""",
        (now(), task_id),
    )
    audit_log(
        connection,
        "job.cancelled",
        "processing_task",
        task_id,
        payload.reason,
        before={"status": task["status"]},
        after={"status": "cancelled"},
        request_id=request_id_for(request),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,)) or task
    connection.close()
    return admin_task_metadata(result)


@app.get("/api/v1/admin/settings")
def get_admin_settings() -> dict[str, Any]:
    require_permission("settings.manage")
    connection = connect()
    saved = row(connection, "SELECT value_json FROM platform_settings WHERE setting_key = 'general'")
    connection.close()
    return json.loads(saved["value_json"]) if saved else {"registration_enabled": True, "submissions_enabled": True, "anonymous_library_enabled": True}


@app.patch("/api/v1/admin/settings")
def update_admin_settings(payload: PlatformSettingsInput, request: Request) -> dict[str, Any]:
    require_permission("settings.manage")
    value = {"registration_enabled": payload.registration_enabled, "submissions_enabled": payload.submissions_enabled, "anonymous_library_enabled": payload.anonymous_library_enabled}
    connection = connect()
    previous = row(connection, "SELECT value_json FROM platform_settings WHERE setting_key = 'general'")
    connection.execute(
        """INSERT INTO platform_settings (setting_key, value_json, updated_by, updated_at)
        VALUES ('general', ?, ?, ?) ON CONFLICT(setting_key) DO UPDATE SET
        value_json = excluded.value_json, updated_by = excluded.updated_by,
        updated_at = excluded.updated_at""",
        (json.dumps(value), OWNER_ID, now()),
    )
    audit_log(connection, "settings.updated", "platform_settings", "general", payload.reason, before=json.loads(previous["value_json"]) if previous else None, after=value, request_id=request_id_for(request))
    connection.commit()
    connection.close()
    return value


@app.post("/api/v1/admin/migration/dry-run")
def migration_dry_run(payload: MigrationDryRunInput) -> dict[str, Any]:
    require_permission("settings.manage")
    from backend.catti_api.migration import (
        build_sqlite_manifest,
        build_target_manifest,
        compare_manifests,
    )

    source = build_sqlite_manifest(DB_PATH, ASSET_DIR)
    unavailable = {
        "ready": False,
        "differences": [],
        "unavailable": "cloud_target_unavailable",
    }
    if not SETTINGS.database_url or not SETTINGS.database_url.startswith(
        ("postgresql://", "postgres://")
    ):
        return {
            "available": False,
            "source_manifest": source,
            "target_manifest": None,
            "comparison": unavailable,
        }
    target_connection = None
    try:
        target_connection = connect()
        with managed_storage_provider() as provider:
            target = build_target_manifest(target_connection, provider)
    except (HTTPException, OSError, ValueError):
        return {
            "available": False,
            "source_manifest": source,
            "target_manifest": None,
            "comparison": unavailable,
        }
    finally:
        if target_connection is not None and hasattr(target_connection, "close"):
            target_connection.close()
    return {
        "available": True,
        "source_manifest": source,
        "target_manifest": target,
        "comparison": compare_manifests(source, target),
    }


@app.get("/api/v1/admin/content")
def list_admin_content(status: str = "") -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    records = rows(
        connection,
        """SELECT * FROM public_content_records
        WHERE status IN ('draft', 'published')
        ORDER BY updated_at DESC, created_at DESC""",
    )
    connection.close()
    filtered = [
        public_content_record_payload(record)
        for record in records
        if not status or record["status"] == status
    ]
    for item in filtered:
        item["inventory_type"] = f"{item['public_resource_type']}s"
        item["approved_submission"] = True
        item["approved_snapshot_current"] = True
    grouped = {
        "materials": [
            item for item in filtered if item["public_resource_type"] == "material"
        ],
        "translations": [
            item for item in filtered if item["public_resource_type"] == "translation"
        ],
        # Kept for response-shape compatibility.  New reference submissions
        # appear in materials with has_reference=true by design.
        "references": [],
        "sources": [],
    }
    return {**grouped, "items": filtered, "total": len(filtered)}


def set_public_content_publication(
    resource_id: str,
    *,
    published: bool,
    reason: str,
    request: Request,
) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    try:
        record = find_public_content_record(connection, resource_id)
        if not record:
            # A caller can name a real private material here, but it is not a
            # publishable inventory item until a submission has been approved.
            # Report that state as a conflict rather than pretending the
            # private resource does not exist.
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "approved_submission_required",
                    "message": "内容尚未经过审核批准，不能发布或下架",
                },
            )
        before = {"visibility": record["visibility"], "status": record["status"]}
        updated = set_public_content_record_publication(
            connection, record, published=published
        )
        audit_log(
            connection,
            "content.published" if published else "content.unpublished",
            "public_content",
            record["id"],
            reason,
            before=before,
            after={"visibility": updated["visibility"], "status": updated["status"]},
            request_id=request_id_for(request),
        )
        connection.commit()
        return public_content_record_payload(updated)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def set_material_publication(
    material_id: str,
    *,
    published: bool,
    reason: str,
    request: Request,
) -> dict[str, Any]:
    return set_public_content_publication(
        material_id, published=published, reason=reason, request=request
    )


@app.post("/api/v1/admin/content/materials/{material_id}/publish")
def v1_publish_material(
    material_id: str, payload: AdminReasonInput, request: Request
) -> dict[str, Any]:
    return set_material_publication(
        material_id, published=True, reason=payload.reason, request=request
    )


@app.post("/api/v1/admin/content/materials/{material_id}/unpublish")
def v1_unpublish_material(
    material_id: str, payload: AdminReasonInput, request: Request
) -> dict[str, Any]:
    return set_material_publication(
        material_id, published=False, reason=payload.reason, request=request
    )


def set_other_content_publication(
    resource_type: str,
    resource_id: str,
    *,
    published: bool,
    reason: str,
    request: Request,
) -> dict[str, Any]:
    if resource_type not in {"translations", "translation", "references", "reference"}:
        raise HTTPException(status_code=404, detail="新版公共内容库不支持该类型")
    return set_public_content_publication(
        resource_id, published=published, reason=reason, request=request
    )


@app.post("/api/v1/admin/content/{resource_type}/{resource_id}/publish")
def v1_publish_other_content(
    resource_type: str,
    resource_id: str,
    payload: AdminReasonInput,
    request: Request,
) -> dict[str, Any]:
    return set_other_content_publication(
        resource_type, resource_id, published=True, reason=payload.reason, request=request
    )


@app.post("/api/v1/admin/content/{resource_type}/{resource_id}/unpublish")
def v1_unpublish_other_content(
    resource_type: str,
    resource_id: str,
    payload: AdminReasonInput,
    request: Request,
) -> dict[str, Any]:
    return set_other_content_publication(
        resource_type, resource_id, published=False, reason=payload.reason, request=request
    )


@app.get("/api/v1/admin/content/{resource_type}/{resource_id}")
def get_v1_admin_content_detail(resource_type: str, resource_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    if resource_type not in {"materials", "material", "translations", "translation", "references", "reference"}:
        raise HTTPException(status_code=404, detail="新版公共内容库不支持该类型")
    connection = connect()
    record = find_public_content_record(connection, resource_id)
    connection.close()
    if not record:
        raise HTTPException(status_code=404, detail="未找到公共内容库存项")
    item = public_content_record_payload(record)
    snapshot = item["snapshot"]
    item["inspection"] = {
        "title": snapshot.get("title"),
        "source_text": snapshot.get("text") or snapshot.get("source_text"),
        "translation_text": snapshot.get("translation_text"),
        "reference_text": snapshot.get("reference_text"),
        "metadata": {
            key: snapshot.get(key)
            for key in (
                "topic", "category", "difficulty", "catti_type", "language_pair",
                "source_url", "source_label", "tags", "answer_mode",
            )
            if snapshot.get(key) not in (None, "", [])
        },
    }
    return item


@app.delete("/api/v1/admin/content/{resource_type}/{resource_id}")
def delete_v1_admin_content(
    resource_type: str,
    resource_id: str,
    payload: AdminReasonInput,
    request: Request,
) -> dict[str, Any]:
    actor = require_permission("content.publish")
    if actor.get("role") not in {"admin", "owner"}:
        raise HTTPException(status_code=403, detail="只有管理员或所有者可以删除公共内容")
    if resource_type not in {"materials", "material", "translations", "translation", "references", "reference"}:
        raise HTTPException(status_code=404, detail="新版公共内容库不支持该类型")
    connection = connect()
    try:
        record = find_public_content_record(connection, resource_id)
        if not record:
            raise HTTPException(status_code=404, detail="未找到公共内容库存项")
        before = {"visibility": record["visibility"], "status": record["status"]}
        deleted = delete_public_content_record(connection, record)
        audit_log(
            connection,
            "content.deleted",
            "public_content",
            record["id"],
            payload.reason,
            before=before,
            after={"visibility": deleted["visibility"], "status": deleted["status"]},
            request_id=request_id_for(request),
        )
        connection.commit()
        return public_content_record_payload(deleted)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/sources")
def create_source(payload: SourceInput) -> dict[str, Any]:
    source_id = identifier("source")
    connection = connect()
    connection.execute(
        "INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (source_id, OWNER_ID, payload.name, payload.kind, payload.base_url, payload.trust_level, payload.fetch_mode, payload.rights_status, payload.visibility, "draft", payload.notes, now()),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM sources WHERE id = ?", (source_id,))
    connection.close()
    return result or {}


@app.put("/api/sources/{source_id}")
def update_source(source_id: str, payload: SourceInput) -> dict[str, Any]:
    connection = connect()
    source = row(connection, "SELECT * FROM sources WHERE id = ? AND owner_id = ? AND status != 'archived'", (source_id, OWNER_ID))
    if not source:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可编辑的资料来源")
    connection.execute(
        """UPDATE sources
        SET name = ?, kind = ?, base_url = ?, trust_level = ?, fetch_mode = ?, rights_status = ?, notes = ?,
            visibility = 'private', status = 'draft'
        WHERE id = ?""",
        (payload.name.strip(), payload.kind, payload.base_url or None, payload.trust_level, payload.fetch_mode, payload.rights_status, payload.notes or None, source_id),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM sources WHERE id = ?", (source_id,))
    connection.close()
    return result or {}


@app.delete("/api/sources/{source_id}")
def archive_source(source_id: str) -> dict[str, bool]:
    connection = connect()
    source = row(connection, "SELECT * FROM sources WHERE id = ? AND owner_id = ? AND status != 'archived'", (source_id, OWNER_ID))
    if not source:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到资料来源")
    # Keep the source row for materials that already cite it, while taking it
    # out of the active registry and any public surface.
    connection.execute("UPDATE sources SET status = 'archived', visibility = 'private' WHERE id = ?", (source_id,))
    connection.commit()
    connection.close()
    return {"ok": True}


@app.post("/api/admin/sources/{source_id}/approve")
def approve_source(source_id: str, payload: AdminPublicationInput) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    source = row(connection, "SELECT * FROM sources WHERE id = ? AND status != 'archived'", (source_id,))
    if not source:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到资料来源")
    connection.execute("UPDATE sources SET rights_status = 'approved', status = 'verified', visibility = ? WHERE id = ?", (payload.visibility, source_id))
    connection.commit()
    result = row(connection, "SELECT * FROM sources WHERE id = ?", (source_id,))
    connection.close()
    return result or {}


@app.post("/api/admin/sources/{source_id}/unpublish")
def unpublish_source(source_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    source = row(connection, "SELECT * FROM sources WHERE id = ? AND status != 'archived'", (source_id,))
    if not source:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到资料来源")
    connection.execute("UPDATE sources SET visibility = 'private', status = 'draft' WHERE id = ?", (source_id,))
    connection.commit()
    result = row(connection, "SELECT * FROM sources WHERE id = ?", (source_id,))
    connection.close()
    return result or {}


@app.post("/api/admin/materials/{material_id}/publish")
def publish_material(material_id: str, payload: AdminPublicationInput) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    material = row(connection, "SELECT * FROM materials WHERE id = ? AND status != 'archived'", (material_id,))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    connection.execute("UPDATE materials SET visibility = ?, status = ?, updated_at = ? WHERE id = ?", (payload.visibility, payload.status, now(), material_id))
    connection.commit()
    result = material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    connection.close()
    return result


@app.post("/api/admin/materials/{material_id}/unpublish")
def unpublish_material(material_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    material = row(connection, "SELECT * FROM materials WHERE id = ? AND status != 'archived'", (material_id,))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    connection.execute("UPDATE materials SET visibility = 'private', status = 'draft', updated_at = ? WHERE id = ?", (now(), material_id))
    connection.commit()
    result = material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    connection.close()
    return result


@app.post("/api/admin/references/{reference_id}/publish")
def publish_reference_translation(reference_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    reference = row(connection, """SELECT reference_translations.*, materials.visibility AS material_visibility,
        materials.status AS material_status FROM reference_translations
        JOIN materials ON materials.id = reference_translations.material_id
        WHERE reference_translations.id = ? AND reference_translations.archived = 0""", (reference_id,))
    if not reference:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到参考译文")
    if reference.get("material_visibility") != "public" or reference.get("material_status") != "published":
        connection.close()
        raise HTTPException(status_code=422, detail="请先发布该参考译文关联的材料")
    connection.execute("UPDATE reference_translations SET visibility = 'public', status = 'published', verification_status = 'verified', updated_at = ? WHERE id = ?", (now(), reference_id))
    connection.commit()
    result = reference_payload(connection, row(connection, "SELECT * FROM reference_translations WHERE id = ?", (reference_id,)) or {})
    connection.close()
    return result


@app.post("/api/admin/references/{reference_id}/unpublish")
def unpublish_reference_translation(reference_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    cursor = connection.execute("UPDATE reference_translations SET visibility = 'private', status = 'draft', updated_at = ? WHERE id = ? AND archived = 0", (now(), reference_id))
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到参考译文")
    connection.commit()
    result = reference_payload(connection, row(connection, "SELECT * FROM reference_translations WHERE id = ?", (reference_id,)) or {})
    connection.close()
    return result


@app.get("/api/materials/{material_id}")
def get_material(material_id: str) -> dict[str, Any]:
    connection = connect()
    try:
        material = accessible_material(connection, material_id)
        if not material:
            raise HTTPException(status_code=404, detail="未找到可访问的材料")
        return material_payload(connection, material)
    finally:
        connection.close()


@app.put("/api/materials/{material_id}")
def update_material_metadata(material_id: str, payload: MaterialMetadataInput) -> dict[str, Any]:
    connection = connect()
    material = row(connection, """SELECT * FROM materials
        WHERE id = ? AND owner_id = ? AND status NOT IN ('archived', 'deleted')
          AND COALESCE(is_public_snapshot, 0) = 0""", (material_id, OWNER_ID))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可编辑的材料")
    source_id = payload.source_id or None
    if source_id:
        source = row(connection, "SELECT id FROM sources WHERE id = ? AND owner_id = ? AND status != 'archived'", (source_id, OWNER_ID))
        if not source:
            connection.close()
            raise HTTPException(status_code=422, detail="关联来源不存在或已归档")
    connection.execute(
        """UPDATE materials
        SET title = ?, source_id = ?, source_url = ?, topic = ?, difficulty = ?, catti_type = ?, language_pair = ?, updated_at = ?,
            visibility = 'private', status = 'draft'
        WHERE id = ?""",
        (payload.title.strip(), source_id, payload.source_url or None, payload.topic.strip() or "未分类", payload.difficulty.strip() or "二级", payload.catti_type.strip() or "日译中", payload.language_pair, now(), material_id),
    )
    connection.commit()
    result = material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    connection.close()
    return result


@app.delete("/api/materials/{material_id}")
def archive_material(material_id: str) -> dict[str, bool]:
    connection = connect()
    material = row(connection, """SELECT * FROM materials
        WHERE id = ? AND owner_id = ? AND status NOT IN ('archived', 'deleted')
          AND COALESCE(is_public_snapshot, 0) = 0""", (material_id, OWNER_ID))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    # Archiving deliberately preserves revisions, attempts, evaluations and
    # assets. It simply removes the material from the active library.
    connection.execute("UPDATE materials SET status = 'archived', visibility = 'private', updated_at = ? WHERE id = ?", (now(), material_id))
    connection.commit()
    connection.close()
    return {"ok": True}


def translation_source_snapshot_for_write(
    connection: sqlite3.Connection,
    payload: TranslationInput,
    existing: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Validate links and freeze the source visible with a translation."""

    explicit_source = str(payload.source_snapshot or "").strip() or None
    explicit_title = str(payload.source_title_snapshot or "").strip() or None
    if not payload.material_id:
        if payload.revision_id or payload.attempt_id:
            raise HTTPException(status_code=422, detail="关联原文版本或练习记录时，必须同时选择材料")
        return (
            explicit_source
            or (str((existing or {}).get("source_snapshot") or "").strip() or None),
            explicit_title
            or (
                str((existing or {}).get("source_title_snapshot") or "").strip()
                or None
            ),
            None,
        )
    material = row(
        connection,
        """SELECT id, title, current_revision_id FROM materials
        WHERE id = ? AND owner_id = ? AND COALESCE(is_public_snapshot, 0) = 0""",
        (payload.material_id, OWNER_ID),
    )
    if not material:
        raise HTTPException(status_code=422, detail="关联材料不存在，或不属于当前账号")
    resolved_revision_id = payload.revision_id or material.get("current_revision_id")
    revision = None
    if payload.revision_id:
        revision = row(connection, "SELECT id, text FROM material_revisions WHERE id = ? AND material_id = ?", (payload.revision_id, payload.material_id))
        if not revision:
            raise HTTPException(status_code=422, detail="关联的原文版本不属于该材料")
    else:
        revision = row(
            connection,
            "SELECT id, text FROM material_revisions WHERE id = ? AND material_id = ?",
            (resolved_revision_id, payload.material_id),
        )
    if payload.attempt_id:
        attempt = row(connection, "SELECT id FROM attempts WHERE id = ? AND material_id = ? AND owner_id = ?", (payload.attempt_id, payload.material_id, OWNER_ID))
        if not attempt:
            raise HTTPException(status_code=422, detail="关联的练习记录不属于该材料")
    return (
        explicit_source or str((revision or {}).get("text") or "").strip() or None,
        explicit_title or str(material.get("title") or "").strip() or None,
        str(resolved_revision_id) if resolved_revision_id else None,
    )


def validate_translation_links(connection: sqlite3.Connection, payload: TranslationInput) -> None:
    """Compatibility wrapper retained for callers that only need validation."""

    translation_source_snapshot_for_write(connection, payload)


@app.get("/api/translations")
def list_translations() -> list[dict[str, Any]]:
    with request_performance_stage("query_ms"):
        connection = connect()
        try:
            result = translation_payloads(connection, rows(connection, """
                SELECT * FROM translation_records WHERE owner_id = ? AND archived = 0
                  AND COALESCE(is_public_snapshot, 0) = 0
                ORDER BY updated_at DESC, created_at DESC""", (OWNER_ID,)))
        finally:
            connection.close()
    mark_response_payload_ready()
    return result


@app.get("/api/translations/{translation_id}/practice-context")
def translation_practice_context(translation_id: str) -> dict[str, Any]:
    """Open a saved translation even if its original material was deleted."""

    connection = connect()
    translation = row(
        connection,
        "SELECT * FROM translation_records WHERE id = ? AND archived = 0",
        (translation_id,),
    )
    if not translation:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到译文记录")
    is_public = bool(translation.get("is_public_snapshot")) and (
        translation.get("visibility") == "public"
        and translation.get("status") == "published"
    )
    is_owner = (
        translation.get("owner_id") == str(CURRENT_OWNER_ID.get())
        and not bool(translation.get("is_public_snapshot"))
    )
    if not is_public and not is_owner:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到译文记录")
    source_text, source_title, _ = recovered_translation_source_snapshot(
        connection, translation
    )
    payload = (
        public_translation_payload(connection, translation)
        if is_public
        else translation_payload(connection, translation)
    )
    material = None
    if is_owner and translation.get("material_id"):
        live = accessible_material(connection, str(translation["material_id"]))
        if live and not bool(live.get("is_public_snapshot")):
            material = material_payload(connection, live)
    connection.close()
    return {
        "translation": payload,
        "source_snapshot": source_text,
        "source_title_snapshot": source_title,
        "material": material,
        "detached": material is None,
        "is_public": is_public,
    }


@app.post("/api/translations")
def create_translation(payload: TranslationInput) -> dict[str, Any]:
    connection = connect()
    try:
        source_snapshot, source_title_snapshot, resolved_revision_id = (
            translation_source_snapshot_for_write(connection, payload)
        )
        translation_id = identifier("translation")
        created = now()
        tags = [tag.strip() for tag in payload.tags if tag.strip()]
        connection.execute(
            """INSERT INTO translation_records
            (id, owner_id, material_id, revision_id, attempt_id, title, text, category,
             tags_json, source_label, visibility, status, archived, source_snapshot,
             source_title_snapshot, is_public_snapshot, public_content_id, created_at,
             updated_at, answer_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'private', 'draft', 0, ?, ?, 0, NULL, ?, ?, ?)""",
            (translation_id, OWNER_ID, payload.material_id or None, resolved_revision_id,
             payload.attempt_id or None, payload.title.strip(), payload.text.strip(),
             payload.category.strip() or "未分类", json.dumps(tags, ensure_ascii=False),
             payload.source_label.strip() or "手动保存译文", source_snapshot,
             source_title_snapshot, created, created, payload.answer_mode),
        )
        translation_revision_id = create_translation_revision(connection, translation_id, str(CURRENT_OWNER_ID.get()), payload)
        connection.execute("UPDATE translation_records SET current_translation_revision_id = ? WHERE id = ?", (translation_revision_id, translation_id))
        connection.commit()
        return translation_payload(connection, row(connection, "SELECT * FROM translation_records WHERE id = ?", (translation_id,)) or {})
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.put("/api/translations/{translation_id}")
def update_translation(translation_id: str, payload: TranslationUpdateInput) -> dict[str, Any]:
    connection = connect()
    try:
        translation = row(connection, """SELECT * FROM translation_records
            WHERE id = ? AND owner_id = ? AND archived = 0
              AND COALESCE(is_public_snapshot, 0) = 0""", (translation_id, OWNER_ID))
        if not translation:
            raise HTTPException(status_code=404, detail="未找到可编辑的译文")
        source_snapshot, source_title_snapshot, resolved_revision_id = (
            translation_source_snapshot_for_write(connection, payload, translation)
        )
        tags = [tag.strip() for tag in payload.tags if tag.strip()]
        translation_revision_id = create_translation_revision(connection, translation_id, translation["owner_id"], payload)
        connection.execute(
            """UPDATE translation_records
            SET material_id = ?, revision_id = ?, attempt_id = ?, title = ?, text = ?, category = ?, tags_json = ?, source_label = ?, updated_at = ?,
                current_translation_revision_id = ?, answer_mode = ?, source_snapshot = ?,
                source_title_snapshot = ?, visibility = 'private', status = 'draft'
            WHERE id = ?""",
            (payload.material_id or None, resolved_revision_id, payload.attempt_id or None,
             payload.title.strip(), payload.text.strip(), payload.category.strip() or "未分类",
             json.dumps(tags, ensure_ascii=False), payload.source_label.strip() or "手动保存译文",
             now(), translation_revision_id, payload.answer_mode, source_snapshot,
             source_title_snapshot, translation_id),
        )
        connection.commit()
        return translation_payload(connection, row(connection, "SELECT * FROM translation_records WHERE id = ?", (translation_id,)) or {})
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.delete("/api/translations/{translation_id}")
def archive_translation(translation_id: str) -> dict[str, bool]:
    connection = connect()
    translation = row(connection, """SELECT * FROM translation_records
        WHERE id = ? AND owner_id = ? AND archived = 0
          AND COALESCE(is_public_snapshot, 0) = 0""", (translation_id, OWNER_ID))
    if not translation:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到译文")
    connection.execute("UPDATE translation_records SET archived = 1, visibility = 'private', updated_at = ? WHERE id = ?", (now(), translation_id))
    connection.commit()
    connection.close()
    return {"ok": True}


@app.post("/api/admin/translations/{translation_id}/publish")
def publish_translation(translation_id: str, payload: AdminPublicationInput) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    translation = row(connection, "SELECT * FROM translation_records WHERE id = ? AND archived = 0", (translation_id,))
    if not translation:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到译文")
    connection.execute("UPDATE translation_records SET visibility = ?, status = ?, updated_at = ? WHERE id = ?", (payload.visibility, payload.status, now(), translation_id))
    connection.commit()
    result = translation_payload(connection, row(connection, "SELECT * FROM translation_records WHERE id = ?", (translation_id,)) or {})
    connection.close()
    return result


@app.post("/api/admin/translations/{translation_id}/unpublish")
def unpublish_translation(translation_id: str) -> dict[str, Any]:
    require_permission("content.publish")
    connection = connect()
    translation = row(connection, "SELECT * FROM translation_records WHERE id = ? AND archived = 0", (translation_id,))
    if not translation:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到译文")
    connection.execute("UPDATE translation_records SET visibility = 'private', status = 'draft', updated_at = ? WHERE id = ?", (now(), translation_id))
    connection.commit()
    result = translation_payload(connection, row(connection, "SELECT * FROM translation_records WHERE id = ?", (translation_id,)) or {})
    connection.close()
    return result


@app.post("/api/materials")
def create_material(payload: MaterialInput) -> dict[str, Any]:
    return persist_material(payload)


@app.post("/api/materials/import-text/preview")
async def preview_text_import(payload: TextImportPreviewInput) -> dict[str, Any]:
    if payload.mode == "smart":
        return smart_pasted_bilingual_preview(payload.text)
    if not payload.provider_id:
        raise HTTPException(status_code=422, detail="请选择一个已完成连接测试的模型，再进行 AI 校准。")
    connection = connect()
    provider = row(
        connection,
        """SELECT * FROM provider_profiles
        WHERE id = ? AND owner_id = ? AND enabled = 1 AND is_demo = 0
          AND connection_status = 'verified'""",
        (payload.provider_id, OWNER_ID),
    )
    connection.close()
    if not provider:
        raise HTTPException(status_code=422, detail="所选模型不可用；请先在模型配置中保存并完成连接测试。")
    preview = await ai_text_import_preview(provider, payload)
    preview["provider_label"] = provider["label"]
    return preview


@app.post("/api/materials/import-text")
def create_confirmed_text_import(payload: TextImportConfirmInput) -> dict[str, Any]:
    included = [
        pair
        for pair in payload.pairs
        if pair.included and pair.source_text.strip()
    ]
    text = "\n\n".join(pair.source_text.strip() for pair in included)
    if not text:
        raise HTTPException(status_code=422, detail="请至少保留一组有原文内容的双语段落后再导入。")
    reference_text = "\n\n".join(
        pair.reference_text.strip()
        for pair in included
        if pair.reference_text.strip()
    )
    if not reference_text:
        raise HTTPException(status_code=422, detail="请至少保留一组包含参考译文的双语段落后再导入。")
    material = MaterialInput(
        title=payload.title,
        text=text,
        source_id=payload.source_id or None,
        source_url=payload.source_url or None,
        topic=payload.topic,
        difficulty=payload.difficulty,
        catti_type=payload.catti_type,
        language_pair=payload.language_pair,
        reference_text=reference_text,
        reference_label=payload.reference_label,
        reference_source_url=payload.source_url or None,
    )
    extraction_method = (
        "pasted_bilingual_ai"
        if payload.recognition_mode == "ai"
        else "pasted_bilingual_smart"
    )
    return persist_material(material, extraction_method=extraction_method)


@app.post("/api/materials/upload")
async def upload_material(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(...),
    topic: str = Form("未分类"),
    source_id: str | None = Form(None),
    source_url: str | None = Form(None),
    reference_text: str | None = Form(None),
    reference_label: str = Form("用户录入参考译文"),
    language_pair: Literal["ja-zh", "zh-ja"] = Form("ja-zh"),
    catti_type: str = Form("日译中"),
) -> dict[str, Any]:
    filename = file.filename or "material.txt"
    is_pdf = Path(filename).suffix.lower() == ".pdf"
    request_id = getattr(request.state, "request_id", None)
    performance = new_pdf_performance(request_id) if is_pdf else None
    pipeline_started_at = time.perf_counter()
    try:
        upload_started_at = time.perf_counter()
        content = await file.read(MAX_IMPORT_BYTES + 1)
        if performance is not None:
            performance["upload_read_ms"] = pdf_elapsed_ms(upload_started_at)
            performance["file_size"] = len(content)
        if len(content) > MAX_IMPORT_BYTES:
            raise HTTPException(status_code=413, detail="单个文件不能超过 20 MB")

        extraction_metadata: dict[str, Any] = {}
        text_started_at = time.perf_counter()
        text, extraction_method = extract_document(
            filename,
            content,
            extraction_metadata if is_pdf else None,
        )
        if performance is not None:
            performance["text_extract_ms"] = pdf_elapsed_ms(text_started_at)
            performance["pdf_pages"] = extraction_metadata.get("pdf_pages")
        pending_scan_pdf = is_pdf and not text
        if not text and not is_pdf:
            raise HTTPException(status_code=422, detail="没有从文件中提取到可用文本")
        if pending_scan_pdf:
            # Keep MaterialInput's public min_length validation unchanged.  A
            # legal scan-only PDF needs one internal empty revision so its
            # original asset can enter the existing PDF task queue; it is never
            # treated as a successful extracted material.
            payload = MaterialInput.model_construct(
                title=title,
                text="",
                source_id=source_id or None,
                source_url=source_url or None,
                topic=topic,
                difficulty="二级",
                catti_type=catti_type,
                language_pair=language_pair,
                reference_text=reference_text or None,
                reference_label=reference_label,
                reference_source_url=source_url if reference_text else None,
            )
        else:
            payload = MaterialInput(
                title=title,
                text=text,
                source_id=source_id or None,
                source_url=source_url or None,
                topic=topic,
                language_pair=language_pair,
                catti_type=catti_type,
                reference_text=reference_text or None,
                reference_label=reference_label,
                reference_source_url=source_url if reference_text else None,
            )
        material = persist_material(
            payload,
            extraction_method,
            filename,
            content,
            file.content_type,
            "uploaded_file",
            performance=performance,
            material_status="processing" if pending_scan_pdf else "draft",
        )
        if is_pdf and performance is not None:
            # The upload path uses the existing durable queue whenever the
            # deployment has a worker/embedded worker.  Local inline mode keeps
            # the old response shape but runs the synchronous compatibility
            # path in a worker thread, never on the event loop.
            try:
                if uses_background_task_queue():
                    queue_result = await asyncio.to_thread(
                        _enqueue_pdf_reprocess,
                        material["id"],
                        performance=performance,
                    )
                    performance["total_ms"] = pdf_total_ms(performance, pipeline_started_at)
                    log_pdf_performance(
                        performance,
                        event="upload_queued",
                        queued=bool(queue_result.get("queued")),
                    )
                else:
                    performance_token = CURRENT_PDF_PERFORMANCE.set(performance)
                    try:
                        await asyncio.to_thread(reprocess_material, material["id"])
                    finally:
                        CURRENT_PDF_PERFORMANCE.reset(performance_token)
                    connection = connect()
                    try:
                        material = material_payload(
                            connection,
                            row(
                                connection,
                                "SELECT * FROM materials WHERE id = ?",
                                (material["id"],),
                            )
                            or {},
                        )
                    finally:
                        connection.close()
            except HTTPException as error:
                performance["total_ms"] = pdf_total_ms(performance, pipeline_started_at)
                log_pdf_performance(
                    performance,
                    event="upload_reprocess_error",
                    error_type=type(error).__name__,
                    queued=False,
                )
                if pending_scan_pdf:
                    mark_material_processing_failed(
                        material["id"],
                        str(CURRENT_OWNER_ID.get() or ""),
                    )
                    raise
                # A failed reprocess of a native-text PDF does not discard the
                # initial reversible material import; the user can still edit
                # it manually.
        return material
    except Exception as error:
        if performance is not None:
            performance["total_ms"] = pdf_total_ms(performance, pipeline_started_at)
            log_pdf_performance(
                performance,
                event="upload_error",
                error_type=type(error).__name__,
                queued=False,
            )
        if is_pdf and "pending_scan_pdf" in locals() and pending_scan_pdf and "material" in locals():
            mark_material_processing_failed(
                material["id"],
                str(CURRENT_OWNER_ID.get() or ""),
            )
        raise


def remote_request_headers(url: str) -> dict[str, str]:
    hostname = (urlparse(url).hostname or "").lower()
    headers = {
        "User-Agent": "CATTI-Study-Local/0.1",
        "Accept": "text/html,text/plain;q=0.9,*/*;q=0.1",
    }
    if hostname == "mp.weixin.qq.com" or hostname.endswith(".weixin.qq.com"):
        headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
            }
        )
    return headers


def remote_redirect_error(location: str | None) -> HTTPException:
    parsed = urlparse(location or "")
    hostname = (parsed.hostname or "").lower()
    if (
        hostname == "mp.weixin.qq.com"
        and parsed.path.rstrip("/").endswith("/mp/wappoc_appmsgcaptcha")
    ):
        return HTTPException(
            status_code=422,
            detail={
                "code": "wechat_verification_required",
                "message": (
                    "微信要求完成访问验证，服务器无法直接读取这篇文章。"
                    "请在浏览器中打开文章并完成验证，然后复制文章正文到下方校准区。"
                ),
            },
        )
    return HTTPException(
        status_code=422,
        detail="网页发生跳转，请复制最终页面地址后再导入",
    )


async def fetch_remote_page(
    url: str,
    *,
    allowed_content_types: tuple[str, ...] = ("html", "text"),
) -> tuple[bytes, str]:
    parsed = urlparse(url)
    if not parsed.hostname or parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=422, detail="请输入有效的网页地址")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = await asyncio.wait_for(
            asyncio.to_thread(resolve_public_addresses, parsed.hostname, port),
            timeout=DNS_RESOLUTION_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as error:
        raise HTTPException(status_code=422, detail="网页地址 DNS 解析超时") from error
    resolver = PinnedResolver(parsed.hostname, addresses)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False)
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            headers=remote_request_headers(url),
        ) as client:
            async with client.get(url, allow_redirects=False) as response:
                if 300 <= response.status < 400:
                    raise remote_redirect_error(response.headers.get("location"))
                if response.status >= 400:
                    raise HTTPException(
                        status_code=422, detail=f"网页返回 {response.status}"
                    )
                content_type = response.headers.get("content-type", "")
                if not any(
                    allowed in content_type.lower()
                    for allowed in allowed_content_types
                ):
                    raise HTTPException(
                        status_code=415, detail="该地址不是可导入的文本网页"
                    )
                declared_size = response.headers.get("content-length")
                if declared_size and int(declared_size) > MAX_IMPORT_BYTES:
                    raise HTTPException(
                        status_code=413, detail="网页内容超过 20 MB，无法导入"
                    )
                chunks: list[bytes] = []
                received = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    received += len(chunk)
                    if received > MAX_IMPORT_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="网页内容超过 20 MB，无法导入",
                        )
                    chunks.append(chunk)
                return b"".join(chunks), content_type
    except HTTPException:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
        raise HTTPException(status_code=422, detail=f"无法获取网页：{error}") from error


@app.post("/api/materials/import-url/preview")
async def preview_import_url(payload: UrlImportInput) -> dict[str, Any]:
    url = validate_remote_url(payload.url)
    if payload.captured_content:
        hostname = (urlparse(url).hostname or "").lower()
        if hostname != "mp.weixin.qq.com" and not hostname.endswith(".weixin.qq.com"):
            raise HTTPException(
                status_code=422,
                detail="复制正文校准目前仅用于微信公众号文章",
            )
        captured = extract_wechat_captured_bilingual(payload.captured_content)
        if captured is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "wechat_capture_unpaired",
                    "message": (
                        "未能从复制内容中识别连续的中日对译段落。"
                        "请只复制文章标题和正文，并保留原有换行后重试。"
                    ),
                },
            )
        return {"url": url, **captured}
    content, _ = await fetch_remote_page(url)
    extracted = extract_web_content(content, url)
    if not extracted["source_text"]:
        raise HTTPException(status_code=422, detail="未能从网页中提取到正文")
    return {"url": url, **extracted}


@app.post("/api/materials/import-url")
async def import_url(payload: UrlImportInput) -> dict[str, Any]:
    url = validate_remote_url(payload.url)
    content = b""
    content_type = "application/json"
    if payload.adapter == "wechat_captured_bilingual" and payload.confirmed_pairs:
        extracted = {
            "adapter": "wechat_captured_bilingual",
            "reference_label": "微信公众号双语译文（人工校准）",
        }
    else:
        try:
            content, content_type = await fetch_remote_page(url)
            extracted = extract_web_content(content, url)
        except HTTPException as error:
            detail = error.detail if isinstance(error.detail, dict) else {}
            if not (
                payload.confirmed_pairs
                and payload.adapter == "wechat_bilingual"
                and detail.get("code") == "wechat_verification_required"
            ):
                raise
            extracted = {
                "adapter": "wechat_bilingual",
                "reference_label": "微信公众号双语译文（人工校准）",
            }
    if payload.confirmed_pairs is not None:
        pairs = [pair for pair in payload.confirmed_pairs if pair.included]
        if not pairs:
            raise HTTPException(status_code=422, detail="请至少保留一个网页段落")
        text = "\n\n".join(pair.source_text.strip() for pair in pairs if pair.source_text.strip())
        detected_reference = "\n\n".join(
            pair.reference_text.strip() for pair in pairs if pair.reference_text.strip()
        )
        language_pair = payload.language_pair
        extraction_method = f"{extracted['adapter']}_calibrated"
    else:
        text = extracted["source_text"]
        detected_reference = extracted["reference_text"]
        language_pair = (
            extracted["language_pair"]
            if extracted["adapter"] in {"people_japanese_bilingual", "wechat_bilingual"}
            else payload.language_pair
        )
        extraction_method = extracted["adapter"]
    if not text:
        raise HTTPException(status_code=422, detail="未能从网页中提取到正文")
    reference_text = payload.reference_text or detected_reference or None
    default_reference_label = "用户录入参考译文"
    reference_label = (
        extracted["reference_label"]
        if detected_reference and payload.reference_label == default_reference_label
        else payload.reference_label
    )
    material = MaterialInput(
        title=payload.title,
        text=text,
        source_id=payload.source_id,
        source_url=url,
        topic=payload.topic,
        language_pair=language_pair,
        catti_type="中译日" if language_pair == "zh-ja" else "日译中",
        reference_text=reference_text,
        reference_label=reference_label,
        reference_source_url=url if reference_text else None,
    )
    filename = "page.html"
    snapshot_kind = "url_snapshot"
    if not content:
        filename = "calibrated-page.json"
        snapshot_kind = "url_calibration_snapshot"
        content = json.dumps(
            {
                "url": url,
                "adapter": extracted["adapter"],
                "language_pair": language_pair,
                "pairs": [pair.model_dump() for pair in payload.confirmed_pairs or []],
            },
            ensure_ascii=False,
        ).encode("utf-8")
    return persist_material(
        material,
        extraction_method,
        filename,
        content,
        content_type,
        snapshot_kind,
    )


def run_local_ocr(
    pdf_path: Path,
    performance: dict[str, Any] | None = None,
    candidate_pages: list[int] | set[int] | tuple[int, ...] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """OCR selected PDF pages with process-local lazy engine reuse.

    ``candidate_pages=None`` retains the historical direct-call behaviour and
    means all pages.  Production reprocessing always passes the page-level
    candidates calculated by ``classify_pdf_pages``.
    """

    metrics = performance if performance is not None else {}
    metrics.setdefault("ocr_init_ms", 0.0)
    metrics.setdefault("ocr_inference_ms", 0.0)
    metrics.setdefault("ocr_candidate_pages", 0)
    metrics.setdefault("ocr_attempted_pages", 0)
    metrics.setdefault("ocr_success_pages", 0)
    metrics.setdefault("ocr_nonempty_pages", 0)
    metrics.setdefault("ocr_failed_pages", 0)
    metrics.setdefault("ocr_pages", 0)
    failed_page_numbers: list[int] = []
    success_page_numbers: list[int] = []
    nonempty_page_numbers: list[int] = []
    metrics["_ocr_failed_page_numbers"] = failed_page_numbers
    metrics["_ocr_success_page_numbers"] = success_page_numbers
    metrics["_ocr_nonempty_page_numbers"] = nonempty_page_numbers

    try:
        page_count = pdf_page_count(pdf_path)
        target_pages = (
            list(range(1, page_count + 1))
            if candidate_pages is None
            else sorted({int(page) for page in candidate_pages if 1 <= int(page) <= page_count})
        )
        metrics["ocr_candidate_pages"] = len(target_pages)
        if not target_pages:
            metrics["ocr_used"] = False
            return [], "paddleocr_not_needed"
    except Exception as error:
        metrics["ocr_used"] = True
        metrics["ocr_failed_pages"] = len(failed_page_numbers)
        return [], f"OCR 不可用：{str(error)[:300]}"

    inference_started_at = time.perf_counter()
    try:
        import numpy as np
        from paddleocr import PaddleOCR

        global OCR_ENGINE
        init_started_at = time.perf_counter()
        with OCR_ENGINE_INIT_LOCK:
            if OCR_ENGINE is None:
                try:
                    try:
                        # Paddle 3.3.x CPU + oneDNN can fail in the PIR runtime
                        # while converting model attributes.  Disabling only
                        # oneDNN is the smallest safe workaround; the model,
                        # language and output format remain unchanged.
                        OCR_ENGINE = PaddleOCR(lang="japan", enable_mkldnn=False)
                    except TypeError as error:
                        # Keep compatibility with older test doubles/versions
                        # that predate this constructor option.  Do not hide a
                        # different constructor error.
                        if "enable_mkldnn" not in str(error):
                            raise
                        OCR_ENGINE = PaddleOCR(lang="japan")
                finally:
                    metrics["ocr_init_ms"] = pdf_elapsed_ms(init_started_at)
            engine = OCR_ENGINE

        with OCR_INFERENCE_LOCK:
            document = fitz.open(pdf_path)
            try:
                blocks: list[dict[str, Any]] = []
                for page_number in target_pages:
                    metrics["ocr_attempted_pages"] = int(metrics.get("ocr_attempted_pages") or 0) + 1
                    try:
                        page = document[page_number - 1]
                        pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                        image = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
                            pixmap.height, pixmap.width, pixmap.n
                        )
                        output = list(engine.predict(image))
                        page_blocks: list[dict[str, Any]] = []
                        for result in output:
                            payload = result.json if hasattr(result, "json") else result
                            if callable(payload):
                                payload = payload()
                            if isinstance(payload, str):
                                payload = json.loads(payload)
                            if (
                                isinstance(payload, dict)
                                and isinstance(payload.get("res"), dict)
                            ):
                                # PaddleOCR 3.x wraps the page result under
                                # ``res``; older releases returned the fields
                                # at the top level.  Support both shapes.
                                payload = payload["res"]
                            for index, text in enumerate(
                                payload.get("rec_texts", [])
                                if isinstance(payload, dict)
                                else []
                            ):
                                cleaned = str(text).strip()
                                if cleaned:
                                    page_blocks.append(
                                        {
                                            "page_number": page_number,
                                            "sort_order": index,
                                            "x0": None,
                                            "y0": None,
                                            "x1": None,
                                            "y1": None,
                                            "page_height": 1,
                                            "text": cleaned,
                                            "role": "body",
                                            "included": True,
                                            "confidence": 0.7,
                                            "_page_numbers": [page_number],
                                        }
                                    )
                        success_page_numbers.append(page_number)
                        metrics["ocr_success_pages"] = int(metrics.get("ocr_success_pages") or 0) + 1
                        if page_blocks:
                            nonempty_page_numbers.append(page_number)
                            metrics["ocr_nonempty_pages"] = int(metrics.get("ocr_nonempty_pages") or 0) + 1
                            blocks.extend(page_blocks)
                    except Exception:
                        failed_page_numbers.append(page_number)
                        metrics["ocr_failed_pages"] = int(metrics.get("ocr_failed_pages") or 0) + 1
            finally:
                document.close()
        metrics["ocr_pages"] = int(metrics.get("ocr_attempted_pages") or 0)
        metrics["ocr_inference_ms"] = pdf_elapsed_ms(inference_started_at)
        metrics["ocr_used"] = True
        if not blocks:
            raise ValueError("OCR 未返回文本")
        return blocks, "paddleocr"
    except Exception as error:
        if metrics.get("ocr_inference_ms") == 0.0:
            metrics["ocr_inference_ms"] = pdf_elapsed_ms(inference_started_at)
        if not success_page_numbers and not failed_page_numbers:
            # Engine initialisation or an import failure means no page reached
            # ``predict``.  Report every candidate as failed for user-facing
            # task status while keeping attempted_pages semantically precise.
            failed_page_numbers.extend(target_pages)
            metrics["ocr_failed_pages"] = len(failed_page_numbers)
        metrics["ocr_pages"] = int(metrics.get("ocr_attempted_pages") or 0)
        metrics["ocr_used"] = True
        return [], f"OCR 不可用：{str(error)[:300]}"


def process_pdf_reprocess(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a reviewable extraction draft from a frozen material asset."""
    performance = payload.get("performance") or CURRENT_PDF_PERFORMANCE.get()
    if not isinstance(performance, dict):
        performance = new_pdf_performance(
            str(payload.get("request_id") or CURRENT_PROCESSING_TASK_ID.get() or "unknown"),
            int(payload.get("file_size") or 0),
        )
    performance.setdefault(
        "request_id",
        str(payload.get("request_id") or CURRENT_PROCESSING_TASK_ID.get() or "unknown"),
    )
    performance.setdefault("file_size", int(payload.get("file_size") or 0))
    processing_started_at = time.perf_counter()
    material_id = str(payload.get("material_id") or "")
    asset_id = str(payload.get("asset_id") or "")
    owner_id = str(payload.get("owner_id") or CURRENT_OWNER_ID.get() or "")
    connection = connect()
    material = row(
        connection,
        """SELECT * FROM materials WHERE id = ? AND owner_id = ?
        AND COALESCE(is_public_snapshot, 0) = 0""",
        (material_id, owner_id),
    )
    asset = row(
        connection,
        "SELECT * FROM material_assets WHERE id = ? AND material_id = ? AND owner_id = ?",
        (asset_id, material_id, owner_id),
    )
    if not material or not asset:
        connection.close()
        raise ValueError("未找到可重新识别的材料或文件")
    if Path(asset.get("original_name") or asset["stored_path"]).suffix.lower() != ".pdf":
        connection.close()
        raise ValueError("当前仅支持对已上传的 PDF 重新进行版面识别")
    initial_revision = row(
        connection,
        "SELECT text FROM material_revisions WHERE id = ? AND material_id = ?",
        (material.get("current_revision_id"), material_id),
    )
    pending_scan_material = (
        material.get("status") in {"processing", "failed"}
        and not str((initial_revision or {}).get("text") or "").strip()
    )
    try:
        existing_draft = row(
            connection,
            """SELECT * FROM extraction_drafts
            WHERE material_id = ? AND asset_id = ? AND owner_id = ?
              AND status = 'ready' AND applied_revision_id IS NULL
            ORDER BY created_at DESC, id DESC LIMIT 1""",
            (material_id, asset_id, owner_id),
        )
        if existing_draft:
            result = {
                "draft": existing_draft,
                "blocks": rows(
                    connection,
                    """SELECT * FROM extraction_blocks WHERE draft_id = ?
                    ORDER BY page_number, sort_order""",
                    (existing_draft["id"],),
                ),
                "reused": True,
            }
            performance["total_ms"] = pdf_total_ms(performance, processing_started_at)
            log_pdf_performance(performance, event="reprocess_reused", queued=False)
            return result
        draft_id = processing_identifier("draft")
        assert_processing_lease()
        new_revision_id: str | None = None
        with material_asset_local_path(asset) as asset_path:
            if not performance.get("pdf_pages") and asset_path.exists():
                performance["pdf_pages"] = pdf_page_count(asset_path)
            if not performance.get("file_size") and asset_path.exists():
                performance["file_size"] = asset_path.stat().st_size
            layout_started_at = time.perf_counter()
            blocks, quality, mode = classify_blocks(asset_path)
            performance["layout_analysis_ms"] = pdf_elapsed_ms(layout_started_at)
            analysis = getattr(blocks, "analysis", {})
            candidate_pages = sorted(
                {
                    int(page)
                    for page in analysis.get("ocr_candidate_pages", [])
                    if int(page) > 0
                }
            )
            performance["ocr_candidate_pages"] = len(candidate_pages)
            performance["ocr_used"] = bool(candidate_pages)
            performance.setdefault("ocr_attempted_pages", 0)
            performance.setdefault("ocr_success_pages", 0)
            performance.setdefault("ocr_nonempty_pages", 0)
            performance.setdefault("ocr_failed_pages", 0)
            performance["ocr_pages"] = 0
            note = "已按 PDF 坐标识别正文、标题和候选页眉页脚；请在校准台确认后保存为新版本。"

            if candidate_pages:
                ocr_blocks, ocr_mode = run_local_ocr(
                    asset_path,
                    performance,
                    candidate_pages=candidate_pages,
                )
                nonempty_pages = {
                    int(page)
                    for page in performance.get("_ocr_nonempty_page_numbers", [])
                }
                candidate_set = set(candidate_pages)
                page_blocks = analysis.get("page_blocks", {})
                native_body_pages = {
                    int(page_number)
                    for page_number, page_items in page_blocks.items()
                    if any(
                        item.get("included")
                        and item.get("role") in {"body", "title"}
                        and str(item.get("text") or "").strip()
                        for item in page_items
                    )
                }
                missing_pages = sorted(
                    candidate_set - nonempty_pages - native_body_pages
                )
                if missing_pages:
                    raise ValueError(
                        "PDF OCR 未能为候选页面生成可用正文，失败页数："
                        f"{len(missing_pages)}"
                    )

                # Candidate pages are replaced only when OCR produced text.
                # If OCR failed on a page that already had some native body
                # text, retain that native page rather than creating a hole.
                native_blocks = []
                for block in blocks:
                    page_numbers = {
                        int(page)
                        for page in block.get("_page_numbers", [block.get("page_number")])
                        if page is not None
                    }
                    block_pages = page_numbers or {int(block["page_number"])}
                    if block_pages & candidate_set:
                        if block_pages & (candidate_set - nonempty_pages):
                            native_blocks.append(block)
                        continue
                    native_blocks.append(block)
                blocks = sorted(
                    native_blocks + ocr_blocks,
                    key=lambda item: (
                        int(item.get("page_number") or 0),
                        float(item.get("y0") or 0),
                        float(item.get("x0") or 0),
                        int(item.get("sort_order") or 0),
                    ),
                )
                mode = "paddleocr" if not native_blocks else "native_layout+paddleocr"
                quality = round(max(float(quality), 0.62), 2)
                note = (
                    f"已对 {len(candidate_pages)} 个质量不足的页面使用本地 OCR；"
                    "请逐段核对后保存为新版本。"
                )

            included_text = "\n\n".join(
                str(block.get("text") or "").strip()
                for block in blocks
                if block.get("included") and block.get("role") in {"title", "body"}
                and str(block.get("text") or "").strip()
            )
            if not included_text:
                raise ValueError("PDF 未得到任何可用正文；OCR 失败或文档没有可读取文本")

            current_revision = row(
                connection,
                "SELECT * FROM material_revisions WHERE id = ? AND material_id = ?",
                (material.get("current_revision_id"), material_id),
            )
            pending_scan_material = pending_scan_material and not str(
                (current_revision or {}).get("text") or ""
            ).strip()
        assert_processing_lease()
        database_started_at = time.perf_counter()
        begin_fenced_business_write(connection)
        if pending_scan_material:
            version_row = row(
                connection,
                "SELECT MAX(version) AS version FROM material_revisions WHERE material_id = ?",
                (material_id,),
            )
            new_revision_id = identifier("revision")
            next_version = int((version_row or {}).get("version") or 0) + 1
            connection.execute(
                """INSERT INTO material_revisions
                (id, material_id, version, text, extraction_method, reason, created_at)
                VALUES (?, ?, ?, ?, 'pdf_ocr', ?, ?)""",
                (
                    new_revision_id,
                    material_id,
                    next_version,
                    included_text,
                    "合法扫描 PDF 经 OCR 导入",
                    now(),
                ),
            )
            connection.execute(
                """UPDATE materials SET current_revision_id = ?, content_hash = ?,
                status = 'draft', updated_at = ? WHERE id = ? AND owner_id = ?""",
                (
                    new_revision_id,
                    hashlib.sha256(included_text.encode()).hexdigest(),
                    now(),
                    material_id,
                    owner_id,
                ),
            )
            replace_segments(
                connection,
                material_id,
                new_revision_id,
                owner_id,
                included_text,
            )
        connection.execute(
            "INSERT INTO extraction_drafts VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?, NULL)",
            (draft_id, material_id, asset_id, owner_id, mode, quality, note, now()),
        )
        for order, block in enumerate(blocks, 1):
            connection.execute(
                "INSERT INTO extraction_blocks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    processing_identifier("block", str(order)),
                    draft_id,
                    block["page_number"],
                    order,
                    block.get("x0"),
                    block.get("y0"),
                    block.get("x1"),
                    block.get("y1"),
                    block["text"],
                    block["role"],
                    1 if block["included"] else 0,
                    block["confidence"],
                    now(),
                ),
            )
        connection.commit()
        performance["database_write_ms"] = round(
            float(performance.get("database_write_ms") or 0.0)
            + pdf_elapsed_ms(database_started_at),
            2,
        )
        result = {
            "draft": row(connection, "SELECT * FROM extraction_drafts WHERE id = ?", (draft_id,)),
            "blocks": rows(
                connection,
                "SELECT * FROM extraction_blocks WHERE draft_id = ? ORDER BY page_number, sort_order",
                (draft_id,),
            ),
            "reused": False,
        }
        performance["total_ms"] = pdf_total_ms(performance, processing_started_at)
        log_pdf_performance(
            performance,
            event="reprocess_complete",
            queued=CURRENT_PROCESSING_TASK_ID.get() is not None,
        )
        return result
    except Exception as error:
        connection.rollback()
        if pending_scan_material and not isinstance(error, ProcessingLeaseLost):
            mark_material_processing_failed(material_id, owner_id, str(error))
        performance["total_ms"] = pdf_total_ms(performance, processing_started_at)
        log_pdf_performance(
            performance,
            event="reprocess_error",
            error_type=type(error).__name__,
            queued=CURRENT_PROCESSING_TASK_ID.get() is not None,
        )
        raise
    finally:
        connection.close()


@app.post("/api/materials/{material_id}/reprocess")
def reprocess_material(
    material_id: str, mode: str = "interactive"
) -> dict[str, Any]:
    """Synchronously build/reuse a calibration draft for the active import page.

    `mode=interactive` is intentionally the default and never writes a task
    center row.  The separate `/reprocess/queue` route retains the historical
    asynchronous behaviour for long-running maintenance jobs.
    """

    if mode.strip().lower() in {"queue", "background", "legacy"}:
        return enqueue_pdf_reprocess(material_id)
    if mode.strip().lower() not in {"", "interactive", "sync", "synchronous"}:
        raise HTTPException(status_code=422, detail="不支持的 PDF 校准模式")
    connection = connect()
    try:
        material = row(
            connection,
            """SELECT * FROM materials WHERE id = ? AND owner_id = ?
            AND COALESCE(is_public_snapshot, 0) = 0""",
            (material_id, OWNER_ID),
        )
        asset = row(
            connection,
            """SELECT * FROM material_assets
            WHERE material_id = ? AND owner_id = ? AND kind = 'uploaded_file'
            ORDER BY created_at DESC LIMIT 1""",
            (material_id, OWNER_ID),
        )
        if not material or not asset:
            raise HTTPException(status_code=404, detail="未找到可重新识别的上传文件")
        if Path(asset.get("original_name") or asset["stored_path"]).suffix.lower() != ".pdf":
            raise HTTPException(status_code=422, detail="当前仅支持对上传的 PDF 进行版面识别")
        task_payload = {
            "material_id": material_id,
            "asset_id": asset["id"],
            "owner_id": str(CURRENT_OWNER_ID.get() or ""),
        }
    finally:
        connection.close()
    try:
        response = process_pdf_reprocess(task_payload)
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=422, detail=f"PDF 重新识别失败：{error}") from error
    return {"queued": False, "mode": "interactive", **response}


def _enqueue_pdf_reprocess(
    material_id: str,
    *,
    performance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connection = connect()
    material = row(connection, "SELECT * FROM materials WHERE id = ? AND owner_id = ?", (material_id, OWNER_ID))
    asset = row(connection, "SELECT * FROM material_assets WHERE material_id = ? AND kind = 'uploaded_file' ORDER BY created_at DESC LIMIT 1", (material_id,))
    if not material or not asset:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可重新识别的本地文件")
    if Path(asset.get("original_name") or asset["stored_path"]).suffix.lower() != ".pdf":
        connection.close()
        raise HTTPException(status_code=422, detail="当前仅支持对已上传的 PDF 重新进行版面识别")
    owner_id = str(CURRENT_OWNER_ID.get() or "")
    task_id = identifier("task")
    created = now()
    task_payload = {"material_id": material_id, "asset_id": asset["id"], "owner_id": owner_id}
    if performance is not None:
        task_payload["performance"] = performance
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, result_json, error,
         created_at, updated_at, attempt_count, max_attempts, next_attempt_at,
         idempotency_key)
        VALUES (?, ?, 'pdf_reprocess', 'queued', ?, NULL, NULL, ?, ?, 0, 3, ?, ?)""",
        (
            task_id,
            owner_id,
            json.dumps(task_payload, ensure_ascii=False),
            created,
            created,
            created,
            f"pdf-reprocess:{asset['id']}:{created}",
        ),
    )
    connection.commit()
    if uses_background_task_queue():
        task = row(connection, "SELECT * FROM processing_tasks WHERE id = ?", (task_id,))
        connection.close()
        return {"queued": True, "task": task}
    try:
        connection.execute(
            """UPDATE processing_tasks SET status = 'running', attempt_count = 1,
               locked_by = 'inline', lease_expires_at = ?, updated_at = ? WHERE id = ?""",
            ((datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(), now(), task_id),
        )
        connection.commit()
        connection.close()
        connection = None
        response = process_pdf_reprocess(task_payload)
        connection = connect()
        connection.execute(
            """UPDATE processing_tasks SET status = 'completed', result_json = ?, error = NULL,
               locked_by = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?""",
            (json.dumps({"draft_id": response["draft"]["id"]}, ensure_ascii=False), now(), task_id),
        )
        connection.commit()
        return response
    except Exception as error:
        if connection is None:
            connection = connect()
        connection.execute("UPDATE processing_tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?", (str(error)[:1000], now(), task_id))
        connection.commit()
        raise HTTPException(status_code=422, detail=f"重新识别失败：{error}") from error
    finally:
        if connection is not None:
            connection.close()


@app.post("/api/materials/{material_id}/reprocess/queue")
def enqueue_pdf_reprocess(material_id: str) -> dict[str, Any]:
    return _enqueue_pdf_reprocess(material_id)


@app.get("/api/materials/{material_id}/extraction-drafts/{draft_id}")
def get_extraction_draft(material_id: str, draft_id: str) -> dict[str, Any]:
    connection = connect()
    draft = row(connection, "SELECT * FROM extraction_drafts WHERE id = ? AND material_id = ? AND owner_id = ?", (draft_id, material_id, OWNER_ID))
    if not draft:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到识别草稿")
    blocks = rows(connection, "SELECT * FROM extraction_blocks WHERE draft_id = ? ORDER BY page_number, sort_order", (draft_id,))
    connection.close()
    return {"draft": draft, "blocks": blocks}


@app.post("/api/materials/{material_id}/extraction-drafts/{draft_id}/apply")
def apply_extraction_draft(material_id: str, draft_id: str, payload: ApplyExtractionInput) -> dict[str, Any]:
    connection = connect()
    material = row(connection, "SELECT * FROM materials WHERE id = ? AND owner_id = ?", (material_id, OWNER_ID))
    draft = row(connection, "SELECT * FROM extraction_drafts WHERE id = ? AND material_id = ? AND owner_id = ?", (draft_id, material_id, OWNER_ID))
    if not material or not draft:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料或识别草稿")
    included = [block for block in sorted(payload.blocks, key=lambda block: (block.page_number, block.sort_order)) if block.included and block.role in {"title", "body"}]
    text = "\n\n".join(block.text.strip() for block in included if block.text.strip())
    if not text:
        connection.close()
        raise HTTPException(status_code=422, detail="至少保留一个标题或正文块")
    version = row(connection, "SELECT MAX(version) AS version FROM material_revisions WHERE material_id = ?", (material_id,))
    revision_id = identifier("revision")
    connection.execute("INSERT INTO material_revisions VALUES (?, ?, ?, ?, 'layout_calibrated', ?, ?)", (revision_id, material_id, int(version["version"] or 0) + 1, text, payload.reason, now()))
    connection.execute(
        """UPDATE materials SET current_revision_id = ?, content_hash = ?, updated_at = ?,
        visibility = 'private', status = 'draft' WHERE id = ?""",
        (revision_id, hashlib.sha256(text.encode()).hexdigest(), now(), material_id),
    )
    connection.execute("DELETE FROM extraction_blocks WHERE draft_id = ?", (draft_id,))
    block_ids: list[str] = []
    for order, block in enumerate(payload.blocks, 1):
        block_id = block.id or identifier("block")
        block_ids.append(block_id)
        connection.execute("INSERT INTO extraction_blocks (id, draft_id, page_number, sort_order, text, role, included, confidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0.9, ?)", (block_id, draft_id, block.page_number, order, block.text.strip(), block.role, 1 if block.included else 0, now()))
    replace_segments(connection, material_id, revision_id, OWNER_ID, text, payload.unit, block_ids)
    connection.execute("UPDATE extraction_drafts SET status = 'applied', applied_revision_id = ? WHERE id = ?", (revision_id, draft_id))
    connection.commit()
    result = material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    connection.close()
    return result


@app.post("/api/materials/{material_id}/revisions")
def save_revision(material_id: str, payload: RevisionInput) -> dict[str, Any]:
    connection = connect()
    material = row(connection, "SELECT * FROM materials WHERE id = ? AND owner_id = ?", (material_id, OWNER_ID))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    version_row = row(connection, "SELECT MAX(version) AS version FROM material_revisions WHERE material_id = ?", (material_id,))
    revision_id = identifier("revision")
    connection.execute(
        "INSERT INTO material_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (revision_id, material_id, int(version_row["version"] or 0) + 1, payload.text, "manual_correction", payload.reason, now()),
    )
    connection.execute(
        """UPDATE materials SET current_revision_id = ?, content_hash = ?, updated_at = ?,
        visibility = 'private', status = 'draft' WHERE id = ?""",
        (revision_id, hashlib.sha256(payload.text.encode()).hexdigest(), now(), material_id),
    )
    replace_segments(connection, material_id, revision_id, OWNER_ID, payload.text)
    connection.commit()
    result = material_payload(connection, row(connection, "SELECT * FROM materials WHERE id = ?", (material_id,)) or {})
    connection.close()
    return result


def evaluation_payload(connection: sqlite3.Connection, run: dict[str, Any]) -> dict[str, Any]:
    results = rows(connection, "SELECT * FROM model_results WHERE evaluation_run_id = ? ORDER BY created_at", (run["id"],))
    try:
        snapshot = json.loads(run.get("snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        snapshot = {}
    selected_provider_ids = set(snapshot.get("provider_ids") or [])
    current_provider_ids = {result["provider_id"] for result in results}
    historical_results = compatible_completed_results(
        connection,
        run,
        snapshot,
        selected_provider_ids,
    )
    recovered_results = [
        result
        for result in historical_results
        if result["provider_id"] not in current_provider_ids
    ]
    results.extend(recovered_results)
    aggregate = aggregate_results(results)
    carried_provider_ids = sorted(
        set(snapshot.get("carried_provider_ids") or [])
        | {result["provider_id"] for result in recovered_results}
    )
    carry_status = snapshot.get("carry_status", "not_requested")
    if recovered_results and carry_status in {"not_requested", "base_not_found"}:
        carry_status = "reused_history"
    return {
        "run": {
            "id": run["id"],
            "attempt_id": run["attempt_id"],
            "status": aggregate["status"],
            "created_at": run.get("created_at"),
            "carried_provider_ids": carried_provider_ids,
            "carry_status": carry_status,
        },
        "results": results,
        "report": aggregate,
    }


@app.get("/api/materials/{material_id}/practice-state")
def get_practice_state(material_id: str, translation_id: str | None = None) -> dict[str, Any]:
    connection = connect()
    material = accessible_material(connection, material_id)
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    translation_record = None
    if translation_id:
        translation_record = row(connection, "SELECT * FROM translation_records WHERE id = ? AND owner_id = ? AND archived = 0 AND material_id = ?", (translation_id, OWNER_ID, material_id))
        if not translation_record:
            connection.close()
            raise HTTPException(status_code=404, detail="未找到该译文库记录，或它未关联当前材料")
        translation_record = translation_payload(connection, translation_record)
    revision_id = (translation_record or {}).get("revision_id") or material["current_revision_id"]
    context_key = f"translation:{translation_id}" if translation_id else "material"
    draft = row(connection, "SELECT * FROM practice_drafts WHERE owner_id = ? AND material_id = ? AND revision_id = ? AND context_key = ?", (OWNER_ID, material_id, revision_id, context_key))
    if not draft and translation_record:
        draft = {
            "id": None,
            "owner_id": str(CURRENT_OWNER_ID.get()),
            "material_id": material_id,
            "revision_id": revision_id,
            "answer_mode": translation_record.get("answer_mode") or "full",
            "text": translation_record.get("text") or "",
            "segment_translations_json": translation_record.get("segment_translations_json") or "[]",
            "selected_provider_ids": "[]",
            "duration_seconds": 0,
            "timer_seconds": 3600,
            "context_key": context_key,
            "translation_record_id": translation_id,
            "save_sequence": 0,
            "client_version": None,
            "updated_at": translation_record.get("updated_at"),
            "restored_from": "translation_library",
        }
    if translation_record and translation_record.get("attempt_id"):
        latest_run = row(connection, "SELECT * FROM evaluation_runs WHERE attempt_id = ? ORDER BY created_at DESC LIMIT 1", (translation_record["attempt_id"],))
        run = row(connection, "SELECT * FROM evaluation_runs WHERE attempt_id = ? AND status = 'completed' ORDER BY created_at DESC LIMIT 1", (translation_record["attempt_id"],))
    else:
        latest_run = row(connection, """
            SELECT evaluation_runs.* FROM evaluation_runs
            JOIN attempts ON attempts.id = evaluation_runs.attempt_id
            WHERE attempts.owner_id = ? AND attempts.material_id = ? AND attempts.revision_id = ?
            ORDER BY evaluation_runs.created_at DESC LIMIT 1
        """, (OWNER_ID, material_id, revision_id))
        run = row(connection, """
            SELECT evaluation_runs.* FROM evaluation_runs
            JOIN attempts ON attempts.id = evaluation_runs.attempt_id
            WHERE attempts.owner_id = ? AND attempts.material_id = ? AND attempts.revision_id = ?
              AND evaluation_runs.status = 'completed'
            ORDER BY evaluation_runs.created_at DESC LIMIT 1
        """, (OWNER_ID, material_id, revision_id))
    evaluation = evaluation_payload(connection, run) if run else None
    latest_evaluation = evaluation_payload(connection, latest_run) if latest_run else None
    connection.close()
    return {"draft": draft, "evaluation": evaluation, "latest_run": latest_evaluation, "translation": translation_record, "context_key": context_key, "revision_id": revision_id}


@app.put("/api/materials/{material_id}/practice-draft")
def save_practice_draft(material_id: str, payload: PracticeDraftInput) -> dict[str, Any]:
    connection = connect()
    material = accessible_material(connection, material_id)
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    revision_id = material["current_revision_id"]
    if payload.translation_record_id:
        translation_record = row(connection, "SELECT id, revision_id FROM translation_records WHERE id = ? AND owner_id = ? AND material_id = ? AND archived = 0", (payload.translation_record_id, OWNER_ID, material_id))
        if not translation_record:
            connection.close()
            raise HTTPException(status_code=422, detail="草稿关联的译文库记录不存在")
        revision_id = translation_record.get("revision_id") or revision_id
    expected_context = f"translation:{payload.translation_record_id}" if payload.translation_record_id else "material"
    if payload.context_key != expected_context:
        connection.close()
        raise HTTPException(status_code=422, detail="草稿上下文与译文记录不匹配")
    expected_segments = {item["id"] for item in rows(connection, "SELECT id FROM segments WHERE revision_id = ?", (revision_id,))}
    segment_translations = [item.model_dump() for item in payload.segment_translations if item.segment_id in expected_segments]
    saved_at = now()
    existing = row(connection, "SELECT * FROM practice_drafts WHERE owner_id = ? AND material_id = ? AND revision_id = ? AND context_key = ?", (OWNER_ID, material_id, revision_id, payload.context_key))
    if existing and int(existing.get("save_sequence") or 0) > payload.save_sequence:
        connection.close()
        return {**existing, "stale_ignored": True}
    connection.execute(
        """INSERT INTO practice_drafts
        (id, owner_id, material_id, revision_id, answer_mode, text, segment_translations_json, selected_provider_ids, duration_seconds, timer_seconds,
         context_key, translation_record_id, save_sequence, client_version, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(owner_id, material_id, revision_id, context_key) DO UPDATE SET
          answer_mode = excluded.answer_mode, text = excluded.text, segment_translations_json = excluded.segment_translations_json,
          selected_provider_ids = excluded.selected_provider_ids, duration_seconds = excluded.duration_seconds,
          timer_seconds = excluded.timer_seconds, translation_record_id = excluded.translation_record_id,
          save_sequence = excluded.save_sequence, client_version = excluded.client_version, updated_at = excluded.updated_at""",
        (identifier("practice_draft"), OWNER_ID, material_id, revision_id, payload.answer_mode, payload.text, json.dumps(segment_translations, ensure_ascii=False), json.dumps(payload.provider_ids), payload.duration_seconds, payload.timer_seconds,
         payload.context_key, payload.translation_record_id, payload.save_sequence, payload.client_version, saved_at),
    )
    connection.commit()
    saved = row(connection, "SELECT * FROM practice_drafts WHERE owner_id = ? AND material_id = ? AND revision_id = ? AND context_key = ?", (OWNER_ID, material_id, revision_id, payload.context_key))
    connection.close()
    return saved or {}


@app.post("/api/providers")
def create_provider(payload: ProviderInput) -> dict[str, Any]:
    provider_id = identifier("provider")
    if not payload.api_key or not payload.api_key.strip():
        raise HTTPException(status_code=422, detail="真实模型必须填写 API Key；密钥只保存到受保护的密钥存储。")
    base_url = normalized_provider_base(payload.provider_type, payload.base_url)
    if not base_url:
        raise HTTPException(status_code=422, detail="通用 OpenAI-compatible 模型必须填写 Base URL。")
    secret_ref = put_api_key(provider_id, payload.api_key.strip())
    connection = connect()
    connection.execute(
        "INSERT INTO provider_profiles (id, owner_id, label, provider_type, model, base_url, encrypted_key, key_present, is_demo, enabled, timeout_seconds, thinking_mode, reasoning_effort, api_style, created_at, secret_ref, connection_status) VALUES (?, ?, ?, ?, ?, ?, NULL, 1, 0, 1, ?, ?, ?, ?, ?, ?, 'unverified')",
        (provider_id, OWNER_ID, payload.label, payload.provider_type, payload.model, base_url, payload.timeout_seconds, payload.thinking_mode, payload.reasoning_effort, payload.api_style, now(), secret_ref),
    )
    connection.commit()
    result = row(connection, "SELECT id, owner_id, label, provider_type, model, base_url, key_present, is_demo, enabled, timeout_seconds, thinking_mode, reasoning_effort, api_style, created_at, connection_status, last_test_at, last_error FROM provider_profiles WHERE id = ?", (provider_id,))
    connection.close()
    return result or {}


@app.put("/api/providers/{provider_id}")
def update_provider(provider_id: str, payload: ProviderUpdateInput) -> dict[str, Any]:
    connection = connect()
    provider = row(connection, "SELECT * FROM provider_profiles WHERE id = ? AND owner_id = ?", (provider_id, OWNER_ID))
    if not provider:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到模型配置")
    base_url = normalized_provider_base(payload.provider_type, payload.base_url)
    secret_ref = provider.get("secret_ref") or provider_id
    key_present = provider["key_present"]
    if payload.api_key and payload.api_key.strip():
        secret_ref = put_api_key(provider_id, payload.api_key.strip())
        key_present = 1
    connection.execute(
        """UPDATE provider_profiles
        SET label = ?, provider_type = ?, model = ?, base_url = ?, timeout_seconds = ?, thinking_mode = ?, reasoning_effort = ?, api_style = ?, secret_ref = ?, key_present = ?,
            connection_status = 'unverified', last_test_at = NULL, last_error = NULL
        WHERE id = ?""",
        (payload.label, payload.provider_type, payload.model, base_url, payload.timeout_seconds, payload.thinking_mode, payload.reasoning_effort, payload.api_style, secret_ref, key_present, provider_id),
    )
    connection.commit()
    result = row(connection, "SELECT id, owner_id, label, provider_type, model, base_url, key_present, is_demo, enabled, timeout_seconds, thinking_mode, reasoning_effort, api_style, created_at, connection_status, last_test_at, last_error FROM provider_profiles WHERE id = ?", (provider_id,))
    connection.close()
    return result or {}


@app.delete("/api/providers/{provider_id}")
def delete_provider(provider_id: str) -> dict[str, bool]:
    connection = connect()
    provider = row(connection, "SELECT id, secret_ref FROM provider_profiles WHERE id = ? AND owner_id = ?", (provider_id, OWNER_ID))
    if not provider:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到模型配置")
    connection.execute("DELETE FROM provider_profiles WHERE id = ?", (provider_id,))
    connection.commit()
    connection.close()
    delete_api_key(provider)
    return {"ok": True}


CATEGORY_ALIASES = {
    "accuracy": "准确性", "准确": "准确性", "准确性": "准确性", "错译": "准确性", "词义": "准确性", "理解": "准确性",
    "completeness": "完整性", "完整": "完整性", "完整性": "完整性", "漏译": "完整性", "增译": "完整性",
    "terminology": "术语", "term": "术语", "术语": "术语",
    "proper noun": "专名", "proper_noun": "专名", "专名": "专名", "专有名词": "专名",
    "grammar": "语法", "语法": "语法",
    "expression": "自然度", "表达": "自然度", "自然度": "自然度", "搭配": "自然度",
    "style": "文体", "文体": "文体", "风格": "文体",
    "cohesion": "衔接", "衔接": "衔接", "逻辑": "衔接",
    "consistency": "一致性", "一致性": "一致性",
}


def normalize_category(value: Any) -> tuple[str, str]:
    raw = str(value or "其他").strip() or "其他"
    key = unicodedata.normalize("NFKC", raw).strip().lower()
    return CATEGORY_ALIASES.get(key, "其他"), raw


def locate_quote(text: str, quote: str) -> tuple[int | None, int | None]:
    quote = str(quote or "").strip()
    if not quote:
        return None, None
    index = text.find(quote)
    return (index, index + len(quote)) if index >= 0 else (None, None)


def quoted_candidates(value: Any) -> list[str]:
    text = str(value or "")
    candidates: list[str] = []
    for pattern in (r"[‘“「『]([^’”」』]+)[’”」』]", r"'([^'\n]+)'", r'"([^"\n]+)"'):
        for match in re.finditer(pattern, text):
            candidate = match.group(1).strip()
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    return candidates


def recover_issue_quotes(issue: dict[str, Any], source: str, target: str) -> None:
    context = f"{issue.get('reason', '')}\n{issue.get('suggestion', '')}"
    candidates = quoted_candidates(context)

    def labeled_candidate(labels: tuple[str, ...], text: str) -> str:
        for candidate in candidates:
            candidate_at = context.find(candidate)
            prefix = context[max(0, candidate_at - 18):candidate_at]
            if any(label in prefix for label in labels) and candidate in text:
                return candidate
        return ""

    source_quote = str(issue.get("source_quote") or "").strip()
    target_quote = str(issue.get("target_quote") or "").strip()
    if not source_quote or locate_quote(source, source_quote)[0] is None:
        recovered = labeled_candidate(("原文", "中文原文", "日文原文"), source)
        if not recovered:
            recovered = next(
                (candidate for candidate in candidates if candidate in source and candidate not in target),
                "",
            )
        if recovered:
            issue["source_quote"] = recovered
    if not target_quote or locate_quote(target, target_quote)[0] is None:
        recovered = labeled_candidate(("考生译文", "个人译文", "译文"), target)
        if not recovered:
            recovered = next(
                (candidate for candidate in candidates if candidate in target and candidate not in source),
                "",
            )
        if recovered:
            issue["target_quote"] = recovered


def enrich_issue_locations(issues: list[dict[str, Any]], source: str, target: str, segments: list[dict[str, Any]] | None = None, answers: dict[str, str] | None = None) -> list[dict[str, Any]]:
    segments = segments or []
    answers = answers or {}
    source_offsets = {item["id"]: source.find(item["text"]) for item in segments}
    target_offsets: dict[str, int] = {}
    cursor = 0
    for item in segments:
        answer = answers.get(item["id"], "")
        target_offsets[item["id"]] = cursor
        cursor += len(answer) + 2
    for issue in issues:
        recover_issue_quotes(issue, source, target)
        category, raw_category = normalize_category(issue.get("raw_category") or issue.get("category"))
        issue["category"] = category
        issue["raw_category"] = raw_category
        segment_id = issue.get("segment_id")
        source_start = source_end = target_start = target_end = None
        if segment_id and segment_id in source_offsets:
            segment = next((item for item in segments if item["id"] == segment_id), None)
            local_source = locate_quote(segment["text"] if segment else "", issue.get("source_quote", ""))
            if local_source[0] is not None and source_offsets[segment_id] >= 0:
                source_start, source_end = source_offsets[segment_id] + local_source[0], source_offsets[segment_id] + local_source[1]
            local_target = locate_quote(answers.get(segment_id, ""), issue.get("target_quote", ""))
            if local_target[0] is not None:
                target_start, target_end = target_offsets.get(segment_id, 0) + local_target[0], target_offsets.get(segment_id, 0) + local_target[1]
        if source_start is None:
            source_start, source_end = locate_quote(source, issue.get("source_quote", ""))
        if target_start is None:
            target_start, target_end = locate_quote(target, issue.get("target_quote", ""))
        located_count = int(source_start is not None) + int(target_start is not None)
        issue.update({
            "source_start": source_start, "source_end": source_end,
            "target_start": target_start, "target_end": target_end,
            "location_status": "located" if located_count == 2 else "partial" if located_count == 1 else "unlocated",
        })
    return issues


REVIEW_STRENGTH_ALIASES = (
    "strengths",
    "positives",
    "positive",
    "advantages",
    "highlights",
    "pros",
    "优点",
    "亮点",
)
FEEDBACK_TEXT_KEYS = (
    "items",
    "text",
    "content",
    "description",
    "detail",
    "message",
    "value",
    "label",
    "summary",
)
FEEDBACK_LIST_PREFIX = re.compile(r"^\s*(?:[-*•●▪◦]|(?:\d+|[一二三四五六七八九十]+)[.、）)])\s*")


def normalize_feedback_strings(value: Any) -> list[str]:
    """Return a stable text-list contract for permissive model JSON outputs."""

    items: list[str] = []

    def collect(candidate: Any) -> None:
        if isinstance(candidate, BaseModel):
            candidate = candidate.model_dump()
        if isinstance(candidate, str):
            text = candidate.strip()
            if not text:
                return
            # Some compatible relays serialize a JSON array into a string.
            # Decode only containers so ordinary prose is never reparsed.
            if text[:1] in "[{":
                try:
                    decoded = json.loads(text)
                except json.JSONDecodeError:
                    decoded = None
                if isinstance(decoded, (dict, list)):
                    collect(decoded)
                    return
            lines = [
                FEEDBACK_LIST_PREFIX.sub("", line).strip()
                for line in text.splitlines()
            ]
            items.extend(line for line in lines if line)
            return
        if isinstance(candidate, dict):
            for key in REVIEW_STRENGTH_ALIASES + FEEDBACK_TEXT_KEYS:
                if key in candidate:
                    collect(candidate[key])
                    return
            return
        if isinstance(candidate, (list, tuple, set)):
            for item in candidate:
                collect(item)

    collect(value)
    normalized = list(dict.fromkeys(item for item in items if item))
    # Earlier normalization treated a scalar string as an iterable and stored
    # one item per character. Recover that shape too, regardless of provider.
    if len(normalized) > 1 and all(len(item.strip()) <= 1 for item in normalized):
        collapsed = "".join(normalized).strip()
        return [collapsed] if collapsed else []
    return normalized


def evaluation_strengths(data: dict[str, Any]) -> list[str]:
    """Read the canonical field first, then common third-party aliases."""

    for key in REVIEW_STRENGTH_ALIASES:
        if key not in data:
            continue
        strengths = normalize_feedback_strings(data[key])
        if strengths:
            return strengths
    return []


def normalize_result(data: Any) -> dict[str, Any]:
    if isinstance(data, BaseModel):
        data = data.model_dump()
    if not isinstance(data, dict):
        raise ValueError("模型未返回对象")
    dimensions = data.get("dimensions", {})
    issues = data.get("issues", [])
    if not isinstance(dimensions, dict) or not isinstance(issues, list):
        raise ValueError("模型结果字段不完整")
    severity_values = {"critical", "major", "minor", "uncertain"}
    clean_issues = []
    for item in issues:
        if not isinstance(item, dict):
            continue
        severity = item.get("severity", "uncertain")
        category, raw_category = normalize_category(item.get("category", "其他"))
        clean_issues.append({
            "severity": severity if severity in severity_values else "uncertain",
            "category": category,
            "raw_category": raw_category,
            "source_quote": str(item.get("source_quote", "")),
            "target_quote": str(item.get("target_quote", "")),
            "reason": str(item.get("reason", "")),
            "suggestion": str(item.get("suggestion", "")),
            "confidence": max(0.0, min(1.0, float(item.get("confidence", 0.5)))),
            "segment_id": str(item.get("segment_id")) if item.get("segment_id") else None,
            "source_start": None,
            "source_end": None,
            "target_start": None,
            "target_end": None,
            "location_status": "unlocated",
        })
    scores = {key: max(0, min(100, float(dimensions.get(key, 0)))) for key in ["accuracy", "completeness", "expression", "style", "terminology"]}
    total = data.get("total_score")
    if not isinstance(total, (int, float)):
        total = scores["accuracy"] * 0.35 + scores["completeness"] * 0.2 + scores["expression"] * 0.25 + scores["style"] * 0.1 + scores["terminology"] * 0.1
    return {
        "total_score": max(0, min(100, float(total))),
        "dimensions": scores,
        "issues": clean_issues,
        "strengths": evaluation_strengths(data),
        "summary": str(data.get("summary", "")),
    }


def parse_model_json(content: str) -> dict[str, Any]:
    cleaned = str(content or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, count=1, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned, count=1)
    start = cleaned.find("{")
    if start < 0:
        raise ValueError("模型返回内容中没有 JSON 对象")
    try:
        parsed, _ = json.JSONDecoder().raw_decode(cleaned[start:])
    except json.JSONDecodeError as error:
        raise ValueError(f"模型返回的 JSON 无法解析：第 {error.lineno} 行第 {error.colno} 列") from error
    if not isinstance(parsed, dict):
        raise ValueError("模型返回的 JSON 顶层必须是对象")
    return parsed


def normalized_provider_base(provider_type: str, configured_base: str | None) -> str:
    defaults = {"openai": "https://api.openai.com/v1", "deepseek": "https://api.deepseek.com"}
    base_url = str(configured_base or defaults.get(provider_type) or "").strip().rstrip("/")
    # Users often paste the endpoint shown in a relay's documentation rather
    # than its API root. Store the root so request construction never produces
    # `/chat/completions/chat/completions` or `/responses/responses`.
    base_url = re.sub(r"/(?:chat/completions|responses)$", "", base_url, flags=re.IGNORECASE)
    if provider_type == "deepseek" and base_url.endswith("/v1"):
        # DeepSeek's native endpoint is /chat/completions under its root base.
        # Accept an old /v1 entry but normalize it to the documented base.
        base_url = base_url[:-3]
    if not base_url:
        raise HTTPException(status_code=422, detail="通用 OpenAI-compatible 模型必须填写 Base URL")
    return base_url


def provider_base_url(provider: dict[str, Any]) -> str:
    return normalized_provider_base(provider.get("provider_type", "openai_compatible"), provider.get("base_url"))


def provider_request_base_url(provider: dict[str, Any]) -> str:
    """Return the API root selected for this one compatibility attempt."""

    override = provider.get("_request_base_url")
    if override:
        return normalized_provider_base(
            provider.get("provider_type", "openai_compatible"),
            str(override),
        )
    return provider_base_url(provider)


def versioned_api_root_candidate(provider: dict[str, Any]) -> str | None:
    """Offer ``/v1`` once for a bare OpenAI-compatible host.

    The configured URL remains the primary request target.  Some relays publish
    both a dashboard at the bare host and their OpenAI-compatible API under
    ``/v1``; trying this candidate only after a protocol or endpoint failure
    lets us recover those configurations without breaking relays whose API
    intentionally lives at the host root.
    """

    if provider.get("provider_type") == "deepseek":
        return None
    base_url = provider_base_url(provider)
    parsed = urlparse(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or (parsed.hostname or "").lower() == "api.deepseek.com"
        or parsed.path.rstrip("/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None
    return f"{base_url.rstrip('/')}/v1"


def use_versioned_api_root_candidate(provider: dict[str, Any]) -> bool:
    """Switch an in-flight request to its one safe alternate API root."""

    candidate = versioned_api_root_candidate(provider)
    if not candidate or provider_request_base_url(provider) == candidate:
        return False
    provider["_request_base_url"] = candidate
    return True


class ProviderHTTPError(ValueError):
    """A stable representation of an upstream OpenAI-shaped HTTP failure."""

    def __init__(
        self,
        api_label: str,
        status_code: int,
        detail: str,
        *,
        content_type: str = "",
    ) -> None:
        self.api_label = api_label
        self.status_code = status_code
        self.detail = detail
        self.content_type = content_type
        super().__init__(f"{api_label} HTTP {status_code}：{detail}")


def upstream_content_type(response: Any) -> str:
    headers = getattr(response, "headers", {}) or {}
    return str(headers.get("content-type") or headers.get("Content-Type") or "").lower()


def upstream_error_detail(response: Any) -> str:
    """Extract a concise error without leaking a relay's HTML error document."""

    content_type = upstream_content_type(response)
    text = str(getattr(response, "text", "") or "").strip()
    looks_like_html = "text/html" in content_type or bool(
        re.search(r"<(?:!doctype|html|head|body)\b", text, re.IGNORECASE)
    )
    if looks_like_html:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        title = re.sub(r"\s+", " ", title_match.group(1)).strip()[:240] if title_match else ""
        return f"上游网关返回 HTML 错误页{f'（{title}）' if title else ''}"
    payload: Any = None
    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        pass
    if isinstance(payload, dict):
        error_payload = payload.get("error", payload)
        if isinstance(error_payload, dict):
            message = error_payload.get("message") or error_payload.get("detail")
            code = error_payload.get("code") or error_payload.get("type")
            if message:
                return f"{message}（{code}）"[:700] if code else str(message)[:700]
        elif error_payload:
            return str(error_payload)[:700]
        for key in ("detail", "message"):
            if payload.get(key):
                return str(payload[key])[:700]
    cleaned = re.sub(r"\s+", " ", text).strip()
    return cleaned[:700] or str(getattr(response, "reason_phrase", "") or "上游服务请求失败")


def upstream_json(response: Any, api_label: str) -> dict[str, Any]:
    """Decode a successful upstream response and reject proxy pages explicitly."""

    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError) as error:
        content_type = upstream_content_type(response)
        detail = upstream_error_detail(response)
        if "HTML 错误页" in detail:
            raise ValueError(f"{api_label} 返回了 HTML 页面而不是模型 JSON；{detail}") from error
        type_label = content_type.split(";", 1)[0] or "未知 Content-Type"
        raise ValueError(f"{api_label} 返回的响应不是有效 JSON（{type_label}）") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{api_label} 返回的 JSON 顶层不是对象")
    return payload


def readable_model_error(error: Exception, timeout_seconds: int | None = None) -> str:
    """Turn transport/JSON failures into stable learner-facing diagnostics."""
    if isinstance(error, httpx.TimeoutException):
        seconds = timeout_seconds or 0
        return f"请求超时（{seconds} 秒）" if seconds else "请求超时"
    if isinstance(error, httpx.ConnectError):
        return "无法连接模型服务，请检查 Base URL、网络或代理设置"
    if is_provider_transport_disconnect(error):
        return "中转服务在返回响应前断开连接；系统已尝试兼容请求与标准 API 根路径，请稍后重试"
    if isinstance(error, json.JSONDecodeError):
        return f"模型返回的内容不是有效 JSON（第 {error.lineno} 行第 {error.colno} 列）"
    if isinstance(error, ProviderHTTPError):
        if error.status_code in {408, 524}:
            return f"中转站等待上游模型超时（HTTP {error.status_code}）；已尝试兼容请求，建议稍后重试或调高中转站超时限制"
        if error.status_code in {502, 503, 504, 520, 521, 522, 523}:
            return f"中转站上游网关暂时不可用（HTTP {error.status_code}）；已尝试兼容请求，请稍后重试"
        return str(error)[:700]
    if is_reasoning_exhaustion(error):
        return "模型把输出额度耗尽在推理内容中；已自动关闭推理并增加一次输出额度后仍未生成最终 JSON"
    if is_responses_transport_fallback_error(error):
        return "中转服务的 Responses API 网关不可用；已依次尝试精简请求、标准 API 根路径和 Chat Completions 兼容接口后仍未成功"
    message = str(error).strip()
    normalized = message.lower()
    if "temperature" in normalized and any(
        marker in normalized
        for marker in ("unsupported", "doesn't support", "does not support", "only temperature")
    ):
        return "模型服务不接受 temperature 参数；请重试，或在模型设置中使用 Chat Completions 接口"
    if "must contain the word 'json'" in normalized or 'must contain the word "json"' in normalized:
        return "中转服务要求提示词显式包含 json；请重试，若仍失败请在模型设置中使用 Chat Completions 接口"
    if "response_format" in normalized or "json_object" in normalized or "text.format" in normalized:
        return "模型服务不支持当前结构化输出参数；系统会改用兼容 JSON 请求"
    return message[:700] if message else error.__class__.__name__


def is_reasoning_exhaustion(error: Exception) -> bool:
    message = str(error).lower()
    return "finish_reason=length" in message and "reasoning_content" in message


def build_review_body(language_pair: str, prompt: str, source: str, target: str, reference: str) -> str:
    if language_pair == "zh-ja":
        source_label, target_label = "中文原文", "日语考生译文"
    else:
        source_label, target_label = "日文原文", "中文考生译文"
    return (
        f"{prompt}\n\n【不可省略的定位字段约束】\n{REVIEW_OUTPUT_CONTRACT}"
        "\n\n【输出格式】只返回一个完整、合法的 json 对象；不要输出 Markdown、解释或思考过程。"
        f"\n\n【{source_label}】\n{source}\n\n【{target_label}】\n{target}"
        f"\n\n【参考译文】\n{reference or '未提供'}"
    )


def build_reference_body(language_pair: str, prompt: str, source: str, user_translation: str) -> str:
    source_label = "中文原文" if language_pair == "zh-ja" else "日文原文"
    target_label = "日语" if language_pair == "zh-ja" else "中文"
    context = f"\n\n【用户当前{target_label}译文，仅作参考】\n{user_translation}" if user_translation.strip() else ""
    return f"{prompt}\n\n【{source_label}】\n{source}{context}"


GPT5_MODEL_PATTERN = re.compile(r"(?<![a-z0-9])gpt[-_]?5(?:[._-]|$)", re.IGNORECASE)
DEEPSEEK_MODEL_PATTERN = re.compile(r"(?<![a-z0-9])deepseek(?:[._-]|$)", re.IGNORECASE)
REASONING_EXHAUSTION_RETRY_MAX_TOKENS = 16_384
# A full CATTI report can be large, but requesting an 8k completion from an
# OpenAI-shaped relay is a frequent source of gateway timeouts.  The previous
# desktop fallback used a ~3k request, which is ample for the report schema.
# Keep direct vendor endpoints unconstrained; use a conservative envelope for
# intermediate gateways and one smaller retry if their gateway times out.
RELAY_STRUCTURED_OUTPUT_MAX_TOKENS = 3_000
RELAY_GATEWAY_RETRY_MAX_TOKENS = 2_048
DIRECT_MODEL_API_HOSTS = frozenset({"api.openai.com", "api.deepseek.com"})


def is_gpt5_family(provider: dict[str, Any]) -> bool:
    """Recognize public GPT-5 aliases without coupling to one relay vendor."""

    return bool(GPT5_MODEL_PATTERN.search(str(provider.get("model") or "")))


def is_deepseek_family(provider: dict[str, Any]) -> bool:
    """Recognize DeepSeek models even when a relay is saved as generic OpenAI."""

    return provider.get("provider_type") == "deepseek" or bool(
        DEEPSEEK_MODEL_PATTERN.search(str(provider.get("model") or ""))
    )


def is_official_openai_endpoint(provider: dict[str, Any]) -> bool:
    """Responses is the automatic default only for OpenAI's actual endpoint."""

    configured_base = str(provider.get("base_url") or "https://api.openai.com/v1")
    host = (urlparse(configured_base).hostname or "").lower()
    return host == "api.openai.com"


def is_indirect_model_gateway(provider: dict[str, Any]) -> bool:
    """Whether requests traverse an OpenAI-compatible relay instead of a direct API.

    A relay can accept a short connection check while imposing much tighter
    output and upstream time limits on a long structured request.  The host is
    intentionally used instead of the saved provider type: users commonly
    save a GPT relay as either ``openai`` or ``openai_compatible``.
    """

    host = (urlparse(provider_base_url(provider)).hostname or "").lower()
    return host not in DIRECT_MODEL_API_HOSTS


def relay_structured_output_budget(provider: dict[str, Any], requested_tokens: int) -> int:
    """Keep long JSON jobs within the envelope most compatible relays support."""

    if is_indirect_model_gateway(provider):
        return min(requested_tokens, RELAY_STRUCTURED_OUTPUT_MAX_TOKENS)
    return requested_tokens


def resolved_provider_api_style(provider: dict[str, Any]) -> str:
    api_style = str(provider.get("api_style") or "auto").strip().lower()
    if api_style not in {"auto", "responses", "chat_completions"}:
        api_style = "auto"
    if api_style == "auto":
        # Third-party GPT relays frequently expose an OpenAI-shaped model name
        # but only implement Chat Completions.  Starting them on /responses
        # creates an avoidable 404/504 before the compatibility fallback can
        # recover, so reserve Responses auto-selection for the official host.
        return (
            "responses"
            if provider.get("provider_type") == "openai"
            and is_official_openai_endpoint(provider)
            else "chat_completions"
        )
    return api_style


def messages_with_json_instruction(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Put a lowercase ``json`` instruction in user content for strict relays.

    Several OpenAI-compatible gateways validate this before they inspect a
    system message or ``response_format``.  Keeping it in the final user
    message works for both Chat Completions and Responses without changing the
    model's actual review task.
    """

    prepared = [
        {"role": str(item.get("role") or "user"), "content": str(item.get("content") or "")}
        for item in messages
    ]
    for item in reversed(prepared):
        if item["role"] == "user":
            if "json" not in item["content"].lower():
                item["content"] += (
                    "\n\nReturn exactly one valid json object. "
                    "Do not add Markdown, prose, or reasoning outside that json object."
                )
            return prepared
    prepared.append(
        {
            "role": "user",
            "content": "Return exactly one valid json object and no surrounding prose.",
        }
    )
    return prepared


def should_send_temperature(provider: dict[str, Any]) -> bool:
    if provider.get("_omit_temperature") or is_gpt5_family(provider):
        return False
    return True


def should_send_reasoning_effort(provider: dict[str, Any]) -> bool:
    return (
        not provider.get("_omit_reasoning_effort")
        and provider.get("reasoning_effort") not in {None, "", "standard"}
    )


def chat_completion_payload(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    json_mode: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": provider["model"], "messages": messages}
    if is_gpt5_family(provider) and not provider.get("_use_legacy_max_tokens"):
        # GPT-5-compatible endpoints commonly reject the legacy budget field.
        payload["max_completion_tokens"] = max_tokens
    else:
        payload["max_tokens"] = max_tokens

    thinking_mode = provider.get("thinking_mode") or "disabled"
    if is_deepseek_family(provider):
        # DeepSeek V4 exposes this as OpenAI-compatible `thinking` plus an
        # optional `reasoning_effort`. Keep disabled as the default because a
        # structured review must have room for a final JSON response.
        if thinking_mode != "auto" and not provider.get("_omit_thinking"):
            payload["thinking"] = {"type": thinking_mode}
        if thinking_mode == "enabled" and should_send_reasoning_effort(provider):
            payload["reasoning_effort"] = provider["reasoning_effort"]
        if thinking_mode != "enabled" and should_send_temperature(provider):
            payload["temperature"] = 0.2
    else:
        if should_send_temperature(provider):
            payload["temperature"] = 0.2
        if should_send_reasoning_effort(provider):
            payload["reasoning_effort"] = provider["reasoning_effort"]
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    return payload


def responses_completion_payload(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    json_mode: bool,
) -> dict[str, Any]:
    instructions = "\n\n".join(
        item["content"] for item in messages if item.get("role") == "system"
    )
    input_messages = [
        {"role": item.get("role", "user"), "content": item.get("content", "")}
        for item in messages
        if item.get("role") != "system"
    ]
    payload: dict[str, Any] = {
        "model": provider["model"],
        "input": input_messages,
    }
    if provider.get("_use_legacy_responses_max_tokens"):
        payload["max_tokens"] = max_tokens
    else:
        payload["max_output_tokens"] = max_tokens
    if not provider.get("_omit_responses_store"):
        payload["store"] = False
    if instructions:
        payload["instructions"] = instructions
    if should_send_reasoning_effort(provider):
        payload["reasoning"] = {"effort": provider["reasoning_effort"]}
    if json_mode:
        payload["text"] = {"format": {"type": "json_object"}}
    return payload


def model_text_part(value: Any) -> str:
    """Read the text shapes used by OpenAI and common compatible relays."""

    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    text = value.get("text")
    if isinstance(text, str):
        return text
    if isinstance(text, dict):
        nested = text.get("value") or text.get("text")
        return nested if isinstance(nested, str) else ""
    value_text = value.get("value")
    return value_text if isinstance(value_text, str) else ""


async def raw_chat_completion(
    provider: dict[str, Any],
    api_key: str,
    messages: list[dict[str, str]],
    max_tokens: int = 3000,
    json_mode: bool = False,
) -> str:
    base_url = provider_request_base_url(provider)
    if not base_url:
        raise ValueError("该模型未配置 Base URL")
    active_messages = messages_with_json_instruction(messages) if json_mode else messages
    api_style = resolved_provider_api_style(provider)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    timeout_seconds = provider["timeout_seconds"]
    if api_style == "responses":
        response_payload = responses_completion_payload(
            provider,
            active_messages,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            response = await client.post(
                f"{base_url}/responses",
                headers=headers,
                json=response_payload,
            )
            if response.is_error:
                raise ProviderHTTPError(
                    "Responses API",
                    response.status_code,
                    upstream_error_detail(response),
                    content_type=upstream_content_type(response),
                )
            result = upstream_json(response, "Responses API")
        content = result.get("output_text")
        if not content:
            content = "".join(
                model_text_part(part)
                for item in result.get("output", [])
                if isinstance(item, dict) and item.get("type") == "message"
                for part in item.get("content", [])
                if isinstance(part, dict) and part.get("type") in {"output_text", "text"}
            )
        if not isinstance(content, str) or not content.strip():
            raise ValueError(
                f"Responses API 未返回可用文本（status={result.get('status', 'unknown')}）"
            )
        return content

    payload = chat_completion_payload(
        provider,
        active_messages,
        max_tokens=max_tokens,
        json_mode=json_mode,
    )
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        response = await client.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=payload,
        )
        if response.is_error:
            raise ProviderHTTPError(
                "Chat Completions API",
                response.status_code,
                upstream_error_detail(response),
                content_type=upstream_content_type(response),
            )
        response_payload = upstream_json(response, "Chat Completions API")
        choices = response_payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("Chat Completions API 响应缺少 choices[0]")
        choice = choices[0]
        message = choice.get("message") or {}
        if not isinstance(message, dict):
            message = {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                model_text_part(part)
                for part in content
            )
        if not content:
            # Older OpenAI-compatible APIs sometimes expose completion text on
            # the choice itself even when serving the chat endpoint.
            content = choice.get("text")
    if not isinstance(content, str) or not content.strip():
        finish_reason = choice.get("finish_reason", "unknown")
        raise ValueError(
            "模型未返回可用文本"
            f"（finish_reason={finish_reason}，响应包含字段：{', '.join(message.keys()) or '无'}）"
        )
    return content


def is_parameter_error(error: Exception, parameter: str) -> bool:
    message = str(error).lower()
    return parameter.lower() in message and any(
        marker in message
        for marker in (
            "unsupported",
            "not support",
            "doesn't support",
            "does not support",
            "not allowed",
            "only ",
            "invalid",
            "unknown parameter",
            "unknown field",
        )
    )


def is_structured_output_compatibility_error(error: Exception) -> bool:
    message = str(error).lower()
    return any(
        marker in message
        for marker in (
            "response_format",
            "json_object",
            "text.format",
            "structured output",
            "structured-output",
            "json mode",
            "must contain the word 'json'",
            'must contain the word "json"',
        )
    )


RELAY_GATEWAY_STATUS_CODES = frozenset(
    {500, 502, 503, 504, 520, 521, 522, 523, 524}
)


def is_provider_transport_disconnect(error: Exception) -> bool:
    """Detect a relay that closes a request before it can return HTTP JSON."""

    if isinstance(error, (httpx.RemoteProtocolError, httpx.ReadError)):
        return True
    message = str(error).lower()
    return any(
        marker in message
        for marker in (
            "server disconnected without sending a response",
            "connection reset by peer",
            "connection was reset",
            "remote protocol error",
        )
    )


def is_responses_compact_retry_error(error: Exception) -> bool:
    """Whether a Responses request should be retried with optional fields removed."""

    if is_provider_transport_disconnect(error):
        return True
    if isinstance(error, ProviderHTTPError):
        return (
            error.api_label == "Responses API"
            and error.status_code in RELAY_GATEWAY_STATUS_CODES
        )
    message = str(error).lower()
    return any(f"http {status}" in message for status in RELAY_GATEWAY_STATUS_CODES)


def is_api_root_compatibility_error(error: Exception) -> bool:
    """Whether a bare relay host is worth retrying through its standard ``/v1`` root."""

    if is_provider_transport_disconnect(error):
        return True
    if isinstance(error, ProviderHTTPError):
        return error.status_code in {404, 405, *RELAY_GATEWAY_STATUS_CODES}
    message = str(error).lower()
    if any(f"http {status}" in message for status in (404, 405, *RELAY_GATEWAY_STATUS_CODES)):
        return True
    return "html" in message or "choices[0]" in message


def is_responses_transport_fallback_error(error: Exception) -> bool:
    """Whether an alternate Chat Completions request is worth one retry.

    Many relay services expose an incomplete or overloaded Responses endpoint
    while their legacy Chat Completions endpoint remains available.  A gateway
    5xx response has no usable model result, so switching endpoint once is a
    practical compatibility fallback without retrying a completed response.
    """

    if is_provider_transport_disconnect(error):
        return True
    if isinstance(error, ProviderHTTPError):
        return error.api_label == "Responses API" and error.status_code in {
            404, 405, *RELAY_GATEWAY_STATUS_CODES,
        }
    message = str(error).lower()
    return any(
        f"responses api http {status}" in message
        for status in (404, 405, *RELAY_GATEWAY_STATUS_CODES)
    ) or ("/responses" in message and "not found" in message)


def is_chat_gateway_timeout(error: Exception) -> bool:
    """Identify an upstream 5xx returned by a Chat Completions relay."""

    if isinstance(error, ProviderHTTPError):
        return error.api_label == "Chat Completions API" and error.status_code in {
            *RELAY_GATEWAY_STATUS_CODES,
        }
    message = str(error).lower()
    if "responses api" in message:
        return False
    return any(
        f"http {status}" in message
        for status in RELAY_GATEWAY_STATUS_CODES
    )


def expanded_reasoning_retry_budget(max_tokens: int) -> int:
    """Give a DeepSeek-style hidden reasoning pass room to reach final JSON.

    A failed structured review receives only one expanded retry.  The cap keeps
    the fallback bounded for providers with very high caller-supplied limits.
    """

    return max(max_tokens, min(max_tokens * 2, REASONING_EXHAUSTION_RETRY_MAX_TOKENS))


def is_model_json_error(error: Exception) -> bool:
    message = str(error).lower()
    return "json" in message and (
        "无法解析" in message or "没有 json" in message or "顶层必须是对象" in message
    )


async def portable_json_completion(
    provider: dict[str, Any],
    api_key: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 8192,
    normalizer: Callable[[dict[str, Any]], dict[str, Any]] = normalize_result,
) -> dict[str, Any]:
    """Request a review JSON object across official APIs and compatible relays.

    The fallback sequence only removes an API feature after the gateway rejects
    that feature.  It avoids SDK-injected parameters (notably temperature for
    GPT-5), while preserving JSON instructions when a relay lacks structured
    output support altogether.
    """

    active_provider = dict(provider)
    active_messages = messages_with_json_instruction(messages)
    use_json_mode = True
    active_max_tokens = relay_structured_output_budget(active_provider, max_tokens)
    seen_attempts: set[tuple[Any, ...]] = set()
    last_error: Exception | None = None

    for _ in range(9):
        signature = (
            resolved_provider_api_style(active_provider),
            provider_request_base_url(active_provider),
            use_json_mode,
            bool(active_provider.get("_omit_temperature")),
            bool(active_provider.get("_omit_reasoning_effort")),
            bool(active_provider.get("_omit_thinking")),
            bool(active_provider.get("_use_legacy_max_tokens")),
            bool(active_provider.get("_use_legacy_responses_max_tokens")),
            bool(active_provider.get("_omit_responses_store")),
            active_max_tokens,
            bool(active_provider.get("_retried_reasoning_exhaustion")),
            bool(active_provider.get("_retried_responses_compact")),
            bool(active_provider.get("_retried_relay_gateway")),
        )
        if signature in seen_attempts:
            break
        seen_attempts.add(signature)
        try:
            message = await raw_chat_completion(
                active_provider,
                api_key,
                active_messages,
                max_tokens=active_max_tokens,
                json_mode=use_json_mode,
            )
            return normalizer(parse_model_json(message))
        except Exception as error:
            last_error = error
            if is_parameter_error(error, "temperature") and not active_provider.get(
                "_omit_temperature"
            ):
                active_provider["_omit_temperature"] = True
                continue
            if is_parameter_error(error, "reasoning_effort") and not active_provider.get(
                "_omit_reasoning_effort"
            ):
                active_provider["_omit_reasoning_effort"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "reasoning")
                and not active_provider.get("_omit_reasoning_effort")
            ):
                # Responses sends this as ``reasoning: {effort: ...}``, so a
                # relay can reject it without ever mentioning reasoning_effort.
                active_provider["_omit_reasoning_effort"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "max_output_tokens")
                and not active_provider.get("_use_legacy_responses_max_tokens")
            ):
                active_provider["_use_legacy_responses_max_tokens"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "store")
                and not active_provider.get("_omit_responses_store")
            ):
                active_provider["_omit_responses_store"] = True
                continue
            if (
                is_deepseek_family(active_provider)
                and is_parameter_error(error, "thinking")
                and not active_provider.get("_omit_thinking")
            ):
                active_provider["_omit_thinking"] = True
                continue
            if (
                is_parameter_error(error, "max_completion_tokens")
                and is_gpt5_family(active_provider)
                and not active_provider.get("_use_legacy_max_tokens")
            ):
                active_provider["_use_legacy_max_tokens"] = True
                continue
            if (
                is_parameter_error(error, "max_tokens")
                and is_gpt5_family(active_provider)
                and active_provider.get("_use_legacy_max_tokens")
            ):
                # A few GPT relays only accept the modern field.  This branch
                # matters after the compact gateway retry below, where we try
                # the older field first to match older OpenAI-compatible APIs.
                active_provider["_use_legacy_max_tokens"] = False
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_responses_compact_retry_error(error)
                and not active_provider.get("_retried_responses_compact")
            ):
                # A successful short connection probe does not prove that a
                # relay can forward a long structured Responses request with
                # reasoning and text.format. Keep the Responses protocol, but
                # remove those optional fields before considering Chat.
                active_provider["_retried_responses_compact"] = True
                active_provider["_omit_reasoning_effort"] = True
                active_max_tokens = min(
                    active_max_tokens,
                    RELAY_GATEWAY_RETRY_MAX_TOKENS,
                )
                use_json_mode = False
                continue
            if is_api_root_compatibility_error(error) and use_versioned_api_root_candidate(
                active_provider
            ):
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_responses_transport_fallback_error(error)
            ):
                active_provider["api_style"] = "chat_completions"
                continue
            if (
                is_indirect_model_gateway(active_provider)
                and is_chat_gateway_timeout(error)
                and not active_provider.get("_retried_relay_gateway")
            ):
                # The caller has received a real gateway 5xx, not a local
                # timeout.  Retry exactly once with the older OpenAI-shaped
                # request that relays tend to handle best: a smaller output
                # allowance and prompt-directed JSON instead of response_format.
                # This closely matches the former desktop fallback while
                # retaining strict JSON parsing on our side.
                active_provider["_retried_relay_gateway"] = True
                if is_gpt5_family(active_provider):
                    active_provider["_use_legacy_max_tokens"] = True
                active_max_tokens = min(
                    active_max_tokens,
                    RELAY_GATEWAY_RETRY_MAX_TOKENS,
                )
                use_json_mode = False
                continue
            if is_reasoning_exhaustion(error) and not active_provider.get(
                "_retried_reasoning_exhaustion"
            ):
                # Some relays ignore an already-saved `thinking: disabled`
                # setting.  Force the safe settings again and reserve enough
                # output for the final JSON rather than stopping at hidden
                # reasoning content.
                active_provider["_retried_reasoning_exhaustion"] = True
                active_provider["thinking_mode"] = "disabled"
                active_provider["reasoning_effort"] = "standard"
                active_provider["_omit_reasoning_effort"] = True
                active_max_tokens = expanded_reasoning_retry_budget(max_tokens)
                continue
            if use_json_mode and (
                is_structured_output_compatibility_error(error)
                or is_model_json_error(error)
            ):
                use_json_mode = False
                continue
            break

    raise last_error or RuntimeError("模型服务未返回可用的结构化结果")


async def portable_text_completion(
    provider: dict[str, Any],
    api_key: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 3000,
) -> str:
    """Run a lightweight compatibility fallback for connection checks."""

    active_provider = dict(provider)
    seen_attempts: set[tuple[Any, ...]] = set()
    last_error: Exception | None = None
    for _ in range(6):
        signature = (
            resolved_provider_api_style(active_provider),
            provider_request_base_url(active_provider),
            bool(active_provider.get("_omit_temperature")),
            bool(active_provider.get("_omit_reasoning_effort")),
            bool(active_provider.get("_omit_thinking")),
            bool(active_provider.get("_use_legacy_max_tokens")),
            bool(active_provider.get("_use_legacy_responses_max_tokens")),
            bool(active_provider.get("_omit_responses_store")),
        )
        if signature in seen_attempts:
            break
        seen_attempts.add(signature)
        try:
            return await raw_chat_completion(
                active_provider,
                api_key,
                messages,
                max_tokens=max_tokens,
            )
        except Exception as error:
            last_error = error
            if is_parameter_error(error, "temperature") and not active_provider.get(
                "_omit_temperature"
            ):
                active_provider["_omit_temperature"] = True
                continue
            if is_parameter_error(error, "reasoning_effort") and not active_provider.get(
                "_omit_reasoning_effort"
            ):
                active_provider["_omit_reasoning_effort"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "reasoning")
                and not active_provider.get("_omit_reasoning_effort")
            ):
                active_provider["_omit_reasoning_effort"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "max_output_tokens")
                and not active_provider.get("_use_legacy_responses_max_tokens")
            ):
                active_provider["_use_legacy_responses_max_tokens"] = True
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_parameter_error(error, "store")
                and not active_provider.get("_omit_responses_store")
            ):
                active_provider["_omit_responses_store"] = True
                continue
            if (
                is_deepseek_family(active_provider)
                and is_parameter_error(error, "thinking")
                and not active_provider.get("_omit_thinking")
            ):
                active_provider["_omit_thinking"] = True
                continue
            if (
                is_parameter_error(error, "max_completion_tokens")
                and is_gpt5_family(active_provider)
                and not active_provider.get("_use_legacy_max_tokens")
            ):
                active_provider["_use_legacy_max_tokens"] = True
                continue
            if is_api_root_compatibility_error(error) and use_versioned_api_root_candidate(
                active_provider
            ):
                continue
            if (
                resolved_provider_api_style(active_provider) == "responses"
                and is_responses_transport_fallback_error(error)
            ):
                active_provider["api_style"] = "chat_completions"
                continue
            break
    raise last_error or RuntimeError("模型服务未返回可用文本")


async def ai_text_import_preview(provider: dict[str, Any], payload: TextImportPreviewInput) -> dict[str, Any]:
    if len(payload.text) > TEXT_IMPORT_AI_MAX_CHARACTERS:
        raise HTTPException(
            status_code=422,
            detail=f"AI 校准一次最多处理 {TEXT_IMPORT_AI_MAX_CHARACTERS:,} 个字符；请先拆分文本或改用智能识别。",
        )
    api_key = get_api_key(provider)
    if not api_key:
        raise HTTPException(status_code=422, detail="未能读取该模型的 API Key，请重新保存并测试模型配置。")
    instructions = (
        "你是翻译训练材料的双语导入配对助手。只输出一个 JSON 对象，不要输出 Markdown、解释或思考过程。"
        "输入可能是一段原文、一段对应译文交替排列的中日双语文本。你的职责仅是识别原文方向并配对对应段落。"
        "不得翻译、改写、概括、补写或删除任何实质内容；所有 source_text 和 reference_text 必须逐字来自输入文本。"
        "不确定的对应关系不要凭空配对：可以保留 source_text、将 reference_text 留空，并在 warnings 中说明。"
        "输出格式必须是："
        '{"detected_title":"", "language_pair":"ja-zh|zh-ja", "pairs":[{"source_text":"","reference_text":"","included":true}],"warnings":[""]}。'
    )
    messages = [
        {"role": "system", "content": instructions},
        {
            "role": "user",
            "content": f"请识别并配对以下中日双语文本，供用户逐组确认后再导入：\n\n【原始文本】\n{payload.text}",
        },
    ]

    async def request_preview(active_provider: dict[str, Any], active_messages: list[dict[str, str]]) -> dict[str, Any]:
        return await portable_json_completion(
            active_provider,
            api_key,
            active_messages,
            max_tokens=8_000,
            normalizer=lambda data: normalize_ai_bilingual_text_import_preview(
                data,
                payload.text,
            ),
        )

    try:
        try:
            return await request_preview(provider, messages)
        except Exception as first_error:
            retry_messages = [
                {
                    "role": "system",
                    "content": "上次输出不符合要求。只输出完整 JSON 对象；不得翻译、改写、编造或凭空配对。" + instructions,
                },
                messages[1],
            ]
            active_provider = (
                {**provider, "thinking_mode": "disabled", "reasoning_effort": "standard"}
                if is_reasoning_exhaustion(first_error)
                else provider
            )
            return await request_preview(active_provider, retry_messages)
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(
            status_code=422,
            detail=f"AI 校准失败：{readable_model_error(error, provider.get('timeout_seconds'))}",
        ) from error


@app.post("/api/providers/{provider_id}/test")
async def test_provider(provider_id: str) -> dict[str, Any]:
    connection = connect()
    provider = row(connection, "SELECT * FROM provider_profiles WHERE id = ? AND owner_id = ?", (provider_id, OWNER_ID))
    connection.close()
    if not provider or provider["is_demo"]:
        raise HTTPException(status_code=404, detail="未找到可测试的真实模型配置")
    api_key = get_api_key(provider)
    if not api_key:
        raise HTTPException(status_code=422, detail="未能读取已保存的 API Key，请重新保存配置。")
    tested_at = now()
    try:
        await portable_text_completion(
            provider,
            api_key,
            [
                {"role": "system", "content": "你是连接测试助手。"},
                {"role": "user", "content": "只回复 OK"},
            ],
            max_tokens=128,
        )
    except Exception as error:
        message = f"连接失败：{readable_model_error(error, provider.get('timeout_seconds'))}"
        connection = connect()
        connection.execute("UPDATE provider_profiles SET connection_status = 'failed', last_test_at = ?, last_error = ? WHERE id = ?", (tested_at, message, provider_id))
        connection.commit()
        connection.close()
        raise HTTPException(status_code=422, detail=message) from error
    connection = connect()
    connection.execute("UPDATE provider_profiles SET connection_status = 'verified', last_test_at = ?, last_error = NULL WHERE id = ?", (tested_at, provider_id))
    connection.commit()
    result = row(connection, "SELECT id, label, provider_type, model, base_url, key_present, enabled, timeout_seconds, thinking_mode, reasoning_effort, api_style, connection_status, last_test_at, last_error FROM provider_profiles WHERE id = ?", (provider_id,))
    connection.close()
    return result or {}


@app.post("/api/prompts")
def create_prompt(payload: PromptInput) -> dict[str, Any]:
    connection = connect()
    prompt_id = identifier("prompt")
    created = now()
    if payload.parent_id and not row(connection, "SELECT id FROM prompt_templates WHERE id = ? AND (owner_id = ? OR (scope = 'official' AND status = 'current'))", (payload.parent_id, OWNER_ID)):
        connection.close()
        raise HTTPException(status_code=422, detail="要复制的提示词不存在")
    if payload.is_default:
        connection.execute("UPDATE prompt_templates SET is_default = 0 WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair = ?", (OWNER_ID, payload.purpose, payload.language_pair))
    connection.execute(
        """INSERT INTO prompt_templates
        (id, owner_id, name, version, body, is_system, created_at, purpose, parent_id, is_default, updated_at,
         scope, language_pair, status, supersedes_id)
        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 'custom', ?, 'current', NULL)""",
        (prompt_id, OWNER_ID, payload.name.strip(), payload.version.strip(), payload.body.strip(), created, payload.purpose, payload.parent_id, 1 if payload.is_default else 0, created, payload.language_pair),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM prompt_templates WHERE id = ?", (prompt_id,))
    connection.close()
    return result or {}


@app.post("/api/prompts/{prompt_id}/copy")
def copy_prompt(prompt_id: str) -> dict[str, Any]:
    connection = connect()
    original = row(connection, "SELECT * FROM prompt_templates WHERE id = ? AND (owner_id = ? OR (scope = 'official' AND status = 'current'))", (prompt_id, OWNER_ID))
    if not original:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到提示词")
    copied_id = identifier("prompt")
    created = now()
    connection.execute(
        """INSERT INTO prompt_templates
        (id, owner_id, name, version, body, is_system, created_at, purpose, parent_id, is_default, updated_at,
         scope, language_pair, status, supersedes_id)
        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 0, ?, 'custom', ?, 'current', NULL)""",
        (copied_id, OWNER_ID, f"{original['name']}（自定义）", f"{original['version']}-custom", original["body"], created, original.get("purpose") or "review", original["id"], created, original.get("language_pair") or "any"),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM prompt_templates WHERE id = ?", (copied_id,))
    connection.close()
    return result or {}


@app.put("/api/prompts/{prompt_id}")
def update_prompt(prompt_id: str, payload: PromptInput, request: Request) -> dict[str, Any]:
    connection = connect()
    prompt = row(connection, "SELECT * FROM prompt_templates WHERE id = ? AND (owner_id = ? OR scope = 'official')", (prompt_id, OWNER_ID))
    if not prompt:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到提示词")
    if prompt.get("scope") == "official" or prompt.get("is_system"):
        reason = (payload.reason or "").strip()
        if not reason:
            connection.close()
            raise HTTPException(status_code=422, detail="更新官方提示词必须提供操作原因")
        connection.close()
        require_admin()
        connection = connect()
        try:
            created = now()
            next_id = identifier("official_prompt")
            connection.execute("UPDATE prompt_templates SET status = 'history', is_default = 0, updated_at = ? WHERE scope = 'official' AND purpose = ? AND language_pair = ? AND status = 'current'", (created, payload.purpose, payload.language_pair))
            connection.execute(
                """INSERT INTO prompt_templates
                (id, owner_id, name, version, body, is_system, created_at, purpose, parent_id, is_default, updated_at,
                 scope, language_pair, status, supersedes_id)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 1, ?, 'official', ?, 'current', ?)""",
                (next_id, DEFAULT_OWNER_ID, payload.name.strip(), payload.version.strip(), payload.body.strip(), created, payload.purpose, prompt_id, created, payload.language_pair, prompt_id),
            )
            result = row(connection, "SELECT * FROM prompt_templates WHERE id = ?", (next_id,))
            audit_log(
                connection,
                "prompt.official_updated",
                "prompt_template",
                next_id,
                reason,
                before=prompt,
                after=result,
                request_id=request_id_for(request),
            )
            connection.commit()
            return result or {}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
    if payload.is_default:
        connection.execute("UPDATE prompt_templates SET is_default = 0 WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair = ?", (OWNER_ID, payload.purpose, payload.language_pair))
    connection.execute(
        """UPDATE prompt_templates SET name = ?, version = ?, body = ?, purpose = ?, language_pair = ?, parent_id = ?, is_default = ?, updated_at = ? WHERE id = ?""",
        (payload.name.strip(), payload.version.strip(), payload.body.strip(), payload.purpose, payload.language_pair, payload.parent_id, 1 if payload.is_default else 0, now(), prompt_id),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM prompt_templates WHERE id = ?", (prompt_id,))
    connection.close()
    return result or {}


@app.post("/api/prompts/{prompt_id}/default")
def set_default_prompt(prompt_id: str) -> dict[str, Any]:
    connection = connect()
    prompt = row(connection, "SELECT * FROM prompt_templates WHERE id = ? AND (owner_id = ? OR (scope = 'official' AND status = 'current'))", (prompt_id, OWNER_ID))
    if not prompt:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到提示词")
    if prompt.get("scope") == "official":
        purpose = prompt.get("purpose") or "review"
        language_pair = prompt.get("language_pair") or "any"
        if language_pair == "any":
            connection.execute(
                "UPDATE prompt_templates SET is_default = 0 WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair = 'any'",
                (OWNER_ID, purpose),
            )
        else:
            connection.execute(
                "UPDATE prompt_templates SET is_default = 0 WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair IN (?, 'any')",
                (OWNER_ID, purpose, language_pair),
            )
        connection.commit()
        connection.close()
        return prompt
    connection.execute("UPDATE prompt_templates SET is_default = 0 WHERE owner_id = ? AND scope = 'custom' AND purpose = ? AND language_pair = ?", (OWNER_ID, prompt.get("purpose") or "review", prompt.get("language_pair") or "any"))
    connection.execute("UPDATE prompt_templates SET is_default = 1, updated_at = ? WHERE id = ?", (now(), prompt_id))
    connection.commit()
    result = row(connection, "SELECT * FROM prompt_templates WHERE id = ?", (prompt_id,))
    connection.close()
    return result or {}


@app.delete("/api/prompts/{prompt_id}")
def delete_prompt(prompt_id: str) -> dict[str, bool]:
    connection = connect()
    prompt = row(connection, "SELECT * FROM prompt_templates WHERE id = ? AND owner_id = ?", (prompt_id, OWNER_ID))
    if not prompt:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到提示词")
    if prompt.get("is_system"):
        connection.close()
        raise HTTPException(status_code=403, detail="官方提示词不可删除")
    connection.execute("DELETE FROM prompt_templates WHERE id = ?", (prompt_id,))
    connection.commit()
    connection.close()
    return {"ok": True}


def reference_quality_checks(source: str, translation: str) -> tuple[dict[str, Any], list[str]]:
    source_numbers = re.findall(r"\d+(?:[.,]\d+)?", source)
    target_numbers = re.findall(r"\d+(?:[.,]\d+)?", translation)
    source_paragraphs = split_into_segments(source, "paragraph")
    target_paragraphs = split_into_segments(translation, "paragraph")
    checks = {
        "paragraph_coverage": len(source_paragraphs) == len(target_paragraphs),
        "numbers": source_numbers == target_numbers,
        "proper_nouns": "manual_review",
        "negation": "manual_review",
        "quotes": abs(sum(source.count(mark) for mark in "「」『』") - sum(translation.count(mark) for mark in "“”‘’")) <= 2,
    }
    warnings = []
    if not checks["paragraph_coverage"]:
        warnings.append(f"原文 {len(source_paragraphs)} 段，译文 {len(target_paragraphs)} 段，请检查段落覆盖。")
    if not checks["numbers"]:
        warnings.append("数字与原文不完全一致，请人工核对。")
    if not checks["quotes"]:
        warnings.append("引号数量差异较大，请检查引语是否完整。")
    return checks, warnings


async def call_reference_provider(provider: dict[str, Any], prompt: str, source: str, user_translation: str, language_pair: str) -> dict[str, Any]:
    api_key = get_api_key(provider)
    if not api_key:
        return {"error": "无法读取 API Key"}
    messages = [
        {"role": "system", "content": "只输出 JSON，不要输出 Markdown 或思考过程。"},
        {"role": "user", "content": build_reference_body(language_pair, prompt, source, user_translation)},
    ]

    def normalize_reference(data: dict[str, Any]) -> dict[str, Any]:
        translation = str(data.get("translation") or "").strip()
        if not translation:
            raise ValueError("模型没有返回 translation 字段")
        checks, local_warnings = reference_quality_checks(source, translation)
        warnings = [
            str(item)
            for item in data.get("warnings", [])
            if str(item).strip()
        ] + local_warnings
        return {
            "text": translation,
            "warnings": warnings,
            "checks": {
                **(
                    data.get("checks")
                    if isinstance(data.get("checks"), dict)
                    else {}
                ),
                **checks,
            },
        }

    try:
        return await portable_json_completion(
            provider,
            api_key,
            messages,
            max_tokens=8192,
            normalizer=normalize_reference,
        )
    except Exception as error:
        return {"error": readable_model_error(error, provider.get("timeout_seconds"))}


@app.post("/api/reference-generations")
async def create_reference_generation(payload: ReferenceGenerationInput) -> dict[str, Any]:
    connection = connect()
    material = accessible_material(connection, payload.material_id)
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    revision = row(connection, "SELECT * FROM material_revisions WHERE id = ?", (material["current_revision_id"],))
    prompt = prompt_for_operation(connection, "reference_translation", material["language_pair"], payload.prompt_id)
    providers = rows(connection, f"SELECT * FROM provider_profiles WHERE id IN ({','.join('?' for _ in payload.provider_ids)}) AND owner_id = ? AND enabled = 1 AND connection_status = 'verified'", tuple(payload.provider_ids) + (OWNER_ID,))
    if not prompt or not providers:
        connection.close()
        raise HTTPException(status_code=422, detail="请选择参考译文提示词和至少一个已测试模型")
    run_id = identifier("reference_run")
    created = now()
    user_translation = payload.user_translation if payload.input_mode == "use_current_translation" else ""
    connection.execute(
        """INSERT INTO reference_generation_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)""",
        (run_id, OWNER_ID, material["id"], revision["id"], prompt["id"], prompt["body"], payload.input_mode, json.dumps(payload.provider_ids), user_translation or None, created),
    )
    connection.commit()
    connection.close()
    outputs = await asyncio.gather(*[call_reference_provider(provider, prompt["body"], revision["text"], user_translation, material["language_pair"]) for provider in providers])
    connection = connect()
    stored = []
    for provider, output in zip(providers, outputs):
        result_id = identifier("reference_result")
        if output.get("error"):
            record = {"id": result_id, "run_id": run_id, "provider_id": provider["id"], "provider_label": provider["label"], "model_name": provider["model"], "status": "failed", "text": None, "warnings_json": "[]", "checks_json": "{}", "is_synthesis": 0, "verification_status": "unverified", "error": output["error"], "created_at": now()}
        else:
            record = {"id": result_id, "run_id": run_id, "provider_id": provider["id"], "provider_label": provider["label"], "model_name": provider["model"], "status": "completed", "text": output["text"], "warnings_json": json.dumps(output["warnings"], ensure_ascii=False), "checks_json": json.dumps(output["checks"], ensure_ascii=False), "is_synthesis": 0, "verification_status": "unverified", "error": None, "created_at": now()}
        connection.execute("INSERT INTO reference_generation_results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(record.values()))
        stored.append({**record, "segments": align_reference_segments(connection, revision["id"], record.get("text") or "")})
    completed_versions = [item for item in stored if item["status"] == "completed" and item.get("text")]
    if payload.synthesize and len(completed_versions) >= 2:
        candidates = "\n\n".join(f"【{item['provider_label']} 版本】\n{item['text']}" for item in completed_versions)
        synthesis_prompt = f"{prompt['body']}\n\n请比较以下独立候选译文，重新核对原文后生成一份综合参考译文。不得因多数模型一致就忽略原文证据。\n\n{candidates}"
        synthesis_output = await call_reference_provider(providers[0], synthesis_prompt, revision["text"], "", material["language_pair"])
        synthesis_id = identifier("reference_result")
        if synthesis_output.get("error"):
            synthesis_record = {"id": synthesis_id, "run_id": run_id, "provider_id": providers[0]["id"], "provider_label": "多模型综合", "model_name": providers[0]["model"], "status": "failed", "text": None, "warnings_json": "[]", "checks_json": "{}", "is_synthesis": 1, "verification_status": "unverified", "error": synthesis_output["error"], "created_at": now()}
        else:
            synthesis_record = {"id": synthesis_id, "run_id": run_id, "provider_id": providers[0]["id"], "provider_label": "多模型综合", "model_name": providers[0]["model"], "status": "completed", "text": synthesis_output["text"], "warnings_json": json.dumps(synthesis_output["warnings"], ensure_ascii=False), "checks_json": json.dumps(synthesis_output["checks"], ensure_ascii=False), "is_synthesis": 1, "verification_status": "unverified", "error": None, "created_at": now()}
        connection.execute("INSERT INTO reference_generation_results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(synthesis_record.values()))
        stored.append({**synthesis_record, "segments": align_reference_segments(connection, revision["id"], synthesis_record.get("text") or "")})
    connection.execute("UPDATE reference_generation_runs SET status = ? WHERE id = ?", ("completed" if any(item["status"] == "completed" for item in stored) else "failed", run_id))
    connection.commit()
    connection.close()
    return {"run_id": run_id, "results": stored, "synthesis_requested": payload.synthesize, "note": "AI 参考译文必须人工确认，系统不会将其自动标记为已核验。"}


@app.post("/api/reference-generations/results/{result_id}/confirm")
def confirm_reference_generation(result_id: str) -> dict[str, Any]:
    connection = connect()
    result = row(connection, """SELECT reference_generation_results.*, reference_generation_runs.material_id, reference_generation_runs.owner_id,
        reference_generation_runs.revision_id
        FROM reference_generation_results JOIN reference_generation_runs ON reference_generation_runs.id = reference_generation_results.run_id
        WHERE reference_generation_results.id = ? AND reference_generation_runs.owner_id = ?""", (result_id, OWNER_ID))
    if not result or result.get("status") != "completed":
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可确认的 AI 参考译文")
    connection.execute("UPDATE reference_generation_results SET verification_status = 'verified' WHERE id = ?", (result_id,))
    reference_id = identifier("reference")
    reference_revision_id = identifier("reference_revision")
    created = now()
    connection.execute(
        """INSERT INTO reference_translations
        (id, material_id, text, source_label, source_url, verification_status, created_at, owner_id, kind, generation_result_id,
         revision_id, current_reference_revision_id, visibility, status, archived, updated_at)
        VALUES (?, ?, ?, ?, NULL, 'verified', ?, ?, 'ai_confirmed', ?, ?, ?, 'private', 'draft', 0, ?)""",
        (reference_id, result["material_id"], result["text"], f"AI 参考译文（{result['provider_label']}，已人工确认）", created, OWNER_ID, result_id, result["revision_id"], reference_revision_id, created),
    )
    connection.execute(
        "INSERT INTO reference_translation_revisions VALUES (?, ?, ?, 1, ?, ?, '确认 AI 参考译文', ?)",
        (reference_revision_id, reference_id, OWNER_ID, result["text"], json.dumps(align_reference_segments(connection, result["revision_id"], result["text"]), ensure_ascii=False), created),
    )
    connection.commit()
    confirmed = row(connection, "SELECT * FROM reference_translations WHERE id = ?", (reference_id,))
    payload = reference_payload(connection, confirmed or {}) if confirmed else {}
    connection.close()
    return payload


@app.get("/api/materials/{material_id}/references")
def list_material_references(material_id: str) -> dict[str, Any]:
    connection = connect()
    material = accessible_material(connection, material_id)
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    if material["owner_id"] == str(CURRENT_OWNER_ID.get()) and not bool(material.get("is_public_snapshot")):
        reference_rows = rows(connection, "SELECT * FROM reference_translations WHERE material_id = ? AND revision_id = ? AND archived = 0 ORDER BY updated_at DESC", (material_id, material["current_revision_id"]))
    else:
        reference_rows = rows(connection, """SELECT * FROM reference_translations
            WHERE material_id = ? AND revision_id = ? AND archived = 0 AND verification_status = 'verified'
              AND visibility = 'public' AND status = 'published' ORDER BY updated_at DESC""", (material_id, material["current_revision_id"]))
    generated = rows(connection, """SELECT reference_generation_results.*, reference_generation_runs.input_mode,
            reference_generation_runs.revision_id
        FROM reference_generation_results JOIN reference_generation_runs ON reference_generation_runs.id = reference_generation_results.run_id
        WHERE reference_generation_runs.owner_id = ? AND reference_generation_runs.material_id = ?
          AND reference_generation_runs.revision_id = ? AND reference_generation_results.verification_status != 'verified'
        ORDER BY reference_generation_results.created_at DESC""",
        (OWNER_ID, material_id, material["current_revision_id"]))
    for item in generated:
        item["segments"] = align_reference_segments(connection, material["current_revision_id"], item.get("text") or "")
    result = {"references": [reference_payload(connection, item) for item in reference_rows], "generation_results": generated}
    connection.close()
    return result


@app.put("/api/references/{reference_id}")
def update_reference_translation(reference_id: str, payload: ReferenceUpdateInput) -> dict[str, Any]:
    connection = connect()
    reference = row(connection, """SELECT * FROM reference_translations
        WHERE id = ? AND owner_id = ? AND archived = 0
          AND COALESCE(is_public_snapshot, 0) = 0""", (reference_id, OWNER_ID))
    if not reference:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到可编辑的参考译文")
    version = connection.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM reference_translation_revisions WHERE reference_id = ?", (reference_id,)).fetchone()[0]
    revision_id = identifier("reference_revision")
    created = now()
    segments = align_reference_segments(connection, reference.get("revision_id") or "", payload.text)
    connection.execute(
        "INSERT INTO reference_translation_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (revision_id, reference_id, OWNER_ID, version, payload.text.strip(), json.dumps(segments, ensure_ascii=False), payload.reason, created),
    )
    connection.execute(
        """UPDATE reference_translations
        SET text = ?, source_label = ?, current_reference_revision_id = ?, updated_at = ?,
            visibility = 'private', status = 'draft', verification_status = 'unverified'
        WHERE id = ?""",
        (payload.text.strip(), payload.source_label.strip(), revision_id, created, reference_id),
    )
    connection.commit()
    updated = reference_payload(connection, row(connection, "SELECT * FROM reference_translations WHERE id = ?", (reference_id,)) or {})
    connection.close()
    return updated


@app.delete("/api/references/{reference_id}")
def archive_reference_translation(reference_id: str) -> dict[str, bool]:
    connection = connect()
    cursor = connection.execute("""UPDATE reference_translations
        SET archived = 1, visibility = 'private', status = 'draft', updated_at = ?
        WHERE id = ? AND owner_id = ? AND archived = 0
          AND COALESCE(is_public_snapshot, 0) = 0""", (now(), reference_id, OWNER_ID))
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到参考译文")
    connection.commit()
    connection.close()
    return {"ok": True}


@app.post("/api/references/{reference_id}/restore")
def restore_reference_translation(reference_id: str) -> dict[str, Any]:
    connection = connect()
    cursor = connection.execute("UPDATE reference_translations SET archived = 0, updated_at = ? WHERE id = ? AND owner_id = ? AND archived = 1", (now(), reference_id, OWNER_ID))
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="回收站中没有该参考译文")
    connection.commit()
    restored = reference_payload(connection, row(connection, "SELECT * FROM reference_translations WHERE id = ?", (reference_id,)) or {})
    connection.close()
    return restored


@app.delete("/api/reference-generations/results/{result_id}")
def delete_reference_generation_result(result_id: str) -> dict[str, bool]:
    connection = connect()
    result = row(connection, """SELECT reference_generation_results.id, reference_generation_results.verification_status
        FROM reference_generation_results JOIN reference_generation_runs ON reference_generation_runs.id = reference_generation_results.run_id
        WHERE reference_generation_results.id = ? AND reference_generation_runs.owner_id = ?""", (result_id, OWNER_ID))
    if not result or result.get("verification_status") == "verified":
        connection.close()
        raise HTTPException(status_code=409 if result else 404, detail="已确认结果请从参考译文库归档，未确认结果才可直接删除")
    connection.execute("DELETE FROM reference_generation_results WHERE id = ?", (result_id,))
    connection.commit()
    connection.close()
    return {"ok": True}


async def call_provider(provider: dict[str, Any], prompt: str, source: str, target: str, reference: str, language_pair: str) -> dict[str, Any]:
    if provider.get("is_demo") or provider.get("connection_status") != "verified":
        return {"error": "模型尚未通过连接测试，未执行评阅。"}
    api_key = get_api_key(provider)
    if not api_key:
        return {"error": "未能读取已保存的 API Key；请重新保存并测试该模型。"}
    body = build_review_body(language_pair, prompt, source, target, reference)
    messages = [
        {
            "role": "system",
            "content": "只输出符合给定 Schema 的 JSON，不要输出 Markdown 或思考过程。",
        },
        {"role": "user", "content": body},
    ]
    try:
        return await portable_json_completion(provider, api_key, messages)
    except Exception as error:
        detail = readable_model_error(error, provider.get("timeout_seconds"))
        return {"error": f"结构化评阅失败：{detail}"}


def issue_intervals_overlap(first: dict[str, Any], second: dict[str, Any], side: str) -> bool:
    first_start, first_end = first.get(f"{side}_start"), first.get(f"{side}_end")
    second_start, second_end = second.get(f"{side}_start"), second.get(f"{side}_end")
    return (
        isinstance(first_start, int)
        and isinstance(first_end, int)
        and isinstance(second_start, int)
        and isinstance(second_end, int)
        and max(first_start, second_start) < min(first_end, second_end)
    )


def issues_share_location(first: dict[str, Any], second: dict[str, Any]) -> bool:
    matches: dict[str, bool] = {
        side: issue_intervals_overlap(first, second, side)
        for side in ("source", "target")
    }
    for side in ("source", "target"):
        key = f"{side}_quote"
        first_quote = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(first.get(key) or "")))
        second_quote = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(second.get(key) or "")))
        if min(len(first_quote), len(second_quote)) >= 4 and (
            first_quote in second_quote or second_quote in first_quote
        ):
            matches[side] = True
    same_category = str(first.get("category") or "") == str(second.get("category") or "")
    return (matches["source"] and matches["target"]) or (
        same_category and (matches["source"] or matches["target"])
    )


def merged_issue_with_evidence(group: list[dict[str, Any]]) -> dict[str, Any]:
    severity_rank = {"uncertain": 0, "minor": 1, "major": 2, "critical": 3}
    primary = max(group, key=lambda item: severity_rank.get(str(item.get("severity")), 0))
    evidence = [
        {
            "provider": item.get("provider_label") or "模型",
            "issue": {key: value for key, value in item.items() if key != "provider_label"},
        }
        for item in group
    ]
    return {**primary, "provider_evidence": evidence}


def aggregate_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    successful = [result for result in results if result.get("status") == "completed"]
    if not successful:
        return {"status": "failed", "total": None, "range": None, "dimensions": {}, "consensus": [], "disagreements": [], "summary": "所有评阅任务均未成功完成。"}
    totals = [float(result["total_score"]) for result in successful]
    keys = ["accuracy", "completeness", "expression", "style", "terminology"]
    dimensions = {key: round(statistics.median([json.loads(item["dimensions_json"])[key] for item in successful]), 1) for key in keys}
    issue_groups: list[list[dict[str, Any]]] = []
    for result in successful:
        for issue in json.loads(result["issues_json"]):
            candidate = {**issue, "provider_label": result["provider_label"]}
            matching_group = next(
                (
                    group
                    for group in issue_groups
                    if result["provider_label"] not in {item.get("provider_label") for item in group}
                    and any(issues_share_location(candidate, item) for item in group)
                ),
                None,
            )
            if matching_group is None:
                issue_groups.append([candidate])
            else:
                matching_group.append(candidate)
    consensus = []
    disagreements = []
    for group in issue_groups:
        providers = list(dict.fromkeys(str(item["provider_label"]) for item in group))
        merged_issue = merged_issue_with_evidence(group)
        if len(providers) >= 2:
            consensus.append({"issue": merged_issue, "providers": providers, "count": len(providers)})
        elif len(successful) > 1:
            disagreements.append({"issue": merged_issue, "providers": providers})
    return {"status": "completed", "total": round(statistics.median(totals), 1), "range": [min(totals), max(totals)], "dimensions": dimensions, "consensus": consensus, "disagreements": disagreements, "summary": "综合分数采用已完成模型结果的中位数；请结合模型间分歧和原文语境作最终判断。"}


def review_dedupe_key(attempt_id: str, issue: dict[str, Any]) -> str:
    """A model-independent signature for one source/target/category issue."""
    def compact(value: Any) -> str:
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).lower()
    evidence = compact(issue.get("source_quote")) or compact(issue.get("target_quote")) or compact(issue.get("reason"))
    raw = f"{attempt_id}|{compact(issue.get('category'))}|{evidence}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def save_review_card(connection: sqlite3.Connection, material_id: str, attempt_id: str, issue: dict[str, Any], provider_label: str, source_snapshot: str, target_snapshot: str) -> None:
    if issue.get("severity") not in {"critical", "major"}:
        return
    dedupe_key = review_dedupe_key(attempt_id, issue)
    existing = row(connection, "SELECT * FROM review_items WHERE owner_id = ? AND dedupe_key = ? AND merged_into IS NULL", (OWNER_ID, dedupe_key))
    if existing:
        labels = set(json.loads(existing.get("provider_labels_json") or "[]"))
        labels.add(provider_label)
        evidence = json.loads(existing.get("issue_json") or "{}")
        provider_evidence = evidence.get("provider_evidence", [])
        if not any(item.get("provider") == provider_label for item in provider_evidence if isinstance(item, dict)):
            provider_evidence.append({"provider": provider_label, "issue": issue})
        evidence.update({**issue, "provider_evidence": provider_evidence})
        connection.execute("UPDATE review_items SET provider_labels_json = ?, occurrence_count = ?, issue_json = ? WHERE id = ?", (json.dumps(sorted(labels), ensure_ascii=False), len(labels), json.dumps(evidence, ensure_ascii=False), existing["id"]))
        return
    title = f"{issue.get('category', '问题')}：{issue.get('target_quote') or issue.get('source_quote') or '需复核'}"
    connection.execute(
        """INSERT INTO review_items
        (id, owner_id, material_id, attempt_id, title, body, severity, category, status, next_review_at, created_at, dedupe_key, provider_labels_json, occurrence_count, merged_into, issue_json, source_snapshot, target_snapshot)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, 1, NULL, ?, ?, ?)""",
        (identifier("review"), OWNER_ID, material_id, attempt_id, title, issue.get("reason", ""), issue.get("severity", "major"), issue.get("category", ""), (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), now(), dedupe_key, json.dumps([provider_label], ensure_ascii=False), json.dumps({**issue, "provider_evidence": [{"provider": provider_label, "issue": issue}]}, ensure_ascii=False), source_snapshot, target_snapshot),
    )


def persist_evaluation_provider_result(
    connection: Any,
    *,
    provider: dict[str, Any],
    output: dict[str, Any],
    run_id: str,
    material_id: str,
    attempt_id: str,
    source_text: str,
    target_text: str,
    segments: list[dict[str, Any]],
    answers: dict[str, str],
    processing_task_id: str | None,
) -> dict[str, Any]:
    """Store one completed provider call so task progress can advance safely."""

    result_id = processing_identifier("result", provider["id"])
    if output.get("error"):
        stored = {
            "id": result_id,
            "evaluation_run_id": run_id,
            "provider_id": provider["id"],
            "provider_label": provider["label"],
            "model_name": provider["model"],
            "status": "failed",
            "total_score": None,
            "dimensions_json": "{}",
            "issues_json": "[]",
            "strengths_json": "[]",
            "summary": output["error"],
            "created_at": now(),
        }
    else:
        issues = enrich_issue_locations(
            output["issues"], source_text, target_text, segments, answers
        )
        stored = {
            "id": result_id,
            "evaluation_run_id": run_id,
            "provider_id": provider["id"],
            "provider_label": provider["label"],
            "model_name": provider["model"],
            "status": "completed",
            "total_score": output["total_score"],
            "dimensions_json": json.dumps(output["dimensions"], ensure_ascii=False),
            "issues_json": json.dumps(issues, ensure_ascii=False),
            "strengths_json": json.dumps(output["strengths"], ensure_ascii=False),
            "summary": output["summary"],
            "created_at": now(),
        }
    if processing_task_id is not None:
        connection.execute(
            "DELETE FROM model_results WHERE id = ? AND status != 'completed'",
            (result_id,),
        )
    cursor = connection.execute(
        "INSERT OR IGNORE INTO model_results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(stored.values()),
    )
    if cursor.rowcount != 1:
        return row(connection, "SELECT * FROM model_results WHERE id = ?", (result_id,)) or stored
    if stored["status"] == "completed":
        for issue in issues:
            save_review_card(
                connection,
                material_id,
                attempt_id,
                issue,
                provider["label"],
                source_text,
                target_text,
            )
    return stored


EVALUATION_REUSE_KEYS = (
    "source",
    "target",
    "review_source",
    "review_target",
    "answer_mode",
    "segment_translations",
    "reference",
    "preset_id",
    "preset_version",
    "prompt_snapshot",
)


def evaluation_snapshots_match(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return all(left.get(key) == right.get(key) for key in EVALUATION_REUSE_KEYS)


def compatible_completed_results(
    connection: sqlite3.Connection,
    base_run: dict[str, Any],
    snapshot: dict[str, Any],
    selected_provider_ids: set[str],
) -> list[dict[str, Any]]:
    candidates = rows(
        connection,
        """SELECT model_results.*, evaluation_runs.snapshot_json AS source_snapshot_json,
                  evaluation_runs.created_at AS source_run_created_at
        FROM model_results
        JOIN evaluation_runs ON evaluation_runs.id = model_results.evaluation_run_id
        JOIN attempts ON attempts.id = evaluation_runs.attempt_id
        WHERE attempts.owner_id = ? AND evaluation_runs.material_id = ?
          AND evaluation_runs.revision_id = ? AND model_results.status = 'completed'
        ORDER BY evaluation_runs.created_at DESC, model_results.created_at DESC""",
        (OWNER_ID, base_run["material_id"], base_run["revision_id"]),
    )
    compatible: list[dict[str, Any]] = []
    seen_provider_ids: set[str] = set()
    for candidate in candidates:
        provider_id = candidate["provider_id"]
        if provider_id in selected_provider_ids or provider_id in seen_provider_ids:
            continue
        try:
            candidate_snapshot = json.loads(candidate.pop("source_snapshot_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        candidate.pop("source_run_created_at", None)
        if not evaluation_snapshots_match(candidate_snapshot, snapshot):
            continue
        compatible.append(candidate)
        seen_provider_ids.add(provider_id)
    return compatible


def reusable_evaluation_base(
    connection: sqlite3.Connection,
    base_run_id: str | None,
    material_id: str,
    revision_id: str,
    snapshot: dict[str, Any],
    selected_provider_ids: set[str],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str]:
    if not base_run_id:
        return None, [], "not_requested"
    base_run = row(
        connection,
        """SELECT evaluation_runs.* FROM evaluation_runs
        JOIN attempts ON attempts.id = evaluation_runs.attempt_id
        WHERE evaluation_runs.id = ? AND attempts.owner_id = ?
          AND evaluation_runs.material_id = ? AND evaluation_runs.revision_id = ?""",
        (base_run_id, OWNER_ID, material_id, revision_id),
    )
    if not base_run:
        return None, [], "base_not_found"
    try:
        base_snapshot = json.loads(base_run.get("snapshot_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        return None, [], "base_snapshot_invalid"
    if not evaluation_snapshots_match(base_snapshot, snapshot):
        return None, [], "snapshot_changed"
    carried = compatible_completed_results(
        connection,
        base_run,
        snapshot,
        selected_provider_ids,
    )
    return base_run, carried, "reused"


async def perform_evaluation(payload: EvaluationInput) -> dict[str, Any]:
    connection = connect()
    processing_task_id = CURRENT_PROCESSING_TASK_ID.get()
    run_id = processing_identifier("run")
    if processing_task_id is not None:
        completed_run = row(
            connection,
            """SELECT evaluation_runs.* FROM evaluation_runs
            JOIN attempts ON attempts.id = evaluation_runs.attempt_id
            WHERE evaluation_runs.id = ? AND evaluation_runs.status = 'completed'
              AND attempts.owner_id = ?""",
            (run_id, OWNER_ID),
        )
        if completed_run:
            result = evaluation_payload(connection, completed_run)
            connection.close()
            return result
    material = accessible_material(connection, payload.material_id)
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到材料")
    revision = row(connection, "SELECT * FROM material_revisions WHERE id = ?", (material["current_revision_id"],))
    preset = prompt_for_operation(connection, "review", material["language_pair"], payload.preset_id)
    if not preset:
        connection.close()
        raise HTTPException(status_code=422, detail="没有可用的评阅提示词，请先在设置中选择默认评阅提示词")
    providers = rows(connection, f"SELECT * FROM provider_profiles WHERE id IN ({','.join('?' for _ in payload.provider_ids)}) AND owner_id = ? AND enabled = 1 AND is_demo = 0 AND connection_status = 'verified'", tuple(payload.provider_ids) + (OWNER_ID,))
    if not providers:
        connection.close()
        raise HTTPException(status_code=400, detail="请至少选择一个已通过连接测试的真实模型")
    if material["owner_id"] == str(CURRENT_OWNER_ID.get()):
        reference = row(connection, """SELECT * FROM reference_translations
            WHERE material_id = ? AND owner_id = ? AND archived = 0
            ORDER BY verification_status = 'verified' DESC, updated_at DESC LIMIT 1""", (material["id"], OWNER_ID))
    else:
        reference = row(connection, """SELECT * FROM reference_translations
            WHERE material_id = ? AND archived = 0 AND verification_status = 'verified'
              AND visibility = 'public' AND status = 'published'
            ORDER BY updated_at DESC LIMIT 1""", (material["id"],))
    segment_translations = [item.model_dump() for item in payload.segment_translations]
    segments: list[dict[str, Any]] = []
    answers: dict[str, str] = {}
    if payload.answer_mode == "segment":
        segments = rows(connection, "SELECT id, sort_order, text FROM segments WHERE revision_id = ? ORDER BY sort_order", (revision["id"],))
        expected_ids = {item["id"] for item in segments}
        answers = {item["segment_id"]: item["text"].strip() for item in segment_translations if item["text"].strip()}
        missing = [item["sort_order"] for item in segments if item["id"] not in answers]
        if not segments or missing:
            connection.close()
            raise HTTPException(status_code=422, detail=f"分段作答尚未完成：请填写第 {', '.join(map(str, missing[:8]))} 段")
        if not set(answers).issubset(expected_ids):
            connection.close()
            raise HTTPException(status_code=422, detail="分段作答与当前原文版本不匹配，请刷新练习台后重试")
        source_for_review = "\n\n".join(f"【第 {item['sort_order']} 段｜segment_id={item['id']}】\n{item['text']}" for item in segments)
        target_for_review = "\n\n".join(f"【第 {item['sort_order']} 段｜segment_id={item['id']}】\n{answers[item['id']]}" for item in segments)
        review_instruction = "\n\n当前为分段作答。请逐段对照评分并给出全文综合分；每一条 issues 必须返回对应的 segment_id，且引用不得跨段。"
    else:
        source_for_review = revision["text"]
        target_for_review = payload.text
        review_instruction = "\n\n当前为全文作答。请以全文连贯性和整体译文质量进行评分。"
    snapshot = {"source": revision["text"], "target": payload.text, "review_source": source_for_review, "review_target": target_for_review, "answer_mode": payload.answer_mode, "segment_translations": segment_translations, "reference": reference["text"] if reference else "", "preset_id": preset["id"], "preset_version": preset["version"], "prompt_snapshot": preset["body"], "provider_ids": payload.provider_ids, "translation_record_id": payload.translation_record_id}
    base_run, carried_source_results, carry_status = reusable_evaluation_base(
        connection,
        payload.base_run_id,
        material["id"],
        revision["id"],
        snapshot,
        set(payload.provider_ids),
    )
    attempt_id = (
        processing_identifier("attempt")
        if processing_task_id is not None
        else base_run["attempt_id"] if base_run else identifier("attempt")
    )
    carried_provider_ids = [result["provider_id"] for result in carried_source_results]
    snapshot.update({
        "base_run_id": base_run["id"] if base_run else payload.base_run_id,
        "carried_provider_ids": carried_provider_ids,
        "carry_status": carry_status,
    })
    run_created_at = now()
    try:
        assert_processing_lease()
    except Exception:
        connection.close()
        raise
    begin_fenced_business_write(connection)
    if processing_task_id is not None or not base_run:
        connection.execute("INSERT OR IGNORE INTO attempts (id, material_id, revision_id, owner_id, text, duration_seconds, created_at, answer_mode, segment_translations_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (attempt_id, material["id"], revision["id"], OWNER_ID, target_for_review, payload.duration_seconds, run_created_at, payload.answer_mode, json.dumps(segment_translations, ensure_ascii=False)))
    connection.execute("""INSERT OR IGNORE INTO evaluation_runs
        (id, attempt_id, material_id, revision_id, preset_id, selected_provider_ids, status, snapshot_json, created_at, prompt_snapshot)
        VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?)""",
        (run_id, attempt_id, material["id"], revision["id"], preset["id"], json.dumps(payload.provider_ids), json.dumps(snapshot, ensure_ascii=False), run_created_at, preset["body"]))
    carried_results = []
    for previous in carried_source_results:
        carried = {
            "id": processing_identifier("result", previous["provider_id"]),
            "evaluation_run_id": run_id,
            "provider_id": previous["provider_id"],
            "provider_label": previous["provider_label"],
            "model_name": previous["model_name"],
            "status": "completed",
            "total_score": previous["total_score"],
            "dimensions_json": previous["dimensions_json"],
            "issues_json": previous["issues_json"],
            "strengths_json": previous["strengths_json"],
            "summary": previous["summary"],
            "created_at": run_created_at,
        }
        cursor = connection.execute("INSERT OR IGNORE INTO model_results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(carried.values()))
        if cursor.rowcount == 1:
            carried_results.append(carried)
        else:
            existing = row(connection, "SELECT * FROM model_results WHERE id = ?", (carried["id"],))
            if existing:
                carried_results.append(existing)
    completed_provider_results = []
    providers_to_call = []
    for provider in providers:
        existing = (
            row(
                connection,
                """SELECT * FROM model_results
                WHERE id = ? AND evaluation_run_id = ? AND status = 'completed'""",
                (processing_identifier("result", provider["id"]), run_id),
            )
            if processing_task_id is not None
            else None
        )
        if existing:
            completed_provider_results.append(existing)
        else:
            providers_to_call.append(provider)
    connection.commit()
    connection.close()

    stored_results = list(carried_results) + completed_provider_results
    for provider in providers_to_call:
        assert_processing_lease()
        output = await call_provider(provider, f"{preset['body']}{review_instruction}", source_for_review, target_for_review, reference["text"] if reference else "", material["language_pair"])
        assert_processing_lease()
        connection = connect()
        try:
            begin_fenced_business_write(connection)
            stored_results.append(
                persist_evaluation_provider_result(
                    connection,
                    provider=provider,
                    output=output,
                    run_id=run_id,
                    material_id=material["id"],
                    attempt_id=attempt_id,
                    source_text=revision["text"],
                    target_text=payload.text,
                    segments=segments,
                    answers=answers,
                    processing_task_id=processing_task_id,
                )
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    assert_processing_lease()
    connection = connect()
    try:
        begin_fenced_business_write(connection)
        aggregate = aggregate_results(stored_results)
        connection.execute("UPDATE evaluation_runs SET status = ? WHERE id = ?", ("completed" if aggregate["status"] == "completed" else "failed", run_id))
        if payload.translation_record_id:
            translation_record = row(connection, "SELECT * FROM translation_records WHERE id = ? AND owner_id = ? AND material_id = ? AND archived = 0", (payload.translation_record_id, OWNER_ID, material["id"]))
            if translation_record:
                connection.execute("UPDATE translation_records SET attempt_id = ?, updated_at = ? WHERE id = ?", (attempt_id, now(), translation_record["id"]))
                if translation_record.get("current_translation_revision_id"):
                    connection.execute("UPDATE translation_revisions SET attempt_id = ? WHERE id = ?", (attempt_id, translation_record["current_translation_revision_id"]))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {"run": {"id": run_id, "attempt_id": attempt_id, "status": aggregate["status"], "created_at": run_created_at, "carried_provider_ids": carried_provider_ids, "carry_status": carry_status}, "results": stored_results, "report": aggregate}


@app.post("/api/evaluations")
async def create_evaluation(payload: EvaluationInput) -> dict[str, Any]:
    if uses_background_task_queue():
        serialized = payload.model_dump(mode="json")
        digest = hashlib.sha256(
            json.dumps(serialized, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        task = enqueue_processing_task(
            "evaluation", serialized, idempotency_key=f"evaluation:{digest}"
        )
        return {"queued": True, "task": task}
    return await perform_evaluation(payload)


@app.post("/api/anki/connect/test")
async def test_anki_connect() -> dict[str, Any]:
    def port_open() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", 8765), timeout=1):
                return True
        except OSError:
            return False

    if not await asyncio.to_thread(port_open):
        return {
            "connected": False,
            "code": "port_closed",
            "message": "本机 8765 端口没有 AnkiConnect 服务。请先启动 Anki，并确认已安装和启用 AnkiConnect。",
            "steps": ["启动 Anki 桌面版", "安装或启用 AnkiConnect（插件代码 2055492159）", "保持 Anki 运行后重新测试"],
        }
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post("http://127.0.0.1:8765", json={"action": "version", "version": 6})
            response.raise_for_status()
            payload = response.json()
        if payload.get("error"):
            return {"connected": False, "code": "addon_error", "message": f"AnkiConnect 返回错误：{payload['error']}", "steps": ["打开 AnkiConnect 配置并检查权限", "重启 Anki 后重试"]}
        return {"connected": True, "code": "connected", "version": payload.get("result"), "message": "AnkiConnect 已连接。", "steps": []}
    except json.JSONDecodeError:
        return {"connected": False, "code": "invalid_response", "message": "8765 端口有服务，但返回内容不是有效的 AnkiConnect JSON。", "steps": ["确认 8765 端口未被其他程序占用", "重启 Anki"]}
    except Exception as error:
        return {"connected": False, "code": "request_failed", "message": f"AnkiConnect 请求失败：{str(error)[:300]}", "steps": ["确认 Anki 正在运行", "检查防火墙或 AnkiConnect 配置"]}


@app.post("/api/anki/export")
def export_anki(payload: AnkiExportInput) -> dict[str, Any]:
    try:
        import genanki
    except ImportError as error:
        raise HTTPException(status_code=503, detail="Anki 导出组件未安装") from error
    connection = connect()
    term_ids = payload.term_ids or [item["id"] for item in rows(connection, "SELECT id FROM terms WHERE owner_id = ? AND archived = 0", (OWNER_ID,))]
    review_ids = payload.review_item_ids or []
    selected_terms = rows(connection, f"SELECT * FROM terms WHERE owner_id = ? AND archived = 0 AND id IN ({','.join('?' for _ in term_ids)})", (OWNER_ID, *term_ids)) if term_ids else []
    selected_reviews = rows(connection, f"SELECT * FROM review_items WHERE owner_id = ? AND id IN ({','.join('?' for _ in review_ids)})", (OWNER_ID, *review_ids)) if review_ids else []
    connection.close()
    if not selected_terms and not selected_reviews:
        raise HTTPException(status_code=422, detail="请选择至少一个词条或复习项")
    model = genanki.Model(1607392319, "CATTI 日语二笔复盘", fields=[{"name": "正面"}, {"name": "背面"}, {"name": "语境"}, {"name": "来源"}], templates=[{"name": "卡片 1", "qfmt": "{{正面}}<br><small>{{语境}}</small>", "afmt": "{{FrontSide}}<hr id=answer>{{背面}}<br><small>{{来源}}</small>"}])
    deck = genanki.Deck(2059400111, "CATTI 日语二笔 · 本地复盘")
    for term in selected_terms:
        tags = " · ".join(json.loads(term.get("tags_json") or "[]"))
        term_kind = {"word": "单词/术语", "phrase": "短语/句式", "grammar": "语法", "proverb": "谚语/惯用语", "usage": "语境理解", "note": "学习笔记"}.get(term.get("term_type") or "word", "个人术语")
        answer = term["chinese"] + (f"<br><small>{term.get('note')}</small>" if term.get("note") else "")
        source = " · ".join(item for item in [term_kind, term.get("category") or "未分类", tags] if item)
        deck.add_note(genanki.Note(model=model, fields=[term["japanese"], answer, term.get("segment_quote") or "", source]))
    for item in selected_reviews:
        providers = " · ".join(json.loads(item.get("provider_labels_json") or "[]"))
        deck.add_note(genanki.Note(model=model, fields=[item["title"], item.get("body") or "", providers, item.get("category") or "复盘问题"]))
    export_id = identifier("anki_export")
    filename = f"catti-anki-{secrets.token_urlsafe(24)}.apkg"
    with tempfile.TemporaryDirectory(prefix="catti-anki-export-") as directory:
        output_path = Path(directory) / filename
        genanki.Package(deck).write_to_file(str(output_path))
        content = output_path.read_bytes()
    key = f"anki-exports/{str(CURRENT_OWNER_ID.get())}/{export_id}.apkg"
    with managed_storage_provider() as provider:
        provider.put(key, content, "application/apkg")
        stored_path = (
            str((provider.base_directory / key).resolve())
            if isinstance(provider, LocalStorageProvider)
            else key
        )
        connection = None
        try:
            connection = connect()
            connection.execute(
                """INSERT INTO anki_exports
                (id, owner_id, filename, storage_key, stored_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (export_id, OWNER_ID, filename, key, stored_path, now()),
            )
            connection.commit()
        except Exception:
            if connection is not None:
                connection.rollback()
            try:
                provider.delete(key)
            except (OSError, httpx.HTTPError):
                pass
            raise
        finally:
            if connection is not None:
                connection.close()
    return {"filename": filename, "download_url": f"/api/anki/exports/{filename}", "count": len(selected_terms) + len(selected_reviews)}


@app.post("/api/anki/import")
async def import_anki(file: UploadFile = File(...), category: str = Form("Anki 导入")) -> dict[str, int]:
    safe_name = Path(file.filename or "anki-import").name
    suffix = Path(safe_name).suffix.lower()
    if suffix not in {".apkg", ".csv", ".tsv", ".txt"}:
        raise HTTPException(status_code=422, detail="仅支持 .apkg、.csv、.tsv 或 .txt 的 Anki 导入")
    raw = await file.read()
    if not raw or len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="导入文件为空或超过 25MB")
    imported_rows: list[tuple[str, str, list[str]]] = []
    if suffix == ".apkg":
        temporary_path = DATA_DIR / f".anki-import-{identifier('collection')}.sqlite"
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as package:
                collection_name = next((name for name in package.namelist() if Path(name).name in {"collection.anki2", "collection.anki21"}), None)
                if not collection_name:
                    raise ValueError("未发现 Anki collection 数据库")
                temporary_path.write_bytes(package.read(collection_name))
            anki_connection = sqlite3.connect(temporary_path)
            note_rows = anki_connection.execute("SELECT flds, tags FROM notes").fetchall()
            anki_connection.close()
            for fields, tags in note_rows:
                values = str(fields or "").split("\x1f")
                if len(values) >= 2 and values[0].strip() and values[1].strip():
                    imported_rows.append((values[0].strip(), values[1].strip(), [tag for tag in str(tags or "").strip().split() if tag]))
        except (zipfile.BadZipFile, sqlite3.DatabaseError, ValueError) as error:
            raise HTTPException(status_code=422, detail=f"无法读取 Anki 包：{error}") from error
        finally:
            temporary_path.unlink(missing_ok=True)
    else:
        text = raw.decode("utf-8-sig", errors="replace")
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;")
            delimiter = dialect.delimiter
        except csv.Error:
            pass
        for values in csv.reader(io.StringIO(text), delimiter=delimiter):
            if len(values) >= 2 and values[0].strip() and values[1].strip():
                tags = [item.strip() for item in values[2].replace(";", ",").split(",") if item.strip()] if len(values) > 2 else []
                imported_rows.append((values[0].strip(), values[1].strip(), tags))
    connection = connect()
    inserted = 0
    skipped = 0
    for japanese, chinese, tags in imported_rows:
        existing = row(connection, "SELECT id FROM terms WHERE owner_id = ? AND archived = 0 AND japanese = ? AND chinese = ?", (OWNER_ID, japanese, chinese))
        if existing:
            skipped += 1
            continue
        term_id = identifier("term")
        timestamp = now()
        connection.execute(
            """INSERT INTO terms
            (id, owner_id, japanese, chinese, category, note, material_id, segment_quote, attempt_id, issue_json, status, next_review_at, created_at, term_type, tags_json, updated_at, archived)
            VALUES (?, ?, ?, ?, ?, '', NULL, NULL, NULL, NULL, 'learning', ?, ?, 'word', ?, ?, 0)""",
            (term_id, OWNER_ID, japanese, chinese, category.strip() or "Anki 导入", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), timestamp, json.dumps(tags, ensure_ascii=False), timestamp),
        )
        inserted += 1
    connection.commit()
    connection.close()
    return {"imported": inserted, "skipped": skipped}


@app.get("/api/anki/exports/{filename}")
def download_anki_export(filename: str) -> Response:
    safe_name = Path(filename).name
    connection = connect()
    export = row(
        connection,
        "SELECT * FROM anki_exports WHERE filename = ? AND owner_id = ?",
        (safe_name, OWNER_ID),
    )
    connection.close()
    if not export or Path(safe_name).suffix != ".apkg":
        raise HTTPException(status_code=404, detail="未找到 Anki 导出文件")
    with managed_storage_provider() as provider:
        content = provider.get(export["storage_key"])
    if content is None:
        raise HTTPException(status_code=404, detail="未找到 Anki 导出文件")
    return Response(
        content=content,
        media_type="application/apkg",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.post("/api/subscriptions")
def create_subscription(payload: SubscriptionInput) -> dict[str, Any]:
    feed_url = validate_remote_url(payload.feed_url)
    subscription_id = identifier("subscription")
    connection = connect()
    connection.execute("INSERT INTO subscriptions VALUES (?, ?, ?, ?, ?, ?, 1, NULL, ?)", (subscription_id, OWNER_ID, payload.source_id, payload.name, feed_url, payload.interval_hours, now()))
    connection.commit()
    result = row(connection, "SELECT * FROM subscriptions WHERE id = ?", (subscription_id,))
    connection.close()
    return result or {}


@app.post("/api/subscriptions/{subscription_id}/check")
async def check_subscription(subscription_id: str) -> dict[str, Any]:
    connection = connect()
    subscription = row(connection, "SELECT * FROM subscriptions WHERE id = ? AND owner_id = ?", (subscription_id, OWNER_ID))
    connection.close()
    if not subscription:
        raise HTTPException(status_code=404, detail="未找到来源订阅")
    try:
        content, _content_type = await fetch_remote_page(
            subscription["feed_url"],
            allowed_content_types=("html", "text", "xml", "rss", "atom"),
        )
        import feedparser
        parsed = feedparser.parse(content)
        connection = connect()
        added = 0
        for entry in parsed.entries[:100]:
            url = str(entry.get("link") or "").strip()
            title = str(entry.get("title") or "未命名条目").strip()
            if not url:
                continue
            cursor = connection.execute("INSERT OR IGNORE INTO subscription_items (id, subscription_id, owner_id, title, url, published_at, summary, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_review', ?)", (identifier("subscription_item"), subscription_id, OWNER_ID, title, url, entry.get("published") or entry.get("updated"), str(entry.get("summary") or "")[:4000], now()))
            added += cursor.rowcount
        connection.execute("UPDATE subscriptions SET last_checked_at = ? WHERE id = ?", (now(), subscription_id))
        connection.commit()
        pending = connection.execute("SELECT COUNT(*) FROM subscription_items WHERE subscription_id = ? AND status = 'pending_review'", (subscription_id,)).fetchone()[0]
        connection.close()
        return {"added": added, "pending_count": pending}
    except Exception as error:
        raise HTTPException(status_code=422, detail=f"订阅检查失败：{error}") from error


@app.post("/api/subscriptions/items/{item_id}/import")
async def import_subscription_item(item_id: str) -> dict[str, Any]:
    connection = connect()
    item = row(connection, """
        SELECT subscription_items.*, subscriptions.source_id FROM subscription_items
        JOIN subscriptions ON subscriptions.id = subscription_items.subscription_id
        WHERE subscription_items.id = ? AND subscription_items.owner_id = ? AND subscription_items.status = 'pending_review'
    """, (item_id, OWNER_ID))
    connection.close()
    if not item:
        raise HTTPException(status_code=404, detail="未找到待审核订阅内容")
    material = await import_url(UrlImportInput(title=item["title"], url=item["url"], source_id=item.get("source_id"), topic="订阅导入"))
    connection = connect()
    connection.execute("UPDATE subscription_items SET status = 'imported' WHERE id = ?", (item_id,))
    connection.commit()
    connection.close()
    return material


@app.post("/api/terms")
def create_term(payload: TermInput) -> dict[str, Any]:
    term_id = identifier("term")
    connection = connect()
    connection.execute(
        """INSERT INTO terms
        (id, owner_id, japanese, chinese, category, note, material_id, segment_quote, attempt_id, issue_json, status, next_review_at, created_at, term_type, tags_json, updated_at, archived)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
        (term_id, OWNER_ID, payload.japanese.strip(), payload.chinese.strip(), payload.category.strip() or "未分类", payload.note.strip(), payload.material_id, payload.segment_quote.strip() if payload.segment_quote else None, payload.attempt_id, json.dumps(payload.issue_json, ensure_ascii=False) if payload.issue_json else None, payload.status, (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), now(), payload.term_type, json.dumps(sorted({item.strip() for item in payload.tags if item.strip()}), ensure_ascii=False), now()),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM terms WHERE id = ?", (term_id,))
    connection.close()
    return term_payload(result or {})


@app.put("/api/terms/{term_id}")
def update_term(term_id: str, payload: TermUpdateInput) -> dict[str, Any]:
    connection = connect()
    existing = row(connection, "SELECT * FROM terms WHERE id = ? AND owner_id = ? AND archived = 0", (term_id, OWNER_ID))
    if not existing:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到词条")
    connection.execute(
        """UPDATE terms SET japanese = ?, chinese = ?, category = ?, note = ?, material_id = ?, segment_quote = ?,
        attempt_id = ?, issue_json = ?, term_type = ?, tags_json = ?, status = ?, updated_at = ? WHERE id = ?""",
        (payload.japanese.strip(), payload.chinese.strip(), payload.category.strip() or "未分类", payload.note.strip(), payload.material_id, payload.segment_quote.strip() if payload.segment_quote else None, payload.attempt_id if payload.material_id else None, json.dumps(payload.issue_json, ensure_ascii=False) if payload.issue_json else existing.get("issue_json"), payload.term_type, json.dumps(sorted({item.strip() for item in payload.tags if item.strip()}), ensure_ascii=False), payload.status, now(), term_id),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM terms WHERE id = ?", (term_id,))
    connection.close()
    return term_payload(result or {})


@app.delete("/api/terms/{term_id}")
def delete_term(term_id: str) -> dict[str, bool]:
    connection = connect()
    existing = row(connection, "SELECT id FROM terms WHERE id = ? AND owner_id = ? AND archived = 0", (term_id, OWNER_ID))
    if not existing:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到词条")
    connection.execute("UPDATE terms SET archived = 1, updated_at = ? WHERE id = ?", (now(), term_id))
    connection.commit()
    connection.close()
    return {"ok": True}


TRASH_ITEMS_QUERY = """
    SELECT id, name, trashed_at, kind
    FROM (
        SELECT id, title AS name, updated_at AS trashed_at, 'material' AS kind
        FROM materials
        WHERE owner_id = ? AND status = 'archived'
          AND COALESCE(is_public_snapshot, 0) = 0
        UNION ALL
        SELECT id, title AS name, updated_at AS trashed_at, 'translation' AS kind
        FROM translation_records
        WHERE owner_id = ? AND archived = 1
          AND COALESCE(is_public_snapshot, 0) = 0
        UNION ALL
        SELECT id, japanese AS name, updated_at AS trashed_at, 'term' AS kind
        FROM terms
        WHERE owner_id = ? AND archived = 1
        UNION ALL
        SELECT id, name, created_at AS trashed_at, 'source' AS kind
        FROM sources
        WHERE owner_id = ? AND status = 'archived'
        UNION ALL
        SELECT id, source_label AS name, updated_at AS trashed_at, 'reference' AS kind
        FROM reference_translations
        WHERE owner_id = ? AND archived = 1
          AND COALESCE(is_public_snapshot, 0) = 0
        UNION ALL
        SELECT id, title AS name, updated_at AS trashed_at, 'review' AS kind
        FROM review_items
        WHERE owner_id = ? AND archived = 1
    ) AS archived_items
"""
TRASH_KIND_ORDER = {
    "material": 0,
    "translation": 1,
    "term": 2,
    "source": 3,
    "reference": 4,
    "review": 5,
}


def trash_payload(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    result = rows(connection, TRASH_ITEMS_QUERY, (OWNER_ID,) * 6)
    # The legacy implementation collected kinds in this order before using a
    # stable timestamp sort. Retain that tie breaker while avoiding database-
    # specific ordering for empty or legacy timestamp values.
    return sorted(
        result,
        key=lambda item: (
            item.get("trashed_at") or "",
            -TRASH_KIND_ORDER[item["kind"]],
        ),
        reverse=True,
    )


@app.get("/api/trash")
def list_trash() -> dict[str, Any]:
    connection = connect()
    items = trash_payload(connection)
    connection.close()
    return {"items": items, "count": len(items)}


@app.get("/api/trash/material/{material_id}/dependencies")
def material_trash_dependencies(material_id: str) -> dict[str, int]:
    connection = connect()
    material = row(connection, """SELECT id FROM materials
        WHERE id = ? AND owner_id = ? AND status = 'archived'
          AND COALESCE(is_public_snapshot, 0) = 0""", (material_id, OWNER_ID))
    if not material:
        connection.close()
        raise HTTPException(status_code=404, detail="回收站中没有该材料")
    counts = {
        "attempts": connection.execute("SELECT COUNT(*) FROM attempts WHERE material_id = ?", (material_id,)).fetchone()[0],
        "translations": connection.execute("SELECT COUNT(*) FROM translation_records WHERE material_id = ?", (material_id,)).fetchone()[0],
        "terms": connection.execute("SELECT COUNT(*) FROM terms WHERE material_id = ?", (material_id,)).fetchone()[0],
        "reviews": connection.execute("SELECT COUNT(*) FROM review_items WHERE material_id = ?", (material_id,)).fetchone()[0],
    }
    connection.close()
    return counts


@app.post("/api/trash/{kind}/{item_id}/restore")
def restore_trash_item(kind: Literal["material", "translation", "term", "source", "reference", "review"], item_id: str) -> dict[str, bool]:
    connection = connect()
    queries = {
        "material": ("""UPDATE materials SET status = 'draft', visibility = 'private', updated_at = ?
            WHERE id = ? AND owner_id = ? AND status = 'archived'
              AND COALESCE(is_public_snapshot, 0) = 0""", (now(), item_id, OWNER_ID)),
        "translation": ("""UPDATE translation_records SET archived = 0, visibility = 'private', updated_at = ?
            WHERE id = ? AND owner_id = ? AND archived = 1
              AND COALESCE(is_public_snapshot, 0) = 0""", (now(), item_id, OWNER_ID)),
        "term": ("UPDATE terms SET archived = 0, updated_at = ? WHERE id = ? AND owner_id = ? AND archived = 1", (now(), item_id, OWNER_ID)),
        "source": ("UPDATE sources SET status = 'draft', visibility = 'private' WHERE id = ? AND owner_id = ? AND status = 'archived'", (item_id, OWNER_ID)),
        "reference": ("""UPDATE reference_translations SET archived = 0, updated_at = ?
            WHERE id = ? AND owner_id = ? AND archived = 1
              AND COALESCE(is_public_snapshot, 0) = 0""", (now(), item_id, OWNER_ID)),
        "review": ("UPDATE review_items SET archived = 0, updated_at = ? WHERE id = ? AND owner_id = ? AND archived = 1", (now(), item_id, OWNER_ID)),
    }
    query, values = queries[kind]
    cursor = connection.execute(query, values)
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="回收站中没有该项目")
    connection.commit()
    connection.close()
    return {"ok": True}


def permanently_delete_material(connection: sqlite3.Connection, material_id: str, payload: TrashDeleteInput) -> dict[str, Any]:
    material = row(connection, """SELECT * FROM materials
        WHERE id = ? AND owner_id = ? AND status = 'archived'
          AND COALESCE(is_public_snapshot, 0) = 0""", (material_id, OWNER_ID))
    if not material:
        raise HTTPException(status_code=404, detail="回收站中没有该材料")
    attempt_ids = [item["id"] for item in rows(connection, "SELECT id FROM attempts WHERE material_id = ?", (material_id,))]
    if payload.delete_reviews:
        review_ids = [item["id"] for item in rows(connection, "SELECT id FROM review_items WHERE material_id = ?", (material_id,))]
        if review_ids:
            marks = ",".join("?" for _ in review_ids)
            connection.execute(f"DELETE FROM review_events WHERE review_item_id IN ({marks})", tuple(review_ids))
            connection.execute(f"DELETE FROM review_items WHERE id IN ({marks})", tuple(review_ids))
    else:
        connection.execute("UPDATE review_items SET material_id = NULL WHERE material_id = ?", (material_id,))
    if payload.delete_terms:
        connection.execute("DELETE FROM terms WHERE material_id = ?", (material_id,))
    else:
        connection.execute("UPDATE terms SET material_id = NULL WHERE material_id = ?", (material_id,))
    if payload.delete_translations:
        connection.execute("DELETE FROM translation_records WHERE material_id = ?", (material_id,))
    else:
        # Freeze source text/title before removing foreign links.  Otherwise a
        # saved translation would become an unreadable orphan after permanent
        # source deletion.
        for translation in rows(
            connection,
            "SELECT * FROM translation_records WHERE material_id = ?",
            (material_id,),
        ):
            source_text, source_title, _ = recovered_translation_source_snapshot(
                connection, translation
            )
            connection.execute(
                """UPDATE translation_records
                SET source_snapshot = COALESCE(NULLIF(source_snapshot, ''), ?),
                    source_title_snapshot = COALESCE(NULLIF(source_title_snapshot, ''), ?)
                WHERE id = ?""",
                (source_text, source_title or material.get("title"), translation["id"]),
            )
        connection.execute("UPDATE translation_records SET material_id = NULL, revision_id = NULL, attempt_id = NULL, updated_at = ? WHERE material_id = ?", (now(), material_id))
    if attempt_ids and not payload.delete_attempts:
        connection.execute("UPDATE materials SET status = 'deleted', visibility = 'private', title = '已删除材料', source_id = NULL, source_url = NULL, updated_at = ? WHERE id = ?", (now(), material_id))
        return {"ok": True, "tombstone": True, "message": "作答与评阅被保留，因此材料已转为不可见占位记录。"}
    if attempt_ids:
        marks = ",".join("?" for _ in attempt_ids)
        run_ids = [item["id"] for item in rows(connection, f"SELECT id FROM evaluation_runs WHERE attempt_id IN ({marks})", tuple(attempt_ids))]
        if run_ids:
            run_marks = ",".join("?" for _ in run_ids)
            connection.execute(f"DELETE FROM model_results WHERE evaluation_run_id IN ({run_marks})", tuple(run_ids))
            connection.execute(f"DELETE FROM evaluation_runs WHERE id IN ({run_marks})", tuple(run_ids))
        connection.execute(f"DELETE FROM attempts WHERE id IN ({marks})", tuple(attempt_ids))
    assets = rows(connection, "SELECT stored_path, storage_key FROM material_assets WHERE material_id = ?", (material_id,))
    draft_ids = [item["id"] for item in rows(connection, "SELECT id FROM extraction_drafts WHERE material_id = ?", (material_id,))]
    if draft_ids:
        marks = ",".join("?" for _ in draft_ids)
        connection.execute(f"DELETE FROM extraction_blocks WHERE draft_id IN ({marks})", tuple(draft_ids))
    connection.execute("DELETE FROM extraction_drafts WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM processing_tasks WHERE payload_json LIKE ?", (f'%"material_id": "{material_id}"%',))
    connection.execute("DELETE FROM practice_drafts WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM reference_translations WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM reference_generation_results WHERE run_id IN (SELECT id FROM reference_generation_runs WHERE material_id = ?)", (material_id,))
    connection.execute("DELETE FROM reference_generation_runs WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM segments WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM material_assets WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM material_revisions WHERE material_id = ?", (material_id,))
    connection.execute("DELETE FROM materials WHERE id = ?", (material_id,))
    with managed_storage_provider() as provider:
        for asset in assets:
            if asset.get("storage_key"):
                try:
                    provider.delete(asset["storage_key"])
                except (OSError, httpx.HTTPError):
                    pass
                continue
            try:
                path = Path(asset["stored_path"]).resolve()
                if ASSET_DIR.resolve() in path.parents and path.exists():
                    path.unlink()
            except OSError:
                pass
    return {"ok": True, "tombstone": False}


@app.delete("/api/trash/{kind}/{item_id}")
def permanently_delete_trash_item(kind: Literal["material", "translation", "term", "source", "reference", "review"], item_id: str, payload: TrashDeleteInput) -> dict[str, Any]:
    connection = connect()
    try:
        if kind == "material":
            result = permanently_delete_material(connection, item_id, payload)
        elif kind == "translation":
            cursor = connection.execute("""DELETE FROM translation_records
                WHERE id = ? AND owner_id = ? AND archived = 1
                  AND COALESCE(is_public_snapshot, 0) = 0""", (item_id, OWNER_ID))
            result = {"ok": cursor.rowcount > 0}
        elif kind == "term":
            cursor = connection.execute("DELETE FROM terms WHERE id = ? AND owner_id = ? AND archived = 1", (item_id, OWNER_ID))
            result = {"ok": cursor.rowcount > 0}
        elif kind == "reference":
            connection.execute("DELETE FROM reference_translation_revisions WHERE reference_id = ? AND owner_id = ?", (item_id, OWNER_ID))
            cursor = connection.execute("""DELETE FROM reference_translations
                WHERE id = ? AND owner_id = ? AND archived = 1
                  AND COALESCE(is_public_snapshot, 0) = 0""", (item_id, OWNER_ID))
            result = {"ok": cursor.rowcount > 0}
        elif kind == "review":
            connection.execute("DELETE FROM review_events WHERE review_item_id = ? AND owner_id = ?", (item_id, OWNER_ID))
            cursor = connection.execute("DELETE FROM review_items WHERE id = ? AND owner_id = ? AND archived = 1", (item_id, OWNER_ID))
            result = {"ok": cursor.rowcount > 0}
        else:
            connection.execute("UPDATE materials SET source_id = NULL WHERE source_id = ?", (item_id,))
            connection.execute("UPDATE subscriptions SET source_id = NULL WHERE source_id = ?", (item_id,))
            cursor = connection.execute("DELETE FROM sources WHERE id = ? AND owner_id = ? AND status = 'archived'", (item_id, OWNER_ID))
            result = {"ok": cursor.rowcount > 0}
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail="回收站中没有该项目")
        connection.commit()
        return result
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/trash/empty")
def empty_trash(payload: EmptyTrashInput) -> dict[str, int]:
    connection = connect()
    deleted = 0
    try:
        selected = set(payload.kinds or ["translation", "term", "source"])
        if "translation" in selected:
            deleted += connection.execute("""DELETE FROM translation_records
                WHERE owner_id = ? AND archived = 1
                  AND COALESCE(is_public_snapshot, 0) = 0""", (OWNER_ID,)).rowcount
        if "term" in selected:
            deleted += connection.execute("DELETE FROM terms WHERE owner_id = ? AND archived = 1", (OWNER_ID,)).rowcount
        if "source" in selected:
            source_ids = [item["id"] for item in rows(connection, "SELECT id FROM sources WHERE owner_id = ? AND status = 'archived'", (OWNER_ID,))]
            for source_id in source_ids:
                connection.execute("UPDATE materials SET source_id = NULL WHERE source_id = ?", (source_id,))
                connection.execute("UPDATE subscriptions SET source_id = NULL WHERE source_id = ?", (source_id,))
            deleted += connection.execute("DELETE FROM sources WHERE owner_id = ? AND status = 'archived'", (OWNER_ID,)).rowcount
        if "reference" in selected:
            reference_ids = [item["id"] for item in rows(connection, """SELECT id FROM reference_translations
                WHERE owner_id = ? AND archived = 1
                  AND COALESCE(is_public_snapshot, 0) = 0""", (OWNER_ID,))]
            for reference_id in reference_ids:
                connection.execute("DELETE FROM reference_translation_revisions WHERE reference_id = ? AND owner_id = ?", (reference_id, OWNER_ID))
            deleted += connection.execute("""DELETE FROM reference_translations
                WHERE owner_id = ? AND archived = 1
                  AND COALESCE(is_public_snapshot, 0) = 0""", (OWNER_ID,)).rowcount
        if "review" in selected:
            review_ids = [item["id"] for item in rows(connection, "SELECT id FROM review_items WHERE owner_id = ? AND archived = 1", (OWNER_ID,))]
            for review_id in review_ids:
                connection.execute("DELETE FROM review_events WHERE review_item_id = ? AND owner_id = ?", (review_id, OWNER_ID))
            deleted += connection.execute("DELETE FROM review_items WHERE owner_id = ? AND archived = 1", (OWNER_ID,)).rowcount
        if "material" in selected:
            for item in rows(connection, """SELECT id FROM materials
                WHERE owner_id = ? AND status = 'archived'
                  AND COALESCE(is_public_snapshot, 0) = 0""", (OWNER_ID,)):
                result = permanently_delete_material(connection, item["id"], TrashDeleteInput(delete_attempts=payload.delete_dependencies, delete_translations=payload.delete_dependencies, delete_terms=payload.delete_dependencies, delete_reviews=payload.delete_dependencies))
                deleted += int(bool(result.get("ok")))
        connection.commit()
        return {"deleted": deleted}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@app.post("/api/review-items/{item_id}/grade")
def grade_review_item(item_id: str, payload: ReviewGradeInput) -> dict[str, Any]:
    intervals = {"again": 1, "hard": 3, "mastered": 30}
    connection = connect()
    item = row(connection, "SELECT * FROM review_items WHERE id = ? AND owner_id = ?", (item_id, OWNER_ID))
    if not item:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到复习项")
    next_due = (datetime.now(timezone.utc) + timedelta(days=intervals[payload.action])).isoformat()
    status = "mastered" if payload.action == "mastered" else "learning"
    connection.execute("UPDATE review_items SET status = ?, next_review_at = ? WHERE id = ?", (status, next_due, item_id))
    connection.execute(
        "INSERT INTO review_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (identifier("review_event"), item_id, OWNER_ID, payload.action, item["status"], next_due, None, now()),
    )
    connection.commit()
    result = row(connection, "SELECT * FROM review_items WHERE id = ?", (item_id,))
    if result:
        result["events"] = rows(
            connection,
            "SELECT * FROM review_events WHERE review_item_id = ? ORDER BY created_at DESC",
            (item_id,),
        )
    connection.close()
    return result or {}


@app.delete("/api/review-items/{item_id}")
def archive_review_item(item_id: str) -> dict[str, bool]:
    connection = connect()
    cursor = connection.execute(
        "UPDATE review_items SET archived = 1, updated_at = ? WHERE id = ? AND owner_id = ? AND archived = 0",
        (now(), item_id, OWNER_ID),
    )
    if cursor.rowcount == 0:
        connection.close()
        raise HTTPException(status_code=404, detail="未找到复习项")
    connection.commit()
    connection.close()
    return {"ok": True}
