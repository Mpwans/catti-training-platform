"""Run the Phase 3 benchmark through a temporary local Uvicorn server.

The fixture is intentionally disposable: it uses a temporary SQLite database,
creates only synthetic records, performs only local HTTP requests, and removes
the database after the process stops.  It exercises the ordinary HTTP server
path rather than ASGITransport.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from uuid import uuid4

import httpx

from benchmark_web_phase3 import Sample, summarize


ENDPOINTS = (
    ("health", "/api/v1/health"),
    ("session", "/api/v1/session"),
    ("me", "/api/v1/me"),
    ("bootstrap", "/api/bootstrap"),
    ("materials_library", "/api/workspace?section=library"),
    ("translations", "/api/translations"),
    ("admin_dashboard", "/api/v1/admin/dashboard"),
    ("admin_users", "/api/v1/admin/users"),
)


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def database_url(database_path: Path) -> str:
    return f"sqlite:///{database_path.resolve()}"


def wait_until_ready(base_url: str, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 20
    with httpx.Client(base_url=base_url, timeout=1, trust_env=False) as client:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.stdout.read() if process.stdout else ""
                raise RuntimeError(f"Uvicorn exited during startup: {output[-2000:]}")
            try:
                if client.get("/api/v1/health").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
    raise TimeoutError("Uvicorn did not become ready within 20 seconds")


def register(client: httpx.Client, email: str) -> None:
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "phase3-benchmark-password",
            "display_name": "Phase 3 Benchmark",
        },
    )
    response.raise_for_status()
    client.headers["x-csrf-token"] = response.json()["csrf_token"]


def seed_fixture(client: httpx.Client, database_path: Path, *, items: int, users: int) -> None:
    owner_email = "phase3-owner@example.test"
    register(client, owner_email)

    # The first local registration is normally owner already.  This explicit
    # update makes the temporary fixture deterministic if initialization rules
    # change; it never touches a user-managed database.
    with sqlite3.connect(database_path) as connection:
        connection.execute("UPDATE users SET role = 'owner' WHERE email = ?", (owner_email,))
        connection.commit()

    # Registration is intentionally rate-limited in the application.  The
    # remaining fixture users only exercise the read-only admin list and do
    # not need sessions, so insert them directly into the disposable database.
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(database_path) as connection:
        connection.executemany(
            """INSERT INTO users
            (id, display_name, role, created_at, email, password_hash, is_active,
             username, status, email_verified, last_login_at, updated_at)
            VALUES (?, ?, 'learner', ?, ?, NULL, 1, ?, 'active', 1, NULL, ?)""",
            [
                (
                    f"phase3-user-{uuid4().hex}",
                    f"Phase 3 User {index}",
                    created_at,
                    f"phase3-user-{index}@example.test",
                    f"phase3_user_{index}",
                    created_at,
                )
                for index in range(users - 1)
            ],
        )
        connection.commit()

    material_ids: list[str] = []
    for index in range(items):
        response = client.post(
            "/api/materials",
            json={
                "title": f"Phase 3 material {index}",
                "text": "Synthetic benchmark text.\n\n" * 4,
                "topic": "benchmark",
                "difficulty": "二级",
                "catti_type": "日译中",
            },
        )
        response.raise_for_status()
        material_ids.append(response.json()["id"])

    for index, material_id in enumerate(material_ids):
        response = client.post(
            "/api/translations",
            json={
                "title": f"Phase 3 translation {index}",
                "text": "Synthetic translated benchmark text.",
                "material_id": material_id,
                "source_snapshot": "Synthetic benchmark source text.",
            },
        )
        response.raise_for_status()


def collect(client: httpx.Client, path: str, *, runs: int, warmup_runs: int) -> dict[str, Any]:
    for _ in range(warmup_runs):
        warmup = client.get(path)
        warmup.raise_for_status()
    samples: list[Sample] = []
    for _ in range(runs):
        started_at = time.perf_counter()
        response = client.get(path)
        samples.append(
            Sample(
                latency_ms=round((time.perf_counter() - started_at) * 1000, 2),
                status_code=response.status_code,
            )
        )
        response.raise_for_status()
    return {"path": path, **summarize(samples)}


def run(*, runs: int, warmup_runs: int, items: int, users: int) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(
        prefix="catti-phase3-", ignore_cleanup_errors=True
    ) as temporary_directory:
        database_path = Path(temporary_directory) / "phase3.db"
        port = free_loopback_port()
        base_url = f"http://127.0.0.1:{port}"
        environment = os.environ.copy()
        environment.update(
            {
                "DATABASE_URL": database_url(database_path),
                "CATTI_AUTH_MODE": "local",
                "CATTI_STORAGE_MODE": "local",
                "CATTI_TASK_MODE": "inline",
                "CATTI_EMBEDDED_WORKER": "0",
                "PYTHONUNBUFFERED": "1",
            }
        )
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "backend.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=root,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            wait_until_ready(base_url, process)
            with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
                seed_fixture(client, database_path, items=items, users=users)
                return {
                    "benchmark": "web_performance_phase3_local_http",
                    "method": "sequential_keepalive_get_via_uvicorn",
                    "fixture": {"materials": items, "translations": items, "users": users},
                    "runs_per_endpoint": runs,
                    "warmup_runs": warmup_runs,
                    "endpoints": {
                        name: collect(client, path, runs=runs, warmup_runs=warmup_runs)
                        for name, path in ENDPOINTS
                    },
                    "limitations": [
                        "This is an isolated local SQLite fixture, not a Render, Supabase PostgreSQL, or Cloudflare measurement.",
                        "It measures end-to-end local HTTP latency and does not emit request bodies, cookies, or credentials.",
                    ],
                }
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()
            # Windows can hold a just-closed SQLite handle briefly after the
            # Uvicorn child exits.  Let it release before TemporaryDirectory
            # removes the disposable fixture.
            time.sleep(0.25)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--warmup-runs", type=int, default=3)
    parser.add_argument("--items", type=int, default=12)
    parser.add_argument("--users", type=int, default=12)
    args = parser.parse_args()
    if not (1 <= args.runs <= 500 and args.warmup_runs >= 0 and args.items >= 1 and args.users >= 1):
        parser.error("runs must be 1-500; warmup-runs >= 0; items/users >= 1")
    print(json.dumps(run(**vars(args)), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
