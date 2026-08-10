import importlib
import json
from contextlib import contextmanager

from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "public-content.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email, name):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": "test-password-123", "display_name": name},
    )
    assert response.status_code == 200, response.text
    csrf = response.json().get("csrf_token")
    if csrf:
        client.headers["X-CSRF-Token"] = csrf
    return client, response.json()["user"]


def create_material(client, *, title="Private source", text="source text", reference_text=None):
    payload = {"title": title, "text": text, "language_pair": "ja-zh"}
    if reference_text is not None:
        payload["reference_text"] = reference_text
    response = client.post("/api/materials", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def approve(client, submission_id):
    response = client.post(
        f"/api/v1/admin/submissions/{submission_id}/decision",
        json={"decision": "approved", "reason": "fixture approval"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def publish(client, content_id, bucket):
    response = client.post(
        f"/api/v1/admin/content/{bucket}/{content_id}/publish",
        json={"reason": "fixture publication"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_material_submission_override_is_frozen_and_only_submitted_content_is_inventory(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    contributor, contributor_user = register(
        app_module, "contributor@example.test", "Contributor"
    )
    role = owner.patch(
        f"/api/v1/admin/users/{contributor_user['id']}",
        json={"role": "contributor", "status": "active", "reason": "fixture role"},
    )
    assert role.status_code == 200

    submitted_material = create_material(
        contributor, title="Private live title", text="private live source"
    )
    create_material(contributor, title="Never submitted", text="must not leak")
    submission = contributor.post(
        "/api/v1/submissions",
        json={
            "resource_type": "material",
            "resource_id": submitted_material["id"],
            "snapshot_override": {
                "title": "Edited public title",
                "text": "frozen public source",
                "topic": "public-topic",
            },
        },
    )
    assert submission.status_code == 200, submission.text
    assert submission.json()["snapshot"]["text"] == "frozen public source"

    approved = approve(owner, submission.json()["id"])
    content = approved["public_content"]
    assert content["resource_type"] == "materials"
    assert content["origin_resource_type"] == "material"
    assert content["snapshot"]["title"] == "Edited public title"

    # Private edits after approval cannot change the approved public copy.
    changed = contributor.post(
        f"/api/materials/{submitted_material['id']}/revisions",
        json={"text": "changed private source", "reason": "private edit"},
    )
    assert changed.status_code == 200

    inventory = owner.get("/api/v1/admin/content")
    assert inventory.status_code == 200
    assert len(inventory.json()["items"]) == 1
    item = inventory.json()["items"][0]
    assert item["id"] == content["id"]
    assert item["snapshot"]["text"] == "frozen public source"
    assert "Never submitted" not in json.dumps(inventory.json(), ensure_ascii=False)

    published = publish(owner, content["id"], "materials")
    assert published["id"] == content["id"]
    assert published["public_resource_id"]
    anonymous = TestClient(app_module.app)
    listing = anonymous.get("/api/v1/public/materials")
    assert listing.status_code == 200
    assert len(listing.json()["items"]) == 1
    detail = anonymous.get(f"/api/v1/public/materials/{listing.json()['items'][0]['id']}")
    assert detail.status_code == 200
    assert detail.json()["title"] == "Edited public title"
    assert detail.json()["revision"]["text"] == "frozen public source"


def test_reference_submission_is_public_material_with_verified_reference(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    material = create_material(
        owner,
        title="Source material",
        text="frozen source for reference",
        reference_text="private reference text",
    )
    reference = owner.get(f"/api/materials/{material['id']}/references").json()[
        "references"
    ][0]
    submission = owner.post(
        "/api/v1/submissions",
        json={
            "resource_type": "reference",
            "resource_id": reference["id"],
            "snapshot_override": {
                "title": "Reference material title",
                "source_text": "approved source snapshot",
                "reference_text": "approved reference snapshot",
                "source_label": "editor verified",
            },
        },
    )
    assert submission.status_code == 200, submission.text
    approved = approve(owner, submission.json()["id"])
    content = approved["public_content"]
    assert content["resource_type"] == "materials"
    assert content["origin_resource_type"] == "reference"
    assert content["has_reference"] is True

    inventory = owner.get("/api/v1/admin/content").json()
    assert len(inventory["materials"]) == 1
    assert inventory["references"] == []
    publish(owner, content["id"], "materials")

    anonymous = TestClient(app_module.app)
    listed = anonymous.get("/api/v1/public/materials").json()["items"]
    assert len(listed) == 1
    detail = anonymous.get(f"/api/v1/public/materials/{listed[0]['id']}").json()
    assert detail["revision"]["text"] == "approved source snapshot"
    assert detail["references"][0]["text"] == "approved reference snapshot"
    assert detail["references"][0]["verification_status"] == "verified"


def test_translation_snapshot_survives_source_deletion_and_public_endpoint_is_isolated(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    material = create_material(owner, title="Delete later", text="durable original text")
    saved = owner.post(
        "/api/translations",
        json={
            "title": "Saved translation",
            "text": "saved target text",
            "material_id": material["id"],
            "revision_id": material["current_revision_id"],
            "source_label": "practice",
        },
    )
    assert saved.status_code == 200, saved.text
    translation = saved.json()
    assert translation["source_snapshot"] == "durable original text"

    # A second personal translation has no submission and must never leak.
    private = owner.post(
        "/api/translations",
        json={
            "title": "Private only",
            "text": "private target",
            "source_snapshot": "private source",
            "source_title_snapshot": "Private source title",
        },
    )
    assert private.status_code == 200

    submission = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "translation", "resource_id": translation["id"]},
    )
    assert submission.status_code == 200, submission.text
    content = approve(owner, submission.json()["id"])["public_content"]
    assert content["resource_type"] == "translations"
    assert content["origin_resource_type"] == "translation"
    publish(owner, content["id"], "translations")

    assert owner.delete(f"/api/materials/{material['id']}").status_code == 200
    deleted = owner.request(
        "DELETE",
        f"/api/trash/material/{material['id']}",
        json={
            "delete_attempts": False,
            "delete_translations": False,
            "delete_terms": False,
            "delete_reviews": False,
        },
    )
    assert deleted.status_code == 200, deleted.text
    context = owner.get(f"/api/translations/{translation['id']}/practice-context")
    assert context.status_code == 200, context.text
    assert context.json()["detached"] is True
    assert context.json()["source_snapshot"] == "durable original text"
    assert context.json()["translation"]["text"] == "saved target text"

    anonymous = TestClient(app_module.app)
    public = anonymous.get("/api/v1/public/translations")
    assert public.status_code == 200
    assert len(public.json()["items"]) == 1
    record = public.json()["items"][0]
    assert record["source_text"] == "durable original text"
    assert record["translation_text"] == "saved target text"
    assert anonymous.get(f"/api/v1/public/translations/{record['id']}").status_code == 200

    deleted_content = owner.request(
        "DELETE",
        f"/api/v1/admin/content/translations/{content['id']}",
        json={"reason": "fixture delete"},
    )
    assert deleted_content.status_code == 200, deleted_content.text
    assert anonymous.get("/api/v1/public/translations").json()["items"] == []


def test_interactive_pdf_reprocess_reuses_ready_draft_without_task_center_rows(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, user = register(app_module, "owner@example.test", "Owner")
    material = owner.post(
        "/api/materials/upload",
        data={"title": "PDF fixture", "language_pair": "ja-zh"},
        files={"file": ("fixture.txt", "source text", "text/plain")},
    ).json()
    connection = app_module.connect()
    asset = dict(
        connection.execute(
            "SELECT * FROM material_assets WHERE material_id = ?", (material["id"],)
        ).fetchone()
    )
    connection.execute(
        "UPDATE material_assets SET original_name = 'fixture.pdf' WHERE id = ?",
        (asset["id"],),
    )
    connection.commit()
    connection.close()

    @contextmanager
    def fake_asset_path(_asset):
        yield tmp_path / "fixture.pdf"

    calls = []

    def fake_classify(_path):
        calls.append(True)
        return (
            [
                {
                    "page_number": 1,
                    "sort_order": 1,
                    "x0": 0,
                    "y0": 0,
                    "x1": 100,
                    "y1": 20,
                    "text": "calibrated source",
                    "role": "body",
                    "included": True,
                    "confidence": 0.9,
                }
            ],
            0.9,
            "native-layout",
        )

    monkeypatch.setattr(app_module, "material_asset_local_path", fake_asset_path)
    monkeypatch.setattr(app_module, "classify_blocks", fake_classify)
    monkeypatch.setattr(app_module, "uses_background_task_queue", lambda: True)

    first = owner.post(f"/api/materials/{material['id']}/reprocess?mode=interactive")
    second = owner.post(f"/api/materials/{material['id']}/reprocess?mode=interactive")
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["queued"] is False
    assert first.json()["reused"] is False
    assert second.json()["reused"] is True
    assert second.json()["draft"]["id"] == first.json()["draft"]["id"]
    assert calls == [True]

    connection = app_module.connect()
    task_count = connection.execute(
        "SELECT COUNT(*) FROM processing_tasks WHERE owner_id = ?", (user["id"],)
    ).fetchone()[0]
    connection.close()
    assert task_count == 0


def test_publication_update_is_postgres_boolean_safe(tmp_path, monkeypatch):
    """Publishing must not rely on SQLite accepting 0/1 as CASE booleans."""

    app_module = configure_app(tmp_path, monkeypatch)
    monkeypatch.setattr(app_module, "now", lambda: "2026-08-10T00:00:00+00:00")

    class Cursor:
        def __init__(self, result=None):
            self.result = result

        def fetchone(self):
            return self.result

    class RecordingConnection:
        def __init__(self):
            self.calls = []

        def execute(self, query, values=()):
            self.calls.append((query, values))
            if "SELECT * FROM materials" in query:
                return Cursor({"id": "public-material"})
            if "SELECT * FROM public_content_records" in query:
                return Cursor(
                    {
                        "id": "public-record",
                        "visibility": "public",
                        "status": "published",
                    }
                )
            return Cursor()

    record = {
        "id": "public-record",
        "public_resource_type": "material",
        "public_resource_id": "public-material",
    }
    connection = RecordingConnection()

    app_module.set_public_content_record_publication(
        connection, record, published=True
    )
    publish_update = next(
        (query, values)
        for query, values in connection.calls
        if "UPDATE public_content_records" in query
    )
    assert "CASE WHEN" not in publish_update[0]
    assert publish_update[1] == (
        "public",
        "published",
        "2026-08-10T00:00:00+00:00",
        "2026-08-10T00:00:00+00:00",
        "public-record",
    )

    connection.calls.clear()
    app_module.set_public_content_record_publication(
        connection, record, published=False
    )
    unpublish_update = next(
        (query, values)
        for query, values in connection.calls
        if "UPDATE public_content_records" in query
    )
    assert "published_at" not in unpublish_update[0]
    assert unpublish_update[1] == (
        "private",
        "draft",
        "2026-08-10T00:00:00+00:00",
        "public-record",
    )
