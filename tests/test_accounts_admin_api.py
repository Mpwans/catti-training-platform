import importlib
import json
import sqlite3
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def configure_app(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "catti-admin-test.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    return app_module


def register(app_module, email, display_name):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "test-password-123",
            "display_name": display_name,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    if payload.get("csrf_token"):
        client.headers["X-CSRF-Token"] = payload["csrf_token"]
    return client, payload["user"]


def refresh_csrf(client):
    response = client.get("/api/v1/session")
    assert response.status_code == 200
    token = response.json().get("csrf_token")
    if token:
        client.headers["X-CSRF-Token"] = token
    return response.json()


def create_material(client, title="权限测试材料"):
    response = client.post(
        "/api/materials",
        json={
            "title": title,
            "text": "地域社会との共生が重要だ。",
            "topic": "社会",
            "difficulty": "二级",
            "catti_type": "日译中",
            "language_pair": "ja-zh",
        },
    )
    assert response.status_code == 200
    return response.json()


def update_user(owner, user_id, *, role, status="active", reason="测试权限调整"):
    response = owner.patch(
        f"/api/v1/admin/users/{user_id}",
        json={"role": role, "status": status, "reason": reason},
    )
    assert response.status_code == 200, response.text
    return response.json()


def approve_and_publish(client, resource_type, resource_id):
    submission = client.post(
        "/api/v1/submissions",
        json={"resource_type": resource_type, "resource_id": resource_id},
    )
    assert submission.status_code == 200, submission.text
    decision = client.post(
        f"/api/v1/admin/submissions/{submission.json()['id']}/decision",
        json={"decision": "approved", "reason": "security regression fixture"},
    )
    assert decision.status_code == 200, decision.text
    plural = {
        "material": "materials",
        "translation": "translations",
        "reference": "references",
        "source": "sources",
    }[resource_type]
    published = client.post(
        f"/api/v1/admin/content/{plural}/{resource_id}/publish",
        json={"reason": "security regression fixture"},
    )
    assert published.status_code == 200, published.text
    return published.json()


def test_session_profile_and_username_contract(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Test Owner")

    session = refresh_csrf(owner)
    assert session["authenticated"] is True
    assert session["auth_mode"] == "local"
    assert session["user"]["username"] == "mpw"
    assert session["user"]["role"] == "owner"
    assert session["user"]["status"] == "active"
    assert session["user"]["email_verified"] is True
    assert "users.manage_roles" in session["permissions"]
    assert session["csrf_token"]

    updated = owner.patch(
        "/api/v1/me",
        json={"username": "new_owner", "display_name": "公开显示名"},
    )
    assert updated.status_code == 200
    assert updated.json()["username"] == "new_owner"
    assert updated.json()["display_name"] == "公开显示名"

    invalid = owner.patch(
        "/api/v1/me",
        json={"username": "中文名", "display_name": "公开显示名"},
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    assert invalid.json()["request_id"]


def test_username_is_unique_and_sign_out_all_revokes_sessions(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    learner, _ = register(app_module, "learner@example.test", "Learner")
    refresh_csrf(owner)
    refresh_csrf(learner)

    taken = learner.patch(
        "/api/v1/me",
        json={"username": "mpw", "display_name": "Learner"},
    )
    assert taken.status_code == 409
    assert taken.json()["error"]["code"] == "username_taken"

    revoked = learner.post("/api/v1/me/sign-out-all")
    assert revoked.status_code == 200
    assert revoked.json() == {"ok": True}
    assert learner.get("/api/auth/status").json()["authenticated"] is False


def test_role_hierarchy_last_owner_and_audit_log(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, owner_user = register(app_module, "owner@example.test", "Owner")
    learner, learner_user = register(app_module, "learner@example.test", "Learner")
    refresh_csrf(owner)
    refresh_csrf(learner)

    changed = update_user(owner, learner_user["id"], role="reviewer")
    assert changed["role"] == "reviewer"

    forbidden = learner.patch(
        f"/api/v1/admin/users/{owner_user['id']}",
        json={"role": "learner", "status": "active", "reason": "越权测试"},
    )
    assert forbidden.status_code == 403

    last_owner = owner.patch(
        f"/api/v1/admin/users/{owner_user['id']}",
        json={"role": "admin", "status": "active", "reason": "不应成功"},
    )
    assert last_owner.status_code == 409
    assert last_owner.json()["error"]["code"] == "last_owner_protected"

    audit = owner.get("/api/v1/admin/audit")
    assert audit.status_code == 200
    assert any(
        item["action"] == "user.role_or_status_changed"
        and item["target_id"] == learner_user["id"]
        and item["reason"] == "测试权限调整"
        for item in audit.json()["items"]
    )


def test_admin_user_list_exposes_metadata_not_private_learning_content(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    learner, learner_user = register(app_module, "learner@example.test", "Learner")
    refresh_csrf(owner)
    refresh_csrf(learner)
    material = create_material(learner, "PRIVATE-SECRET-TITLE")

    users = owner.get("/api/v1/admin/users")
    assert users.status_code == 200
    target = next(item for item in users.json()["items"] if item["id"] == learner_user["id"])
    assert target["private_material_count"] == 1
    serialized = json.dumps(target, ensure_ascii=False)
    assert "PRIVATE-SECRET-TITLE" not in serialized
    assert "地域社会との共生が重要だ" not in serialized

    detail = owner.get(f"/api/v1/admin/users/{learner_user['id']}")
    assert detail.status_code == 200
    assert detail.json()["id"] == learner_user["id"]
    assert "PRIVATE-SECRET-TITLE" not in json.dumps(detail.json(), ensure_ascii=False)

    private = owner.get(f"/api/materials/{material['id']}/practice-state")
    assert private.status_code in {403, 404}


def test_anonymous_public_library_only_returns_published_content(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    public_material = create_material(owner, "公开材料")
    private_material = create_material(owner, "私人材料")
    submitted = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": public_material["id"]},
    ).json()
    assert owner.post(
        f"/api/v1/admin/submissions/{submitted['id']}/decision",
        json={"decision": "approved", "reason": "fixture approval"},
    ).status_code == 200
    published = owner.post(
        f"/api/v1/admin/content/materials/{public_material['id']}/publish",
        json={"reason": "fixture publication"},
    )
    assert published.status_code == 200

    anonymous = TestClient(app_module.app)
    listing = anonymous.get("/api/v1/public/materials")
    assert listing.status_code == 200
    listed_items = listing.json()["items"]
    assert len(listed_items) == 1
    assert listed_items[0]["id"] != public_material["id"]
    assert listed_items[0]["title"] == public_material["title"]
    assert "revision" not in listed_items[0]
    assert "text" not in listed_items[0]
    detail = anonymous.get(f"/api/v1/public/materials/{public_material['id']}")
    assert detail.status_code == 200
    assert detail.json()["id"] == listed_items[0]["id"]
    assert detail.json()["revision"]["text"] == "地域社会との共生が重要だ。"
    hidden = anonymous.get(f"/api/v1/public/materials/{private_material['id']}")
    assert hidden.status_code == 404


def test_editing_private_origin_does_not_mutate_frozen_public_snapshot(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    material = create_material(owner, "Published material")
    approve_and_publish(owner, "material", material["id"])

    changed = owner.post(
        f"/api/materials/{material['id']}/revisions",
        json={"text": "Changed after publication", "reason": "correction"},
    )
    assert changed.status_code == 200
    assert changed.json()["visibility"] == "private"
    assert changed.json()["status"] == "draft"

    anonymous = TestClient(app_module.app)
    public_detail = anonymous.get(f"/api/v1/public/materials/{material['id']}")
    assert public_detail.status_code == 200
    assert public_detail.json()["revision"]["text"] == "地域社会との共生が重要だ。"
    republished = owner.post(
        f"/api/v1/admin/content/materials/{material['id']}/publish",
        json={"reason": "keep approved frozen snapshot public"},
    )
    assert republished.status_code == 200


def test_editing_published_reference_forces_unpublish_and_reverification(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    created = owner.post(
        "/api/materials",
        json={
            "title": "Published reference fixture",
            "text": "source paragraph",
            "reference_text": "reference paragraph",
            "language_pair": "ja-zh",
        },
    )
    assert created.status_code == 200
    material = created.json()
    reference = owner.get(f"/api/materials/{material['id']}/references").json()[
        "references"
    ][0]
    approve_and_publish(owner, "material", material["id"])
    approve_and_publish(owner, "reference", reference["id"])

    changed = owner.put(
        f"/api/references/{reference['id']}",
        json={
            "text": "changed reference paragraph",
            "source_label": "edited reference",
            "reason": "correction",
        },
    )
    assert changed.status_code == 200
    assert changed.json()["visibility"] == "private"
    assert changed.json()["status"] == "draft"
    assert changed.json()["verification_status"] == "unverified"

    anonymous = TestClient(app_module.app)
    detail = anonymous.get(f"/api/v1/public/materials/{material['id']}")
    assert detail.status_code == 200
    assert detail.json()["references"] == []


def test_submission_review_uses_snapshot_and_records_decision(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    contributor, contributor_user = register(
        app_module, "contributor@example.test", "Contributor"
    )
    reviewer, reviewer_user = register(
        app_module, "reviewer@example.test", "Reviewer"
    )
    refresh_csrf(owner)
    refresh_csrf(contributor)
    refresh_csrf(reviewer)
    update_user(owner, contributor_user["id"], role="contributor")
    update_user(owner, reviewer_user["id"], role="reviewer")

    material = create_material(contributor, "待审核投稿")
    submitted = contributor.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    )
    assert submitted.status_code == 200
    submission = submitted.json()
    assert submission["status"] == "pending"

    queue = reviewer.get("/api/v1/admin/submissions?status=pending")
    assert queue.status_code == 200
    queued = next(item for item in queue.json()["items"] if item["id"] == submission["id"])
    assert queued["snapshot"]["title"] == "待审核投稿"
    assert queued["snapshot"]["text"] == "地域社会との共生が重要だ。"

    decision = reviewer.post(
        f"/api/v1/admin/submissions/{submission['id']}/decision",
        json={"decision": "approved", "reason": "来源与内容已核验"},
    )
    assert decision.status_code == 200
    assert decision.json()["status"] == "approved"
    assert decision.json()["reviewer_id"] == reviewer_user["id"]


def test_translation_approval_ignores_evaluation_metadata_and_legacy_snapshot(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    material = create_material(owner, "Translation snapshot fixture")
    translation = owner.post(
        "/api/translations",
        json={
            "title": "Saved translation",
            "text": "translated text",
            "material_id": material["id"],
            "revision_id": material["current_revision_id"],
            "category": "general",
            "tags": ["tag"],
            "source_label": "practice",
            "answer_mode": "full",
            "segment_translations": [],
            "reason": "fixture",
        },
    )
    assert translation.status_code == 200, translation.text
    translation_id = translation.json()["id"]
    submitted = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "translation", "resource_id": translation_id},
    )
    assert submitted.status_code == 200, submitted.text
    submission_id = submitted.json()["id"]

    # This mirrors snapshots written before the canonical field set was added.
    connection = app_module.connect()
    legacy_snapshot = json.loads(
        connection.execute(
            "SELECT snapshot_json FROM submissions WHERE id = ?", (submission_id,)
        ).fetchone()[0]
    )
    legacy_snapshot.update(
        {
            "attempt_id": "attempt-after-submit",
            "status": "draft",
            "visibility": "private",
            "updated_at": "a-later-update",
        }
    )
    connection.execute(
        "UPDATE submissions SET snapshot_json = ? WHERE id = ?",
        (json.dumps(legacy_snapshot), submission_id),
    )
    connection.execute(
        """INSERT INTO attempts
        (id, material_id, revision_id, owner_id, text, duration_seconds,
         created_at, answer_mode, segment_translations_json)
        VALUES (?, ?, ?, ?, ?, 0, ?, 'full', '[]')""",
        (
            "attempt-after-submit",
            material["id"],
            material["current_revision_id"],
            app_module.DEFAULT_OWNER_ID,
            "translated text",
            app_module.now(),
        ),
    )
    connection.execute(
        "UPDATE translation_records SET attempt_id = ?, updated_at = ? WHERE id = ?",
        ("attempt-after-submit", "a-later-update", translation_id),
    )
    connection.commit()
    connection.close()

    decision = owner.post(
        f"/api/v1/admin/submissions/{submission_id}/decision",
        json={"decision": "approved", "reason": "fixture approval"},
    )
    assert decision.status_code == 200, decision.text
    listed = next(
        item
        for item in owner.get("/api/v1/admin/content").json()["translations"]
        if item["resource_id"] == translation_id
    )
    assert listed["approved_submission"] is True
    assert listed["approved_snapshot_current"] is True

    published = owner.post(
        f"/api/v1/admin/content/translations/{listed['id']}/publish",
        json={"reason": "fixture publication"},
    )
    assert published.status_code == 200, published.text


def test_newer_withdrawn_translation_submission_supersedes_old_approval(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    material = create_material(owner, "Submission ordering fixture")
    translation = owner.post(
        "/api/translations",
        json={
            "title": "Saved translation",
            "text": "translated text",
            "material_id": material["id"],
            "revision_id": material["current_revision_id"],
            "source_label": "practice",
        },
    ).json()

    first = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "translation", "resource_id": translation["id"]},
    ).json()
    assert owner.post(
        f"/api/v1/admin/submissions/{first['id']}/decision",
        json={"decision": "approved", "reason": "first approval"},
    ).status_code == 200
    before_resubmission = next(
        item
        for item in owner.get("/api/v1/admin/content").json()["translations"]
        if item["resource_id"] == translation["id"]
    )
    assert before_resubmission["approved_snapshot_current"] is True

    second = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "translation", "resource_id": translation["id"]},
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] != first["id"]
    withdrawn = owner.post(
        f"/api/v1/submissions/{second.json()['id']}/withdraw",
        json={"reason": "withdraw newer submission"},
    )
    assert withdrawn.status_code == 200, withdrawn.text

    assert not any(
        item["resource_id"] == translation["id"]
        for item in owner.get("/api/v1/admin/content").json()["translations"]
    )
    denied = owner.post(
        f"/api/v1/admin/content/translations/{translation['id']}/publish",
        json={"reason": "must require a current submission"},
    )
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "approved_submission_required"


def test_publication_uses_frozen_snapshot_after_private_resource_changes(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    reviewer, reviewer_user = register(
        app_module, "reviewer@example.test", "Reviewer"
    )
    refresh_csrf(owner)
    refresh_csrf(reviewer)
    update_user(owner, reviewer_user["id"], role="reviewer")
    material = create_material(owner, "快照一致性")
    submitted = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    ).json()
    assert reviewer.post(
        f"/api/v1/admin/submissions/{submitted['id']}/decision",
        json={"decision": "approved", "reason": "原快照合格"},
    ).status_code == 200
    changed = owner.post(
        f"/api/materials/{material['id']}/revisions",
        json={"text": "审核后被改动的正文。", "reason": "测试快照漂移"},
    )
    assert changed.status_code == 200
    content = reviewer.get("/api/v1/admin/content").json()["items"]
    listed = next(item for item in content if item["resource_id"] == material["id"])
    assert listed["approved_submission"] is True
    assert listed["approved_snapshot_current"] is True

    published = reviewer.post(
        f"/api/v1/admin/content/materials/{material['id']}/publish",
        json={"reason": "发布已审核的冻结快照"},
    )
    assert published.status_code == 200
    anonymous = TestClient(app_module.app)
    detail = anonymous.get(f"/api/v1/public/materials/{material['id']}")
    assert detail.status_code == 200
    assert detail.json()["revision"]["text"] == "地域社会との共生が重要だ。"


def test_publication_locks_resource_before_validating_approved_snapshot(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    material = create_material(owner, "Atomic publication")
    submitted = owner.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    ).json()
    assert owner.post(
        f"/api/v1/admin/submissions/{submitted['id']}/decision",
        json={"decision": "approved", "reason": "snapshot approved"},
    ).status_code == 200

    original_guard = app_module.require_approved_current_snapshot

    def verify_write_is_already_locked(connection, resource_type, resource_id):
        concurrent = app_module.connect()
        concurrent.execute("PRAGMA busy_timeout = 0")
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                concurrent.execute(
                    "UPDATE materials SET title = 'racing edit' WHERE id = ?",
                    (resource_id,),
                )
        finally:
            concurrent.close()
        return original_guard(connection, resource_type, resource_id)

    monkeypatch.setattr(
        app_module,
        "require_approved_current_snapshot",
        verify_write_is_already_locked,
    )
    published = owner.post(
        f"/api/v1/admin/content/materials/{material['id']}/publish",
        json={"reason": "atomic publication"},
    )
    assert published.status_code == 200
    assert published.json()["visibility"] == "public"


def test_contributor_can_list_and_withdraw_own_pending_submission(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    contributor, contributor_user = register(
        app_module, "contributor@example.test", "Contributor"
    )
    reviewer, reviewer_user = register(
        app_module, "reviewer@example.test", "Reviewer"
    )
    refresh_csrf(owner)
    refresh_csrf(contributor)
    refresh_csrf(reviewer)
    update_user(owner, contributor_user["id"], role="contributor")
    update_user(owner, reviewer_user["id"], role="reviewer")
    material = create_material(contributor, "准备撤回的投稿")
    submitted = contributor.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    ).json()

    mine = contributor.get("/api/v1/submissions/mine")
    assert mine.status_code == 200
    assert [item["id"] for item in mine.json()["items"]] == [submitted["id"]]
    assert mine.json()["items"][0]["snapshot"]["title"] == "准备撤回的投稿"

    denied = reviewer.post(
        f"/api/v1/submissions/{submitted['id']}/withdraw",
        json={"reason": "不属于审核员"},
    )
    assert denied.status_code == 404
    withdrawn = contributor.post(
        f"/api/v1/submissions/{submitted['id']}/withdraw",
        json={"reason": "准备修订后重新投稿"},
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["status"] == "withdrawn"
    audit = owner.get("/api/v1/admin/audit").json()["items"]
    assert any(
        item["action"] == "submission.withdrawn"
        and item["target_id"] == submitted["id"]
        for item in audit
    )


def test_my_submissions_are_paginated_for_account_progress(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    submitted_ids = []
    for index in range(5):
        material = create_material(owner, f"分页投稿 {index}")
        submitted = owner.post(
            "/api/v1/submissions",
            json={"resource_type": "material", "resource_id": material["id"]},
        )
        assert submitted.status_code == 200, submitted.text
        submitted_ids.append(submitted.json()["id"])

    page_two = owner.get("/api/v1/submissions/mine?page=2&page_size=2")
    assert page_two.status_code == 200, page_two.text
    payload = page_two.json()
    assert payload["total"] == 5
    assert payload["page"] == 2
    assert payload["page_size"] == 2
    assert payload["total_pages"] == 3
    assert [item["id"] for item in payload["items"]] == list(reversed(submitted_ids))[2:4]


def test_admin_can_retry_failed_task_and_dashboard_counts_it(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, result_json, error,
         created_at, updated_at, attempt_count, max_attempts)
        VALUES ('task-failed', ?, 'pdf_reprocess', 'failed', '{}', NULL,
                'OCR failed', ?, ?, 3, 3)""",
        (app_module.DEFAULT_OWNER_ID, created, created),
    )
    connection.commit()
    connection.close()

    retried = owner.post(
        "/api/v1/admin/jobs/task-failed/retry",
        json={"reason": "修复 OCR 环境后重试"},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "queued"
    assert retried.json()["attempt_count"] == 0

    from backend.catti_api.tasks import claim_next_task, fail_task

    connection = app_module.connect()
    claimed = claim_next_task(connection, "admin-retry-worker")
    assert claimed["id"] == "task-failed"
    assert claimed["attempt_count"] == 1
    requeued = fail_task(
        connection,
        "task-failed",
        "admin-retry-worker",
        claimed["lease_token"],
        "retry verification",
        retry_delay_seconds=0,
    )
    connection.close()
    assert requeued["status"] == "queued"

    audit = owner.get("/api/v1/admin/audit").json()["items"]
    retried_audit = next(item for item in audit if item["action"] == "job.retried")
    assert retried_audit["reason"] == "修复 OCR 环境后重试"

    jobs = owner.get("/api/v1/admin/jobs")
    listed = next(item for item in jobs.json()["items"] if item["id"] == "task-failed")
    assert "payload_json" not in listed
    assert "result_json" not in listed

    dashboard = owner.get("/api/v1/admin/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["jobs"]["queued"] == 1


def test_admin_retry_does_not_overwrite_task_claimed_after_status_read(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO processing_tasks
        (id, owner_id, kind, status, payload_json, error, created_at, updated_at,
         attempt_count, max_attempts)
        VALUES ('retry-race-task', ?, 'evaluation', 'failed', '{}', 'failed',
                ?, ?, 3, 3)""",
        (app_module.DEFAULT_OWNER_ID, created, created),
    )
    connection.commit()
    connection.close()

    real_connect = app_module.connect
    raced = False

    class RacingConnection:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, query, values=()):
            nonlocal raced
            if not raced and query.lstrip().startswith(
                "UPDATE processing_tasks SET status = 'queued'"
            ):
                raced = True
                claimed = real_connect()
                claimed.execute(
                    """UPDATE processing_tasks SET status = 'running',
                    locked_by = 'worker-race', lease_token = 'new-token'
                    WHERE id = 'retry-race-task'"""
                )
                claimed.commit()
                claimed.close()
            return self.inner.execute(query, values)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    monkeypatch.setattr(
        app_module, "connect", lambda: RacingConnection(real_connect())
    )
    response = owner.post(
        "/api/v1/admin/jobs/retry-race-task/retry",
        json={"reason": "retry race"},
    )

    assert response.status_code == 409
    connection = real_connect()
    task = dict(
        connection.execute(
            "SELECT * FROM processing_tasks WHERE id = 'retry-race-task'"
        ).fetchone()
    )
    connection.close()
    assert task["status"] == "running"
    assert task["locked_by"] == "worker-race"
    assert task["lease_token"] == "new-token"


def test_csrf_is_required_for_authenticated_mutations(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    refresh_csrf(owner)
    token = owner.headers.pop("X-CSRF-Token")
    denied = owner.patch(
        "/api/v1/me",
        json={"username": "owner", "display_name": "Owner"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "csrf_failed"
    owner.headers["X-CSRF-Token"] = token


def test_account_can_list_sessions_revoke_one_and_change_local_password(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    first, _ = register(app_module, "owner@example.test", "Owner")
    second = TestClient(app_module.app)
    login = second.post(
        "/api/auth/login",
        json={"email": "owner@example.test", "password": "test-password-123"},
    )
    assert login.status_code == 200
    second.headers["X-CSRF-Token"] = login.json()["csrf_token"]

    sessions = first.get("/api/v1/me/sessions")
    assert sessions.status_code == 200
    assert len(sessions.json()["items"]) == 2
    other = next(item for item in sessions.json()["items"] if not item["current"])
    revoked = first.delete(f"/api/v1/me/sessions/{other['id']}")
    assert revoked.status_code == 200
    assert second.get("/api/v1/session").json()["authenticated"] is False

    changed = first.post(
        "/api/v1/me/password",
        json={
            "current_password": "test-password-123",
            "new_password": "new-test-password-456",
        },
    )
    assert changed.status_code == 200
    replacement = TestClient(app_module.app).post(
        "/api/auth/login",
        json={"email": "owner@example.test", "password": "new-test-password-456"},
    )
    assert replacement.status_code == 200


def test_anki_exports_are_unique_persisted_and_downloadable_only_by_owner(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    app_module.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    learner, learner_user = register(app_module, "learner@example.test", "Learner")

    class FakeDeck:
        def __init__(self, *_args, **_kwargs):
            self.notes = []

        def add_note(self, note):
            self.notes.append(note)

    class FakePackage:
        def __init__(self, deck):
            self.deck = deck

        def write_to_file(self, filename):
            Path(filename).write_bytes(f"notes={len(self.deck.notes)}".encode())

    fake_genanki = SimpleNamespace(
        Model=lambda *_args, **_kwargs: object(),
        Deck=FakeDeck,
        Note=lambda **kwargs: kwargs,
        Package=FakePackage,
    )
    monkeypatch.setitem(sys.modules, "genanki", fake_genanki)

    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO terms
        (id, owner_id, japanese, chinese, status, created_at, term_type,
         tags_json, updated_at, archived)
        VALUES ('learner-term', ?, 'term', 'translation', 'learning', ?,
                'word', '[]', ?, 0)""",
        (learner_user["id"], created, created),
    )
    connection.commit()
    connection.close()

    first = learner.post("/api/anki/export", json={"term_ids": ["learner-term"]})
    second = learner.post("/api/anki/export", json={"term_ids": ["learner-term"]})
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["filename"] != second.json()["filename"]
    assert len(first.json()["filename"]) >= 32

    connection = app_module.connect()
    export_record = connection.execute(
        "SELECT owner_id, stored_path FROM anki_exports WHERE filename = ?",
        (first.json()["filename"],),
    ).fetchone()
    connection.close()
    assert export_record[0] == learner_user["id"]
    assert export_record[1]

    assert owner.get(first.json()["download_url"]).status_code == 404
    download = learner.get(first.json()["download_url"])
    assert download.status_code == 200
    assert download.content == b"notes=1"


def test_anki_export_rejects_oversized_id_lists(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "owner@example.test", "Owner")
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO terms
        (id, owner_id, japanese, chinese, status, created_at, term_type,
         tags_json, updated_at, archived)
        VALUES ('limit-term', ?, 'term', 'translation', 'learning', ?,
                'word', '[]', ?, 0)""",
        (user["id"], created, created),
    )
    connection.commit()
    connection.close()

    too_many = ["limit-term"] * 501
    assert client.post("/api/anki/export", json={"term_ids": too_many}).status_code == 422
    too_many = ["review-item"] * 501
    assert (
        client.post(
            "/api/anki/export",
            json={"term_ids": ["limit-term"], "review_item_ids": too_many},
        ).status_code
        == 422
    )


def test_anki_export_database_failure_rolls_back_closes_and_deletes_object(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    client, user = register(app_module, "owner@example.test", "Owner")

    class FakeDeck:
        def __init__(self, *_args, **_kwargs):
            self.notes = []

        def add_note(self, note):
            self.notes.append(note)

    class FakePackage:
        def __init__(self, deck):
            self.deck = deck

        def write_to_file(self, filename):
            Path(filename).write_bytes(b"anki-package")

    monkeypatch.setitem(
        sys.modules,
        "genanki",
        SimpleNamespace(
            Model=lambda *_args, **_kwargs: object(),
            Deck=FakeDeck,
            Note=lambda **kwargs: kwargs,
            Package=FakePackage,
        ),
    )
    connection = app_module.connect()
    created = app_module.now()
    connection.execute(
        """INSERT INTO terms
        (id, owner_id, japanese, chinese, status, created_at, term_type,
         tags_json, updated_at, archived)
        VALUES ('failing-export-term', ?, 'term', 'translation', 'learning', ?,
                'word', '[]', ?, 0)""",
        (user["id"], created, created),
    )
    connection.commit()
    connection.close()

    class TrackingStorage:
        def __init__(self):
            self.keys = []
            self.deleted = []
            self.closed = False

        def put(self, key, content, content_type):
            self.keys.append(key)
            return key

        def delete(self, key):
            self.deleted.append(key)

        def close(self):
            self.closed = True

    class FailingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.rolled_back = False
            self.closed = False

        def execute(self, query, values=()):
            if "INSERT INTO anki_exports" in query:
                raise sqlite3.IntegrityError("forced export metadata failure")
            return self.wrapped.execute(query, values)

        def rollback(self):
            self.rolled_back = True
            self.wrapped.rollback()

        def commit(self):
            self.wrapped.commit()

        def close(self):
            self.closed = True
            self.wrapped.close()

    storage = TrackingStorage()
    real_connect = app_module.connect
    wrapped_connections = []

    def connect_for_export():
        connection = FailingConnection(real_connect())
        wrapped_connections.append(connection)
        return connection

    monkeypatch.setattr(app_module, "storage_provider", lambda: storage)
    monkeypatch.setattr(app_module, "connect", connect_for_export)

    with pytest.raises(sqlite3.IntegrityError, match="forced export metadata failure"):
        client.post(
            "/api/anki/export", json={"term_ids": ["failing-export-term"]}
        )
    failed_connection = next(
        item for item in wrapped_connections if item.rolled_back
    )
    assert failed_connection.rolled_back is True
    assert failed_connection.closed is True
    assert storage.deleted == storage.keys
    assert storage.closed is True


def test_official_prompt_update_requires_reason_and_writes_immutable_audit(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    prompt = next(
        item
        for item in owner.get("/api/bootstrap").json()["prompts"]
        if item["scope"] == "official" and item["status"] == "current"
    )
    update = {
        "name": prompt["name"],
        "version": "security-v2",
        "body": prompt["body"] + "\nSecurity-reviewed official prompt update.",
        "purpose": prompt["purpose"],
        "language_pair": prompt["language_pair"],
        "is_default": True,
    }

    missing = owner.put(f"/api/prompts/{prompt['id']}", json=update)
    assert missing.status_code == 422
    blank = owner.put(
        f"/api/prompts/{prompt['id']}", json={**update, "reason": "   "}
    )
    assert blank.status_code == 422

    changed = owner.put(
        f"/api/prompts/{prompt['id']}",
        json={**update, "reason": "Reviewed security wording"},
    )
    assert changed.status_code == 200
    audit_items = owner.get("/api/v1/admin/audit").json()["items"]
    audit = next(
        item
        for item in audit_items
        if item["action"] == "prompt.official_updated"
        and item["target_id"] == changed.json()["id"]
    )
    assert audit["reason"] == "Reviewed security wording"

    assert owner.patch(
        f"/api/v1/admin/audit/{audit['id']}", json={"reason": "rewrite"}
    ).status_code == 405
    assert owner.delete(f"/api/v1/admin/audit/{audit['id']}").status_code == 405


def test_official_prompt_update_failure_rolls_back_and_closes_transaction(
    tmp_path, monkeypatch
):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    prompt = next(
        item
        for item in owner.get("/api/bootstrap").json()["prompts"]
        if item["scope"] == "official" and item["status"] == "current"
    )

    class TrackingConnection:
        def __init__(self, connection):
            self.connection = connection
            self.attempted_official_insert = False
            self.rolled_back = False
            self.closed = False

        def execute(self, query, values=()):
            if "INSERT INTO prompt_templates" in query and "'official'" in query:
                self.attempted_official_insert = True
                raise sqlite3.IntegrityError("forced official prompt insert failure")
            return self.connection.execute(query, values)

        def commit(self):
            self.connection.commit()

        def rollback(self):
            self.rolled_back = True
            self.connection.rollback()

        def close(self):
            self.closed = True
            self.connection.close()

    real_connect = app_module.connect
    connections = []

    def tracking_connect():
        connection = TrackingConnection(real_connect())
        connections.append(connection)
        return connection

    monkeypatch.setattr(app_module, "connect", tracking_connect)
    update = {
        "name": prompt["name"],
        "version": "transaction-failure",
        "body": prompt["body"] + "\nFailure injection.",
        "purpose": prompt["purpose"],
        "language_pair": prompt["language_pair"],
        "is_default": True,
        "reason": "Exercise rollback",
    }
    with pytest.raises(
        sqlite3.IntegrityError, match="forced official prompt insert failure"
    ):
        owner.put(f"/api/prompts/{prompt['id']}", json=update)

    failed = next(item for item in connections if item.attempted_official_insert)
    assert failed.rolled_back is True
    assert failed.closed is True
    connection = real_connect()
    original = connection.execute(
        "SELECT status FROM prompt_templates WHERE id = ?", (prompt["id"],)
    ).fetchone()
    connection.close()
    assert original[0] == "current"


def test_avatar_storage_closes_when_upload_raises(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")

    class FailingStorage:
        def __init__(self):
            self.closed = False

        def put(self, *_args):
            raise RuntimeError("forced avatar storage failure")

        def close(self):
            self.closed = True

    storage = FailingStorage()
    monkeypatch.setattr(app_module, "storage_provider", lambda: storage)

    with pytest.raises(RuntimeError, match="forced avatar storage failure"):
        owner.post(
            "/api/v1/me/avatar",
            files={"file": ("avatar.png", b"not-a-real-image", "image/png")},
        )
    assert storage.closed is True


def test_avatar_upload_uses_a_normal_ten_megabyte_limit(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    owner, _ = register(app_module, "owner@example.test", "Owner")
    assert app_module.AVATAR_MAX_UPLOAD_BYTES == 10 * 1024 * 1024
    monkeypatch.setattr(app_module, "AVATAR_MAX_UPLOAD_BYTES", 32)

    accepted = owner.post(
        "/api/v1/me/avatar",
        files={"file": ("avatar.webp", b"x" * 32, "image/webp")},
    )
    assert accepted.status_code == 200, accepted.text
    rejected = owner.post(
        "/api/v1/me/avatar",
        files={"file": ("avatar.webp", b"x" * 33, "image/webp")},
    )
    assert rejected.status_code == 422
    assert "10 MB" in rejected.json()["error"]["message"]


def test_local_runtime_enforces_case_insensitive_unique_email(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    register(app_module, "owner@example.test", "Owner")
    connection = app_module.connect()
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """INSERT INTO users
            (id, display_name, role, created_at, email, password_hash, is_active)
            VALUES ('duplicate-user', 'Duplicate', 'learner', 'now',
                    'OWNER@EXAMPLE.TEST', 'hash', 1)"""
        )
    connection.rollback()
    connection.close()


def test_submission_transition_is_compare_and_swap(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)
    connection = app_module.connect()
    connection.execute(
        """INSERT INTO submissions
        (id, owner_id, resource_type, resource_id, snapshot_json, status,
         reviewer_id, decision_reason, created_at, updated_at)
        VALUES ('submission-cas', ?, 'material', 'material-1', '{}', 'pending',
                NULL, NULL, 'now', 'now')""",
        (app_module.DEFAULT_OWNER_ID,),
    )
    assert app_module.transition_pending_submission(
        connection,
        "submission-cas",
        status="approved",
        reviewer_id=app_module.DEFAULT_OWNER_ID,
        reason="first",
        updated_at="later",
    )
    assert not app_module.transition_pending_submission(
        connection,
        "submission-cas",
        status="rejected",
        reviewer_id=app_module.DEFAULT_OWNER_ID,
        reason="second",
        updated_at="latest",
    )
    connection.close()


def test_owner_role_update_lock_is_database_specific(tmp_path, monkeypatch):
    app_module = configure_app(tmp_path, monkeypatch)

    class RecordingConnection:
        def __init__(self, dialect):
            self.dialect = dialect
            self.queries = []

        def execute(self, query, values=()):
            self.queries.append((query, values))

    sqlite_connection = RecordingConnection("sqlite")
    app_module.lock_user_role_updates(sqlite_connection)
    assert sqlite_connection.queries == [("BEGIN IMMEDIATE", ())]

    postgres_connection = RecordingConnection("postgresql")
    app_module.lock_user_role_updates(postgres_connection)
    assert postgres_connection.queries == [
        ("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE", ())
    ]
