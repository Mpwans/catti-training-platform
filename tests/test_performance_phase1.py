from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import fitz
import httpx
import pytest
from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    import importlib

    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "performance.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email: str = "performance@example.test"):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "test-password-123",
            "display_name": "Performance Test",
        },
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client


def make_pdf(page_count: int, *, rich_text: bool = True) -> bytes:
    document = fitz.open()
    for page_number in range(1, page_count + 1):
        page = document.new_page()
        if rich_text:
            text = "\n".join(
                f"第 {page_number} 页：这是用于性能测试的日中双语 PDF 文本。"
                f" 第 {line} 行用于增加版面分析工作量。"
                for line in range(1, 18)
            )
        else:
            text = f"第 {page_number} 页"
        page.insert_text((54, 72), text, fontsize=10)
    try:
        return document.tobytes()
    finally:
        document.close()


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * weight, 2)


def latency_summary(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50_ms": percentile(values, 0.50),
        "p95_ms": percentile(values, 0.95),
        "max_ms": round(max(values), 2) if values else 0.0,
    }


async def timed_get(client: httpx.AsyncClient, path: str) -> tuple[float, int]:
    started_at = time.perf_counter()
    response = await client.get(path)
    return round((time.perf_counter() - started_at) * 1000, 2), response.status_code


async def collect_baseline(client: httpx.AsyncClient, path: str, count: int = 12) -> list[float]:
    values: list[float] = []
    for _ in range(count):
        latency, status = await timed_get(client, path)
        assert status == 200
        values.append(latency)
    return values


async def run_pdf_concurrency_benchmark(app_module, pdf_bytes: bytes) -> dict[str, Any]:
    # This benchmark intentionally forces the local compatibility mode. It
    # measures event-loop responsiveness while the heavy work is in to_thread;
    # Render queue mode is covered by the queue-specific test below.
    app_module.initialize()
    app_module.OCR_ENGINE = None
    app_module.SETTINGS = replace(app_module.SETTINGS, pdf_max_pages=100)
    app_module.uses_background_task_queue = lambda: False
    performance_records: list[dict[str, Any]] = []
    original_log_pdf_performance = app_module.log_pdf_performance

    def capture_pdf_performance(
        performance: dict[str, Any],
        *,
        event: str,
        error_type: str | None = None,
        queued: bool | None = None,
    ) -> None:
        record = dict(performance)
        record["event"] = event
        record["error_type"] = error_type
        record["queued"] = queued
        performance_records.append(record)

    app_module.log_pdf_performance = capture_pdf_performance

    transport = httpx.ASGITransport(app=app_module.app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            registration = await client.post(
                "/api/auth/register",
                json={
                    "email": "benchmark@example.test",
                    "password": "test-password-123",
                    "display_name": "PDF Benchmark",
                },
            )
            assert registration.status_code == 200, registration.text
            client.headers["X-CSRF-Token"] = registration.json()["csrf_token"]

            baseline_health = await collect_baseline(client, "/api/v1/health")
            baseline_me = await collect_baseline(client, "/api/v1/me")

            upload_task = asyncio.create_task(
                client.post(
                    "/api/materials/upload",
                    data={"title": "32-page performance PDF", "language_pair": "ja-zh"},
                    files={"file": ("performance.pdf", pdf_bytes, "application/pdf")},
                )
            )
            during_health: list[float] = []
            during_me: list[float] = []
            await asyncio.sleep(0.01)
            while not upload_task.done():
                health_result, me_result = await asyncio.gather(
                    timed_get(client, "/api/v1/health"),
                    timed_get(client, "/api/v1/me"),
                )
                assert health_result[1] == 200
                assert me_result[1] == 200
                during_health.append(health_result[0])
                during_me.append(me_result[0])
                await asyncio.sleep(0.01)
            upload_response = await upload_task
            assert upload_response.status_code == 200, upload_response.text
    finally:
        app_module.log_pdf_performance = original_log_pdf_performance

    completed_logs = [
        item for item in performance_records if item.get("event") == "reprocess_complete"
    ]
    final_log = completed_logs[-1] if completed_logs else {}
    return {
        "pdf_pages": 32,
        "pdf_file_size": len(pdf_bytes),
        "ocr_triggered": bool(final_log.get("ocr_used")),
        "stages": {
            field: final_log.get(field)
            for field in (
                "request_id",
                "pdf_pages",
                "file_size",
                "upload_read_ms",
                "text_extract_ms",
                "storage_ms",
                "layout_analysis_ms",
                "ocr_used",
                "ocr_pages",
                "ocr_init_ms",
                "ocr_inference_ms",
                "database_write_ms",
                "total_ms",
            )
        },
        "health": {
            "without_pdf": latency_summary(baseline_health),
            "during_pdf": latency_summary(during_health),
        },
        "me": {
            "without_pdf": latency_summary(baseline_me),
            "during_pdf": latency_summary(during_me),
        },
    }


def test_pdf_upload_queues_reprocess_without_running_it_in_request(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "uses_background_task_queue", lambda: True)

    def fail_if_called(_payload):
        raise AssertionError("PDF reprocess must not run inside the upload request")

    monkeypatch.setattr(app_module, "process_pdf_reprocess", fail_if_called)
    client = register(app_module)
    response = client.post(
        "/api/materials/upload",
        data={"title": "Queued PDF", "language_pair": "ja-zh"},
        files={"file": ("queued.pdf", make_pdf(2), "application/pdf")},
    )
    assert response.status_code == 200, response.text

    connection = app_module.connect()
    task = connection.execute(
        "SELECT kind, status FROM processing_tasks WHERE owner_id = ?",
        (app_module.DEFAULT_OWNER_ID,),
    ).fetchone()
    draft_count = connection.execute("SELECT COUNT(*) FROM extraction_drafts").fetchone()[0]
    connection.close()
    assert tuple(task) == ("pdf_reprocess", "queued")
    assert draft_count == 0


def test_pdf_page_limit_returns_friendly_error(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(app_module.SETTINGS, pdf_max_pages=1),
    )
    client = register(app_module, "page-limit@example.test")
    response = client.post(
        "/api/materials/upload",
        data={"title": "Too many pages", "language_pair": "ja-zh"},
        files={"file": ("too-many.pdf", make_pdf(2), "application/pdf")},
    )
    assert response.status_code == 422
    assert "超过当前上限 1 页" in response.text


def test_ocr_engine_is_lazy_reused_and_init_is_thread_safe(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    app_module.OCR_ENGINE = None
    init_count = 0

    class FakeResult:
        json = {"rec_texts": ["OCR result"]}

    class FakePaddleOCR:
        def __init__(self, *, lang: str):
            nonlocal init_count
            assert lang == "japan"
            init_count += 1

        def predict(self, _image):
            return [FakeResult()]

    fake_module = types.ModuleType("paddleocr")
    fake_module.PaddleOCR = FakePaddleOCR
    monkeypatch.setitem(sys.modules, "paddleocr", fake_module)
    pdf_path = tmp_path / "ocr.pdf"
    pdf_path.write_bytes(make_pdf(1, rich_text=False))

    def run_one(index: int):
        metrics: dict[str, Any] = {}
        blocks, mode = app_module.run_local_ocr(pdf_path, metrics)
        return index, blocks, mode, metrics

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(run_one, (1, 2)))

    assert init_count == 1
    assert all(mode == "paddleocr" for _, _, mode, _ in results)
    assert all(blocks[0]["text"] == "OCR result" for _, blocks, _, _ in results)
    assert sum(metrics["ocr_init_ms"] > 0 for *_, metrics in results) <= 1
    assert all(metrics["ocr_inference_ms"] >= 0 for *_, metrics in results)


@pytest.mark.skipif(
    os.getenv("RUN_PDF_PERFORMANCE_BENCHMARK") != "1",
    reason="set RUN_PDF_PERFORMANCE_BENCHMARK=1 to run the 32-page benchmark",
)
def test_pdf_concurrency_benchmark(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    report = asyncio.run(run_pdf_concurrency_benchmark(app_module, make_pdf(32)))
    print(json.dumps(report, ensure_ascii=False, indent=2))
