from __future__ import annotations

import io
import json
import os
from pathlib import Path
import uuid

import fitz
import pytest
from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    import importlib
    from dataclasses import replace

    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "phase2.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    monkeypatch.setattr(
        app_module,
        "SETTINGS",
        replace(app_module.SETTINGS, pdf_max_pages=100),
    )
    app_module.initialize()
    return app_module


def native_pdf(page_count: int, *, short: bool = False) -> bytes:
    document = fitz.open()
    try:
        for page_number in range(1, page_count + 1):
            page = document.new_page()
            if short:
                text = (
                    f"Page {page_number}: short native source text. "
                    "It is readable and should not require OCR."
                )
                page.insert_text((54, 72), text, fontsize=12)
                continue
            text = "\n".join(
                f"Native page {page_number} line {line}: stable source text for regression."
                for line in range(1, 8)
            )
            page.insert_text((54, 120), text, fontsize=12)
        return document.tobytes()
    finally:
        document.close()


def rendered_text_png(text: str = "OCR TEST DOCUMENT") -> bytes:
    source = fitz.open()
    try:
        page = source.new_page(width=595, height=842)
        page.insert_textbox((70, 120, 525, 260), text, fontsize=28)
        page.insert_textbox(
            (70, 300, 525, 460),
            "Scanned page text is intentionally rasterized.",
            fontsize=20,
        )
        return page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False).tobytes("png")
    finally:
        source.close()


def image_pdf(page_count: int = 1, *, blank: bool = False) -> bytes:
    image = rendered_text_png() if not blank else None
    document = fitz.open()
    try:
        for _ in range(page_count):
            page = document.new_page(width=595, height=842)
            if image is not None:
                page.insert_image(page.rect, stream=image)
        return document.tobytes()
    finally:
        document.close()


def mixed_native_scan_pdf() -> bytes:
    image = rendered_text_png("MIXED OCR PAGE")
    document = fitz.open()
    try:
        for page_number in range(1, 33):
            page = document.new_page()
            if page_number < 32:
                page.insert_text(
                    (54, 120),
                    f"Native page {page_number} has a complete readable source paragraph.",
                    fontsize=12,
                )
            else:
                page.insert_image(page.rect, stream=image)
        return document.tobytes()
    finally:
        document.close()


def page_metric(analysis: dict, page_number: int) -> dict:
    return next(
        item
        for item in analysis["page_metrics"]
        if item["page_number"] == page_number
    )


def test_a_short_native_pdf_is_kept_without_ocr(tmp_path):
    import backend.app as app_module

    pdf = tmp_path / "a-short.pdf"
    pdf.write_bytes(native_pdf(1, short=True))
    blocks, quality, mode = app_module.classify_blocks(pdf)
    assert mode == "native_layout"
    assert quality >= 0.9
    assert blocks.analysis["ocr_candidate_pages"] == []
    assert page_metric(blocks.analysis, 1)["body_chars"] > 0
    assert any(item["included"] for item in blocks)


def test_b_32_native_pages_are_complete_and_do_not_trigger_ocr(tmp_path):
    import backend.app as app_module

    pdf = tmp_path / "b-native-32.pdf"
    pdf.write_bytes(native_pdf(32))
    blocks, quality, _ = app_module.classify_blocks(pdf)
    assert quality >= 0.9
    assert blocks.analysis["ocr_candidate_pages"] == []
    assert len(blocks.analysis["page_metrics"]) == 32
    assert all(not metric["ocr_candidate"] for metric in blocks.analysis["page_metrics"])
    assert all(metric["body_chars"] > 0 for metric in blocks.analysis["page_metrics"])
    assert all("Native page" in " ".join(item["text"] for item in blocks.analysis["page_blocks"][page]) for page in range(1, 33))


def test_b0_repeated_top_body_is_not_classified_as_header(tmp_path):
    import backend.app as app_module

    document = fitz.open()
    try:
        for page_number in range(1, 33):
            page = document.new_page()
            text = "\n".join(
                f"Page {page_number} repeated body line {line}: this is source text, not page chrome."
                for line in range(1, 10)
            )
            page.insert_text((54, 72), text, fontsize=10)
        pdf = tmp_path / "b0-top-body.pdf"
        pdf.write_bytes(document.tobytes())
    finally:
        document.close()

    blocks, quality, _ = app_module.classify_blocks(pdf)
    assert quality >= 0.9
    assert blocks.analysis["ocr_candidate_pages"] == []
    assert all(page_metric(blocks.analysis, page)["body_chars"] > 0 for page in range(1, 33))
    assert not any(
        item["role"] == "header" and not item["included"]
        for item in blocks
    )


def test_c_only_the_scan_page_is_an_ocr_candidate(tmp_path):
    import backend.app as app_module

    pdf = tmp_path / "c-mixed.pdf"
    pdf.write_bytes(mixed_native_scan_pdf())
    blocks, _, _ = app_module.classify_blocks(pdf)
    assert blocks.analysis["ocr_candidate_pages"] == [32]
    assert sum(metric["ocr_candidate"] for metric in blocks.analysis["page_metrics"]) == 1
    assert all(not page_metric(blocks.analysis, page)["ocr_candidate"] for page in range(1, 32))


def test_e_double_column_native_text_is_retained(tmp_path):
    import backend.app as app_module

    document = fitz.open()
    try:
        page = document.new_page()
        page.insert_textbox(
            (40, 70, 280, 760),
            "Left column source text.\n" * 12,
            fontsize=12,
        )
        page.insert_textbox(
            (315, 70, 555, 760),
            "Right column source text.\n" * 12,
            fontsize=12,
        )
        pdf = tmp_path / "e-double-column.pdf"
        pdf.write_bytes(document.tobytes())
    finally:
        document.close()

    blocks, _, _ = app_module.classify_blocks(pdf)
    assert blocks.analysis["ocr_candidate_pages"] == []
    text = "\n".join(item["text"] for item in blocks if item["included"])
    assert "Left column source text." in text
    assert "Right column source text." in text


def test_f_table_native_text_is_retained(tmp_path):
    import backend.app as app_module

    document = fitz.open()
    try:
        page = document.new_page()
        for row in range(4):
            for column in range(3):
                x = 60 + column * 160
                y = 100 + row * 55
                page.draw_rect(fitz.Rect(x - 8, y - 20, x + 130, y + 12), color=(0, 0, 0), width=0.5)
                page.insert_text((x, y), f"R{row + 1}C{column + 1}", fontsize=11)
        pdf = tmp_path / "f-table.pdf"
        pdf.write_bytes(document.tobytes())
    finally:
        document.close()

    blocks, _, _ = app_module.classify_blocks(pdf)
    assert blocks.analysis["ocr_candidate_pages"] == []
    text = "\n".join(item["text"] for item in blocks if item["included"])
    assert all(f"R{row}C{column}" in text for row in range(1, 5) for column in range(1, 4))


def register(client: TestClient, email: str) -> None:
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "test-password-123",
            "display_name": "Phase 2 OCR Test",
        },
    )
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]


def test_non_pdf_empty_file_is_still_rejected(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client = TestClient(app_module.app)
    register(client, f"empty-{uuid.uuid4().hex}@example.test")
    response = client.post(
        "/api/materials/upload",
        data={"title": "Empty text file", "language_pair": "ja-zh"},
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert response.status_code == 422


@pytest.mark.skipif(
    os.getenv("RUN_PDF_EXTRACTION_E2E") != "1",
    reason="set RUN_PDF_EXTRACTION_E2E=1 to run real PaddleOCR upload regressions",
)
def test_d_real_ocr_upload_success_and_failure(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "uses_background_task_queue", lambda: False)
    app_module.OCR_ENGINE = None
    events: list[dict] = []
    monkeypatch.setattr(
        app_module,
        "log_pdf_performance",
        lambda performance, *, event, error_type=None, queued=None: events.append(
            {
                "event": event,
                "error_type": error_type,
                "metrics": {
                    key: performance.get(key)
                    for key in (
                        "ocr_candidate_pages",
                        "ocr_attempted_pages",
                        "ocr_success_pages",
                        "ocr_nonempty_pages",
                        "ocr_failed_pages",
                        "ocr_init_ms",
                        "ocr_inference_ms",
                    )
                },
            }
        ),
    )
    client = TestClient(app_module.app)
    register(client, f"phase2-{uuid.uuid4().hex}@example.test")

    success = client.post(
        "/api/materials/upload",
        data={"title": "Pure scan success", "language_pair": "ja-zh"},
        files={"file": ("scan.pdf", image_pdf(), "application/pdf")},
    )
    assert success.status_code == 200, success.text
    material = success.json()
    assert material["status"] == "draft"
    assert material["current_text"]
    successful_log = next(item for item in events if item["event"] == "reprocess_complete")
    assert successful_log["metrics"]["ocr_candidate_pages"] == 1
    assert successful_log["metrics"]["ocr_attempted_pages"] == 1
    assert successful_log["metrics"]["ocr_success_pages"] == 1
    assert successful_log["metrics"]["ocr_nonempty_pages"] == 1

    failed = client.post(
        "/api/materials/upload",
        data={"title": "Pure scan failure", "language_pair": "ja-zh"},
        files={"file": ("blank-scan.pdf", image_pdf(blank=True), "application/pdf")},
    )
    assert failed.status_code == 422, failed.text
    connection = app_module.connect()
    failed_material = connection.execute(
        "SELECT id FROM materials WHERE title = ? ORDER BY created_at DESC LIMIT 1",
        ("Pure scan failure",),
    ).fetchone()
    row = connection.execute("SELECT * FROM materials WHERE id = ?", (failed_material[0],)).fetchone()
    revision = connection.execute(
        "SELECT text FROM material_revisions WHERE id = ?", (row["current_revision_id"],)
    ).fetchone()
    connection.close()
    assert row["status"] == "failed"
    assert not revision["text"]


def _find_real_pdfs() -> list[Path]:
    root = Path(os.getenv("CATTI_REAL_PDF_ROOT", r"D:\资料"))
    if not root.exists():
        return []
    candidates = []
    for path in root.rglob("*.pdf"):
        name = path.name
        if "政府工作报告" in name or "CATTI" in name.upper():
            candidates.append(path)
    return candidates[:8]


@pytest.mark.parametrize("pdf_path", _find_real_pdfs(), ids=lambda path: path.name)
def test_real_materials_page_quality_is_observable_without_text_logging(pdf_path):
    import backend.app as app_module

    analysis = app_module.classify_pdf_pages(pdf_path)
    assert len(analysis["page_metrics"]) == analysis["page_metrics"][-1]["page_number"]
    print(
        json.dumps(
            {
                "file_name": pdf_path.name,
                "pdf_pages": len(analysis["page_metrics"]),
                "native_text_pages": sum(item["native_chars"] > 0 for item in analysis["page_metrics"]),
                "quality": analysis["quality"],
                "ocr_candidate_pages": analysis["ocr_candidate_pages"],
            },
            ensure_ascii=False,
        )
    )
