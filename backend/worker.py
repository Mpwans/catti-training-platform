from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import socket
import sys
import threading
import time
from typing import Any, Callable

from fastapi import HTTPException
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

try:
    from psycopg import OperationalError as PsycopgOperationalError
except ImportError:
    PsycopgOperationalError = SQLAlchemyOperationalError

from backend.app import (
    CURRENT_LEASE_TOKEN,
    CURRENT_OWNER_ID,
    CURRENT_PROCESSING_TASK_ID,
    CURRENT_WORKER_ID,
    EvaluationInput,
    LEASE_GUARD,
    ProcessingLeaseLost,
    connect,
    initialize,
    perform_evaluation,
    process_pdf_reprocess,
)
from backend.catti_api.tasks import (
    claim_next_task,
    fail_task,
    finish_task,
    has_active_lease,
    renew_lease,
)


TaskHandler = Callable[[dict[str, Any]], dict[str, Any] | None]
HANDLERS: dict[str, TaskHandler] = {}
LOGGER = logging.getLogger(__name__)
TRANSIENT_DATABASE_ERRORS = (
    sqlite3.OperationalError,
    SQLAlchemyOperationalError,
    PsycopgOperationalError,
)


class LeaseHeartbeat:
    def __init__(
        self,
        task_id: str,
        worker_id: str,
        lease_token: str,
        *,
        lease_seconds: float,
        interval_seconds: float,
        connect_factory: Callable[[], Any] = connect,
        wait_for_interval: Callable[[float], bool] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        _validate_worker_timing(lease_seconds, interval_seconds)
        self.task_id = task_id
        self.worker_id = worker_id
        self.lease_token = lease_token
        self.lease_seconds = lease_seconds
        self.interval_seconds = interval_seconds
        self._connect_factory = connect_factory
        self._stop_event = threading.Event()
        self._lease_lost_event = threading.Event()
        self._wait_for_interval = wait_for_interval or self._stop_event.wait
        self._monotonic = monotonic
        self._renewal_deadline = (
            monotonic() + lease_seconds - interval_seconds
        )
        self._thread = threading.Thread(
            target=self.run,
            name=f"lease-heartbeat-{task_id}",
            daemon=True,
        )

    @property
    def lease_lost(self) -> bool:
        return self._lease_lost_event.is_set()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def join(self) -> None:
        self._thread.join()

    def run(self) -> None:
        while not self._wait_for_interval(self.interval_seconds):
            connection = None
            try:
                connection = self._connect_factory()
                renewed = renew_lease(
                    connection,
                    self.task_id,
                    self.worker_id,
                    self.lease_token,
                    lease_seconds=self.lease_seconds,
                )
                if not renewed:
                    self._lease_lost_event.set()
                    LOGGER.warning(
                        "Worker lease lost for task %s; handler result will be discarded",
                        self.task_id,
                    )
                    return
                self._renewal_deadline = (
                    self._monotonic()
                    + self.lease_seconds
                    - self.interval_seconds
                )
            except TRANSIENT_DATABASE_ERRORS as error:
                if self._monotonic() >= self._renewal_deadline:
                    self._lease_lost_event.set()
                    LOGGER.warning(
                        "Worker lease renewal deadline passed for task %s: %s",
                        self.task_id,
                        error,
                    )
                    return
                LOGGER.warning(
                    "Transient lease renewal error for task %s: %s",
                    self.task_id,
                    error,
                )
                continue
            except Exception:
                self._lease_lost_event.set()
                LOGGER.exception(
                    "Worker lease renewal failed for task %s; handler result will be discarded",
                    self.task_id,
                )
                return
            finally:
                if connection is not None:
                    connection.close()


def _validate_worker_timing(lease_seconds: float, interval_seconds: float) -> None:
    if lease_seconds <= 0:
        raise ValueError("Worker lease seconds must be positive")
    if interval_seconds <= 0 or interval_seconds >= lease_seconds / 2:
        raise ValueError("Worker heartbeat seconds must be positive and less than half the lease")


def worker_timing_from_env() -> tuple[float, float]:
    lease_seconds = max(10.0, float(os.getenv("CATTI_WORKER_LEASE_SECONDS", "120")))
    heartbeat_value = os.getenv("CATTI_WORKER_HEARTBEAT_SECONDS")
    interval_seconds = (
        float(heartbeat_value) if heartbeat_value is not None else lease_seconds / 3
    )
    _validate_worker_timing(lease_seconds, interval_seconds)
    return lease_seconds, interval_seconds


def register_handler(kind: str, handler: TaskHandler) -> None:
    HANDLERS[kind] = handler


def run_once(
    worker_id: str,
    *,
    lease_seconds: float | None = None,
    heartbeat_interval_seconds: float | None = None,
    heartbeat_factory: Callable[..., Any] = LeaseHeartbeat,
) -> bool:
    configured_lease, configured_interval = worker_timing_from_env()
    active_lease = configured_lease if lease_seconds is None else lease_seconds
    active_interval = (
        configured_interval
        if heartbeat_interval_seconds is None
        else heartbeat_interval_seconds
    )
    _validate_worker_timing(active_lease, active_interval)
    connection = connect()
    task = None
    try:
        task = claim_next_task(connection, worker_id, lease_seconds=active_lease)
        if not task:
            return False
        if task.get("result_json") is not None:
            if not finish_task(
                connection,
                task["id"],
                worker_id,
                task["lease_token"],
                result_json=task["result_json"],
            ):
                LOGGER.warning(
                    "Discarding cached result for task %s because ownership changed",
                    task["id"],
                )
            return True
        handler = HANDLERS.get(task["kind"])
        if handler is None:
            fail_task(
                connection,
                task["id"],
                worker_id,
                task["lease_token"],
                f"No worker handler registered for {task['kind']}",
                permanent=True,
            )
            return True
        heartbeat = heartbeat_factory(
            task_id=task["id"],
            worker_id=worker_id,
            lease_token=task["lease_token"],
            lease_seconds=active_lease,
            interval_seconds=active_interval,
        )
        result = None
        task_error: Exception | None = None
        heartbeat.start()
        try:
            payload = json.loads(task.get("payload_json") or "{}")
            owner_token = CURRENT_OWNER_ID.set(str(task["owner_id"]))
            task_token = CURRENT_PROCESSING_TASK_ID.set(str(task["id"]))
            worker_token = CURRENT_WORKER_ID.set(worker_id)
            lease_token = CURRENT_LEASE_TOKEN.set(str(task["lease_token"]))

            def guard() -> bool:
                guard_connection = connect()
                try:
                    return has_active_lease(
                        guard_connection,
                        task["id"],
                        worker_id,
                        task["lease_token"],
                    )
                finally:
                    guard_connection.close()

            guard_token = LEASE_GUARD.set(guard)
            try:
                result = handler(payload)
            finally:
                LEASE_GUARD.reset(guard_token)
                CURRENT_LEASE_TOKEN.reset(lease_token)
                CURRENT_WORKER_ID.reset(worker_token)
                CURRENT_PROCESSING_TASK_ID.reset(task_token)
                CURRENT_OWNER_ID.reset(owner_token)
        except Exception as error:
            task_error = error
        finally:
            heartbeat.stop()
            heartbeat.join()

        if heartbeat.lease_lost:
            LOGGER.warning(
                "Discarding handler outcome for task %s because its lease was lost",
                task["id"],
            )
            return True
        if isinstance(task_error, ProcessingLeaseLost):
            LOGGER.warning(
                "Discarding handler outcome for task %s because its lease was lost",
                task["id"],
            )
            return True
        if isinstance(task_error, HTTPException):
            failed = fail_task(
                connection,
                task["id"],
                worker_id,
                task["lease_token"],
                str(task_error.detail),
                permanent=400 <= task_error.status_code < 500,
            )
            if failed is None:
                LOGGER.warning(
                    "Discarding failure for task %s because ownership changed",
                    task["id"],
                )
        elif task_error is not None:
            failed = fail_task(
                connection,
                task["id"],
                worker_id,
                task["lease_token"],
                str(task_error),
            )
            if failed is None:
                LOGGER.warning(
                    "Discarding failure for task %s because ownership changed",
                    task["id"],
                )
        elif not finish_task(
            connection,
            task["id"],
            worker_id,
            task["lease_token"],
            result_json=json.dumps(result or {}, ensure_ascii=False),
        ):
            LOGGER.warning(
                "Discarding result for task %s because ownership changed or it was cancelled",
                task["id"],
            )
    except Exception as error:
        if task is None:
            raise
        failed = fail_task(
            connection,
            task["id"],
            worker_id,
            task["lease_token"],
            str(error),
        )
        if failed is None:
            LOGGER.exception("Worker failed after losing task %s", task["id"])
    finally:
        connection.close()
    return True


register_handler("pdf_reprocess", process_pdf_reprocess)


def process_evaluation(payload: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(perform_evaluation(EvaluationInput.model_validate(payload)))


register_handler("evaluation", process_evaluation)


def main() -> None:
    initialize()
    worker_id = os.getenv("CATTI_WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"
    poll_seconds = max(0.2, float(os.getenv("CATTI_WORKER_POLL_SECONDS", "1.5")))
    lease_seconds, heartbeat_seconds = worker_timing_from_env()
    while True:
        try:
            processed = run_once(
                worker_id,
                lease_seconds=lease_seconds,
                heartbeat_interval_seconds=heartbeat_seconds,
            )
        except TRANSIENT_DATABASE_ERRORS as error:
            print(f"Worker database temporarily unavailable: {error}", file=sys.stderr)
            time.sleep(poll_seconds)
            continue
        if not processed:
            time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
