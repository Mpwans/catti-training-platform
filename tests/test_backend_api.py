import asyncio
import importlib
import json
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def make_client(tmp_path, monkeypatch):
    # Most API behavior tests exercise the direct response contract. Background
    # queue execution has dedicated coverage in the cloud architecture suite.
    monkeypatch.setenv("CATTI_TASK_MODE", "inline")
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "catti-test.db")
    monkeypatch.setattr(app_module, "ASSET_DIR", tmp_path / "assets")
    monkeypatch.setattr(app_module, "EXPORT_DIR", tmp_path / "exports")
    app_module.initialize()
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={"email": "owner@example.test", "password": "test-password-123", "display_name": "Test Owner"},
    )
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client


def create_material(client):
    response = client.post(
        "/api/materials",
        json={"title": "测试材料", "text": "第一段。\n\n第二段。", "topic": "测试", "difficulty": "二级", "catti_type": "日译中"},
    )
    assert response.status_code == 200
    return response.json()


def register_learner(app_module):
    client = TestClient(app_module.app)
    response = client.post(
        "/api/auth/register",
        json={
            "email": "learner@example.test",
            "password": "test-password-456",
            "display_name": "Test Learner",
        },
    )
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "learner"
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return client


def test_material_language_pair_is_persisted(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    response = client.post(
        "/api/materials",
        json={
            "title": "中译日材料",
            "text": "大学生也需要家长会吗？",
            "topic": "教育",
            "difficulty": "二级",
            "catti_type": "中译日",
            "language_pair": "zh-ja",
        },
    )
    assert response.status_code == 200
    material = response.json()
    assert material["language_pair"] == "zh-ja"
    assert material["catti_type"] == "中译日"


def test_smart_text_import_preview_is_reviewable_before_persisting(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    original_text = """
    原文标题：学びを支える道具

    来源：练习用转载文本

    デジタル技術は人々の学び方を変えつつあり、使い手には判断力が求められる。

    数字技术正在改变人们的学习方式，使用者也需要具备判断力。

    便利な道具ほど、目的を意識して使わなければ学習の質を高めることはできない。

    工具越便利，越要明确使用目的，才能真正提高学习质量。
    """
    before = client.get("/api/bootstrap").json()["materials"]

    preview = client.post(
        "/api/materials/import-text/preview",
        json={"text": original_text, "mode": "smart", "language_pair": "ja-zh"},
    )

    assert preview.status_code == 200
    result = preview.json()
    assert result["mode"] == "smart"
    assert result["language_pair"] == "ja-zh"
    assert result["detected_title"] == "学びを支える道具"
    assert len(result["pairs"]) == 2
    assert result["pairs"][0]["source_text"].startswith("デジタル技術")
    assert result["pairs"][0]["reference_text"].startswith("数字技术")
    assert client.get("/api/bootstrap").json()["materials"] == before

    confirmed = client.post(
        "/api/materials/import-text",
        json={
            "title": "学びを支える道具",
            "topic": "教育",
            "difficulty": "二级",
            "catti_type": "日译中",
            "language_pair": "ja-zh",
            "recognition_mode": "smart",
            "reference_label": result["reference_label"],
            "pairs": result["pairs"],
        },
    )

    assert confirmed.status_code == 200
    material = confirmed.json()
    assert material["current_text"].startswith("デジタル技術")
    assert "数字技术" not in material["current_text"]
    assert len(material["segments"]) == 2
    references = client.get(f"/api/materials/{material['id']}/references")
    assert references.status_code == 200
    assert references.json()["references"][0]["text"].startswith("数字技术")


def test_ai_text_import_preview_returns_editable_suggestions(monkeypatch):
    app_module = importlib.import_module("backend.app")
    provider = {
        "id": "provider-test",
        "label": "测试模型",
        "provider_type": "openai_compatible",
        "model": "test-model",
        "base_url": "https://example.test/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    async def fake_completion(*_args, **_kwargs):
        return json.dumps(
            {
                "detected_title": "AI 识别标题",
                "language_pair": "ja-zh",
                "pairs": [
                    {
                        "source_text": "これは確認用の本文です。",
                        "reference_text": "这是用于确认的参考译文。",
                        "included": True,
                    },
                ],
                "warnings": ["请核对术语和段落。"],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(app_module, "get_api_key", lambda _provider: "test-key")
    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    preview = asyncio.run(
        app_module.ai_text_import_preview(
            provider,
            app_module.TextImportPreviewInput(
                text="AI 识别标题\n\nこれは確認用の本文です。\n\n这是用于确认的参考译文。",
                mode="ai",
                language_pair="ja-zh",
            ),
        )
    )

    assert preview["mode"] == "ai"
    assert preview["detected_title"] == "AI 识别标题"
    assert preview["language_pair"] == "ja-zh"
    assert preview["pairs"][0]["source_text"] == "これは確認用の本文です。"
    assert preview["pairs"][0]["reference_text"] == "这是用于确认的参考译文。"
    assert preview["warnings"][0].startswith("AI 仅提供双语段落配对建议")


def _evaluation_json_payload():
    return {
        "total_score": 84,
        "dimensions": {
            "accuracy": 84,
            "completeness": 85,
            "expression": 83,
            "style": 84,
            "terminology": 82,
        },
        "issues": [],
        "strengths": ["表达清晰"],
        "summary": "评阅完成",
    }


def test_gpt5_compatible_chat_request_omits_temperature_and_includes_json(monkeypatch):
    app_module = importlib.import_module("backend.app")
    requests = []

    class FakeResponse:
        is_error = False
        status_code = 200
        reason_phrase = "OK"
        text = ""

        @staticmethod
        def json():
            return {
                "choices": [
                    {
                        "message": {"content": json.dumps(_evaluation_json_payload())},
                        "finish_reason": "stop",
                    }
                ]
            }

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, *, headers, json):
            requests.append({"url": url, "headers": headers, "payload": json})
            return FakeResponse()

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeAsyncClient)
    provider = {
        "provider_type": "openai_compatible",
        "model": "gpt-5-codex",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.raw_chat_completion(
            provider,
            "relay-key",
            [
                {"role": "system", "content": "只输出 JSON。"},
                {"role": "user", "content": "请评阅这篇译文。"},
            ],
            json_mode=True,
        )
    )

    assert json.loads(result)["total_score"] == 84
    assert len(requests) == 1
    payload = requests[0]["payload"]
    assert "temperature" not in payload
    assert payload["max_completion_tokens"] == 3000
    assert "max_tokens" not in payload
    assert payload["response_format"] == {"type": "json_object"}
    assert "json" in payload["messages"][-1]["content"]


def test_auto_api_style_uses_chat_completions_for_openai_relay():
    app_module = importlib.import_module("backend.app")

    assert app_module.resolved_provider_api_style(
        {
            "provider_type": "openai",
            "model": "gpt-5-relay",
            "base_url": "https://relay.example/v1",
            "api_style": "auto",
        }
    ) == "chat_completions"
    assert app_module.resolved_provider_api_style(
        {
            "provider_type": "openai",
            "model": "gpt-5",
            "base_url": "https://api.openai.com/v1",
            "api_style": "auto",
        }
    ) == "responses"


def test_provider_base_accepts_a_pasted_completion_endpoint():
    app_module = importlib.import_module("backend.app")

    assert app_module.normalized_provider_base(
        "openai_compatible",
        "https://relay.example/api/v1/chat/completions/",
    ) == "https://relay.example/api/v1"
    assert app_module.normalized_provider_base(
        "openai_compatible",
        "https://relay.example/openai/v1/responses",
    ) == "https://relay.example/openai/v1"
    assert app_module.versioned_api_root_candidate(
        {"provider_type": "openai_compatible", "base_url": "https://relay.example"}
    ) == "https://relay.example/v1"
    assert app_module.versioned_api_root_candidate(
        {"provider_type": "deepseek", "base_url": "https://api.deepseek.com"}
    ) is None


def test_upstream_error_detail_extracts_json_and_hides_html():
    app_module = importlib.import_module("backend.app")

    class JsonResponse:
        headers = {"content-type": "application/json"}
        text = '{"error":{"message":"model unavailable","code":"upstream_busy"}}'
        reason_phrase = "Bad Gateway"

        @staticmethod
        def json():
            return {"error": {"message": "model unavailable", "code": "upstream_busy"}}

    class HtmlResponse:
        headers = {"content-type": "text/html; charset=UTF-8"}
        text = "<!DOCTYPE html><html><head><title>relay.example | 524: A timeout occurred</title></head><body>internal proxy markup</body></html>"
        reason_phrase = "Timeout"

        @staticmethod
        def json():
            raise ValueError("not json")

    assert app_module.upstream_error_detail(JsonResponse()) == "model unavailable（upstream_busy）"
    html_detail = app_module.upstream_error_detail(HtmlResponse())
    assert html_detail == "上游网关返回 HTML 错误页（relay.example | 524: A timeout occurred）"
    assert "DOCTYPE" not in html_detail
    assert "internal proxy markup" not in html_detail


def test_raw_completion_turns_html_524_into_safe_typed_error(monkeypatch):
    app_module = importlib.import_module("backend.app")

    class FakeResponse:
        is_error = True
        status_code = 524
        reason_phrase = "A Timeout Occurred"
        headers = {"content-type": "text/html"}
        text = "<!DOCTYPE html><html><head><title>524: A timeout occurred</title></head><body>proxy internals</body></html>"

        @staticmethod
        def json():
            raise ValueError("not json")

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeAsyncClient)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-model",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    with pytest.raises(app_module.ProviderHTTPError) as raised:
        asyncio.run(app_module.raw_chat_completion(provider, "relay-key", []))

    assert raised.value.status_code == 524
    readable = app_module.readable_model_error(raised.value, 20)
    assert readable.startswith("中转站等待上游模型超时（HTTP 524）")
    assert "DOCTYPE" not in readable
    assert "proxy internals" not in readable


def test_raw_completion_rejects_successful_html_proxy_page(monkeypatch):
    app_module = importlib.import_module("backend.app")

    class FakeResponse:
        is_error = False
        status_code = 200
        reason_phrase = "OK"
        headers = {"content-type": "text/html"}
        text = "<html><head><title>Sign in</title></head><body>relay login</body></html>"

        @staticmethod
        def json():
            raise ValueError("not json")

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(app_module.httpx, "AsyncClient", FakeAsyncClient)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-model",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    with pytest.raises(ValueError, match="HTML 页面而不是模型 JSON") as raised:
        asyncio.run(app_module.raw_chat_completion(provider, "relay-key", []))
    assert "relay login" not in str(raised.value)


def test_deepseek_named_compatible_payload_disables_thinking():
    app_module = importlib.import_module("backend.app")

    payload = app_module.chat_completion_payload(
        {
            "provider_type": "openai_compatible",
            "model": "deepseek-v4-pro",
            "thinking_mode": "disabled",
            "reasoning_effort": "standard",
        },
        [{"role": "user", "content": "请返回 JSON。"}],
        max_tokens=512,
        json_mode=True,
    )

    assert payload["thinking"] == {"type": "disabled"}
    assert payload["response_format"] == {"type": "json_object"}


def test_portable_json_completion_retries_without_unsupported_thinking(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        attempts.append(provider.copy())
        if not provider.get("_omit_thinking"):
            raise ValueError("HTTP 400：unknown field thinking")
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "deepseek-v4-pro",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "auto",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert len(attempts) == 2
    assert attempts[1]["_omit_thinking"] is True


def test_portable_json_completion_falls_back_when_relay_rejects_response_format(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        attempts.append({"provider": provider.copy(), "json_mode": kwargs["json_mode"]})
        if kwargs["json_mode"]:
            raise ValueError("HTTP 400：response_format is not supported")
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-model",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert [attempt["json_mode"] for attempt in attempts] == [True, False]


def test_portable_json_completion_retries_gateway_timeout_with_compact_relay_request(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        attempts.append(
            {
                "max_tokens": kwargs["max_tokens"],
                "json_mode": kwargs["json_mode"],
                "legacy_max_tokens": bool(provider.get("_use_legacy_max_tokens")),
            }
        )
        if len(attempts) == 1:
            raise ValueError("HTTP 504：Gateway Timeout")
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "gpt-5-codex",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert attempts == [
        {"max_tokens": 3000, "json_mode": True, "legacy_max_tokens": False},
        {"max_tokens": 2048, "json_mode": False, "legacy_max_tokens": True},
    ]
    assert app_module.relay_structured_output_budget(
        {"provider_type": "openai", "base_url": "https://api.openai.com/v1"},
        8192,
    ) == 8192
    fallback_payload = app_module.chat_completion_payload(
        {**provider, "_use_legacy_max_tokens": True},
        [{"role": "user", "content": "Return one json object."}],
        max_tokens=2048,
        json_mode=False,
    )
    assert fallback_payload["max_tokens"] == 2048
    assert "max_completion_tokens" not in fallback_payload
    assert "response_format" not in fallback_payload


def test_portable_json_completion_retries_without_temperature_for_generic_relay(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        attempts.append({"provider": provider.copy(), "json_mode": kwargs["json_mode"]})
        if not provider.get("_omit_temperature"):
            raise ValueError("temperature=0.2 is unsupported; only temperature=1 is supported")
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-gpt-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert len(attempts) == 2
    assert attempts[0]["provider"].get("_omit_temperature") is None
    assert attempts[1]["provider"]["_omit_temperature"] is True


def test_portable_text_completion_lets_connection_test_adapt_temperature(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        attempts.append(provider.copy())
        if not provider.get("_omit_temperature"):
            raise ValueError("temperature is unsupported by this gateway")
        return "OK"

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-gpt-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.portable_text_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "只回复 OK"}],
        )
    )

    assert result == "OK"
    assert len(attempts) == 2
    assert attempts[1]["_omit_temperature"] is True


def test_portable_json_completion_falls_back_from_responses_to_chat_completions(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        attempts.append(app_module.resolved_provider_api_style(provider))
        if app_module.resolved_provider_api_style(provider) == "responses":
            raise ValueError("Responses API HTTP 404：endpoint not found")
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai",
        "model": "gpt-relay-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "responses",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert attempts == ["responses", "chat_completions"]


def test_portable_json_completion_falls_back_from_responses_html_524(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        attempts.append(app_module.resolved_provider_api_style(provider))
        if app_module.resolved_provider_api_style(provider) == "responses":
            raise app_module.ProviderHTTPError(
                "Responses API",
                524,
                "上游网关返回 HTML 错误页（524: A timeout occurred）",
                content_type="text/html",
            )
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai",
        "model": "gpt-relay-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "responses",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert attempts == ["responses", "responses", "chat_completions"]


def test_portable_json_completion_retries_responses_after_remote_disconnect(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        attempts.append(
            {
                "api_style": app_module.resolved_provider_api_style(provider),
                "json_mode": kwargs["json_mode"],
                "max_tokens": kwargs["max_tokens"],
                "omit_reasoning": bool(provider.get("_omit_reasoning_effort")),
            }
        )
        if len(attempts) == 1:
            raise app_module.httpx.RemoteProtocolError(
                "Server disconnected without sending a response."
            )
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "gpt-5-relay-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "max",
        "api_style": "responses",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "Return one json object."}],
        )
    )

    assert result["total_score"] == 84
    assert attempts == [
        {
            "api_style": "responses",
            "json_mode": True,
            "max_tokens": 3000,
            "omit_reasoning": False,
        },
        {
            "api_style": "responses",
            "json_mode": False,
            "max_tokens": 2048,
            "omit_reasoning": True,
        },
    ]


def test_portable_json_completion_tries_versioned_root_before_chat_fallback(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        base_url = app_module.provider_request_base_url(provider)
        attempts.append(
            {
                "api_style": app_module.resolved_provider_api_style(provider),
                "base_url": base_url,
                "json_mode": kwargs["json_mode"],
            }
        )
        if base_url == "https://relay.example":
            raise app_module.httpx.RemoteProtocolError(
                "Server disconnected without sending a response."
            )
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "gpt-5-relay-alias",
        "base_url": "https://relay.example",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "max",
        "api_style": "responses",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "Return one json object."}],
        )
    )

    assert result["total_score"] == 84
    assert attempts == [
        {"api_style": "responses", "base_url": "https://relay.example", "json_mode": True},
        {"api_style": "responses", "base_url": "https://relay.example", "json_mode": False},
        {"api_style": "responses", "base_url": "https://relay.example/v1", "json_mode": False},
    ]


def test_portable_text_completion_tries_versioned_root_for_html_dashboard(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        base_url = app_module.provider_request_base_url(provider)
        attempts.append(base_url)
        if base_url == "https://relay.example":
            raise ValueError("Chat Completions API returned an HTML dashboard page")
        return "OK"

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai_compatible",
        "model": "relay-model",
        "base_url": "https://relay.example",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    assert asyncio.run(
        app_module.portable_text_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "Return OK"}],
        )
    ) == "OK"
    assert attempts == ["https://relay.example", "https://relay.example/v1"]


def test_responses_payload_can_remove_optional_relay_incompatible_fields():
    app_module = importlib.import_module("backend.app")

    payload = app_module.responses_completion_payload(
        {
            "model": "gpt-5-relay-alias",
            "reasoning_effort": "max",
            "_omit_reasoning_effort": True,
            "_use_legacy_responses_max_tokens": True,
            "_omit_responses_store": True,
        },
        [{"role": "user", "content": "Return one json object."}],
        max_tokens=512,
        json_mode=False,
    )

    assert payload["max_tokens"] == 512
    assert "max_output_tokens" not in payload
    assert "reasoning" not in payload
    assert "store" not in payload
    assert "text" not in payload


def test_portable_text_completion_falls_back_from_responses_gateway_timeout(monkeypatch):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **_kwargs):
        attempts.append(app_module.resolved_provider_api_style(provider))
        if app_module.resolved_provider_api_style(provider) == "responses":
            raise ValueError("Responses API HTTP 504：Gateway Timeout")
        return "OK"

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "openai",
        "model": "gpt-relay-alias",
        "base_url": "https://relay.example/v1",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "responses",
    }

    result = asyncio.run(
        app_module.portable_text_completion(
            provider,
            "relay-key",
            [{"role": "user", "content": "只回复 OK"}],
        )
    )

    assert result == "OK"
    assert attempts == ["responses", "chat_completions"]


def test_portable_json_completion_retries_reasoning_exhaustion_when_thinking_is_disabled(
    monkeypatch,
):
    app_module = importlib.import_module("backend.app")
    attempts = []

    async def fake_completion(provider, _api_key, _messages, **kwargs):
        attempts.append({"provider": provider.copy(), "max_tokens": kwargs["max_tokens"]})
        if len(attempts) == 1:
            raise ValueError(
                "模型未返回可用文本（finish_reason=length，响应包含字段：role, content, reasoning_content）"
            )
        return json.dumps(_evaluation_json_payload())

    monkeypatch.setattr(app_module, "raw_chat_completion", fake_completion)
    provider = {
        "provider_type": "deepseek",
        "model": "deepseek-reasoner",
        "base_url": "https://api.deepseek.com",
        "timeout_seconds": 20,
        "thinking_mode": "disabled",
        "reasoning_effort": "standard",
        "api_style": "chat_completions",
    }

    result = asyncio.run(
        app_module.portable_json_completion(
            provider,
            "deepseek-key",
            [{"role": "user", "content": "请评阅。"}],
        )
    )

    assert result["total_score"] == 84
    assert [attempt["max_tokens"] for attempt in attempts] == [8192, 16384]
    assert attempts[1]["provider"]["thinking_mode"] == "disabled"
    assert attempts[1]["provider"]["_omit_reasoning_effort"] is True


def test_cloud_inline_task_mode_uses_embedded_durable_worker():
    app_module = importlib.import_module("backend.app")

    assert app_module.resolved_task_mode(
        "inline",
        database_url="postgresql://example.test/catti",
        enable_embedded_worker=True,
    ) == "embedded"
    assert app_module.resolved_task_mode(
        "inline",
        database_url="postgresql://example.test/catti",
        enable_embedded_worker=False,
    ) == "inline"
    assert app_module.resolved_task_mode(
        "worker",
        database_url="postgresql://example.test/catti",
        enable_embedded_worker=True,
    ) == "worker"


def test_language_direction_inference_only_reclassifies_clear_chinese_text():
    app_module = importlib.import_module("backend.app")
    assert app_module.infer_language_pair("数字技术正在改变人们的学习方式，使用者需要保持判断力。") == "zh-ja"
    assert app_module.infer_language_pair("デジタル技術は人々の学び方を変えつつある。") == "ja-zh"


def test_normalized_model_result_keeps_all_structured_feedback():
    app_module = importlib.import_module("backend.app")
    normalized = app_module.normalize_result({
        "total_score": 80,
        "dimensions": {
            "accuracy": 80,
            "completeness": 80,
            "expression": 80,
            "style": 80,
            "terminology": 80,
        },
        "issues": [
            {
                "severity": "minor",
                "category": "自然度",
                "reason": f"问题 {index + 1}",
            }
            for index in range(7)
        ],
        "strengths": [f"优点 {index + 1}" for index in range(8)],
        "summary": "完整总结",
    })

    assert len(normalized["issues"]) == 7
    assert len(normalized["strengths"]) == 8


def test_normalized_model_result_coerces_scalar_and_alias_strengths():
    app_module = importlib.import_module("backend.app")
    payload = {
        "total_score": 80,
        "dimensions": {
            "accuracy": 80,
            "completeness": 80,
            "expression": 80,
            "style": 80,
            "terminology": 80,
        },
        "issues": [],
        "summary": "完整总结",
    }

    scalar = app_module.normalize_result(
        {**payload, "strengths": "整体翻译流畅，对原文信息把握准确。"}
    )
    alias = app_module.normalize_result(
        {
            **payload,
            "strengths": [],
            "positives": {"items": ["信息完整", {"content": "表达自然"}]},
        }
    )
    fragmented = app_module.normalize_result(
        {**payload, "strengths": list("整体翻译流畅")}
    )

    assert scalar["strengths"] == ["整体翻译流畅，对原文信息把握准确。"]
    assert alias["strengths"] == ["信息完整", "表达自然"]
    assert fragmented["strengths"] == ["整体翻译流畅"]


def test_deepseek_reason_recovers_exact_source_and_target_quotes():
    app_module = importlib.import_module("backend.app")
    source = "清洁机器人领跑全品类，出口额达140亿元。"
    target = "清掃ロボットの輸出額は140億元で、最も高い輸出台数を記録しました。"
    issues = [{
        "severity": "minor",
        "category": "自然度",
        "source_quote": "",
        "target_quote": "",
        "reason": "原文‘领跑全品类’指出口额领先，但译文‘最も高い輸出台数を記録’误写为台数最高。",
        "suggestion": "改为輸出額が最も多い。",
        "confidence": 0.9,
    }]

    recovered = app_module.enrich_issue_locations(issues, source, target)

    assert recovered[0]["source_quote"] == "领跑全品类"
    assert recovered[0]["target_quote"] == "最も高い輸出台数を記録"
    assert recovered[0]["location_status"] == "located"
    assert source[recovered[0]["source_start"]:recovered[0]["source_end"]] == "领跑全品类"
    assert target[recovered[0]["target_start"]:recovered[0]["target_end"]] == "最も高い輸出台数を記録"


def test_review_body_always_requires_locatable_issue_quotes():
    app_module = importlib.import_module("backend.app")

    body = app_module.build_review_body(
        "zh-ja",
        "用户自定义评阅提示词",
        "中文原文",
        "日本語訳",
        "",
    )

    assert "【不可省略的定位字段约束】" in body
    assert '"source_quote"' in body
    assert '"target_quote"' in body
    assert "必须能在本次原文和考生译文中逐字找到" in body


def test_aggregate_treats_overlapping_model_quotes_as_consensus():
    app_module = importlib.import_module("backend.app")
    dimensions = {"accuracy": 80, "completeness": 85, "expression": 82, "style": 84, "terminology": 81}
    deepseek_issue = {
        "severity": "minor", "category": "准确性",
        "source_quote": "领跑全品类", "target_quote": "最も高い輸出台数を記録",
        "source_start": 5, "source_end": 11, "target_start": 20, "target_end": 32,
        "reason": "DeepSeek 认为比较维度错误。", "suggestion": "改为輸出額が最も多い。",
    }
    liary_issue = {
        "severity": "major", "category": "准确性",
        "source_quote": "清洁机器人领跑全品类", "target_quote": "出口額140億元で、最も高い輸出台数を記録しました",
        "source_start": 0, "source_end": 11, "target_start": 8, "target_end": 36,
        "reason": "LIARY 认为译文擅自具体化为台数最高。", "suggestion": "保留出口额维度。",
    }
    results = [
        {"status": "completed", "provider_label": "Deepseek", "total_score": 84, "dimensions_json": json.dumps(dimensions), "issues_json": json.dumps([deepseek_issue], ensure_ascii=False)},
        {"status": "completed", "provider_label": "LIARY", "total_score": 82, "dimensions_json": json.dumps(dimensions), "issues_json": json.dumps([liary_issue], ensure_ascii=False)},
    ]

    report = app_module.aggregate_results(results)

    assert len(report["consensus"]) == 1
    assert report["consensus"][0]["providers"] == ["Deepseek", "LIARY"]
    evidence = report["consensus"][0]["issue"]["provider_evidence"]
    assert [item["provider"] for item in evidence] == ["Deepseek", "LIARY"]
    assert evidence[0]["issue"]["reason"] == "DeepSeek 认为比较维度错误。"
    assert evidence[1]["issue"]["reason"] == "LIARY 认为译文擅自具体化为台数最高。"


def test_aggregate_does_not_merge_different_categories_that_overlap_only_one_side():
    app_module = importlib.import_module("backend.app")
    dimensions = {"accuracy": 80, "completeness": 85, "expression": 82, "style": 84, "terminology": 81}
    results = [
        {"status": "completed", "provider_label": "Deepseek", "total_score": 84, "dimensions_json": json.dumps(dimensions), "issues_json": json.dumps([{
            "severity": "minor", "category": "专名", "source_quote": "鈴木馨祐", "target_quote": "铃木圭介",
            "source_start": 42, "source_end": 46, "target_start": 46, "target_end": 50,
        }], ensure_ascii=False)},
        {"status": "completed", "provider_label": "LIARY", "total_score": 82, "dimensions_json": json.dumps(dimensions), "issues_json": json.dumps([{
            "severity": "minor", "category": "自然度", "source_quote": "報告書に目を通すと", "target_quote": "一份总结了法务大臣铃木圭介发布的报告",
            "source_start": 81, "source_end": 90, "target_start": 37, "target_end": 70,
        }], ensure_ascii=False)},
    ]

    report = app_module.aggregate_results(results)

    assert report["consensus"] == []
    assert len(report["disagreements"]) == 2


def test_published_material_is_read_only_and_user_work_is_private(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    admin = make_client(tmp_path, monkeypatch)
    material = admin.post(
        "/api/materials",
        json={
            "title": "公共练习",
            "text": "地域社会との共生が重要だ。",
            "catti_type": "日译中",
            "language_pair": "ja-zh",
            "reference_text": "与当地社会共生非常重要。",
        },
    ).json()
    material_submission = admin.post(
        "/api/v1/submissions",
        json={"resource_type": "material", "resource_id": material["id"]},
    ).json()
    admin.post(
        f"/api/v1/admin/submissions/{material_submission['id']}/decision",
        json={"decision": "approved", "reason": "fixture review"},
    )
    published = admin.post(
        f"/api/v1/admin/content/materials/{material['id']}/publish",
        json={"reason": "fixture publication"},
    )
    assert published.status_code == 200

    learner = register_learner(app_module)
    bootstrap = learner.get("/api/bootstrap")
    assert bootstrap.status_code == 200
    public_material = next(
        item
        for item in bootstrap.json()["materials"]
        if item["title"] == material["title"] and item["id"] != material["id"]
    )
    assert public_material["is_owner"] is False
    assert public_material["can_edit"] is False
    assert public_material["references"] == []

    reference_id = material["references"][0]["id"]
    reference_submission = admin.post(
        "/api/v1/submissions",
        json={"resource_type": "reference", "resource_id": reference_id},
    ).json()
    admin.post(
        f"/api/v1/admin/submissions/{reference_submission['id']}/decision",
        json={"decision": "approved", "reason": "reference verified"},
    )
    published_reference = admin.post(
        f"/api/v1/admin/content/references/{reference_id}/publish",
        json={"reason": "publish verified reference"},
    )
    assert published_reference.status_code == 200
    reference_material = next(
        item
        for item in learner.get("/api/bootstrap").json()["materials"]
        if item.get("public_content_id") == published_reference.json()["id"]
    )
    learner_references = learner.get(
        f"/api/materials/{reference_material['id']}/references"
    )
    assert learner_references.status_code == 200
    assert len(learner_references.json()["references"]) == 1
    assert learner_references.json()["references"][0]["text"] == "与当地社会共生非常重要。"

    state = learner.get(f"/api/materials/{public_material['id']}/practice-state")
    assert state.status_code == 200
    saved = learner.put(
        f"/api/materials/{public_material['id']}/practice-draft",
        json={
            "answer_mode": "full",
            "text": "与当地社会共生很重要。",
            "segment_translations": [],
            "provider_ids": [],
            "context_key": "material",
            "save_sequence": 1,
        },
    )
    assert saved.status_code == 200
    forbidden = learner.put(
        f"/api/materials/{public_material['id']}",
        json={
            "title": "不应被修改",
            "topic": "未分类",
            "difficulty": "二级",
            "catti_type": "日译中",
            "language_pair": "ja-zh",
        },
    )
    assert forbidden.status_code in {403, 404}

    admin_state = admin.get(f"/api/materials/{material['id']}/practice-state").json()
    assert admin_state["draft"] is None


def test_term_issue_payload_round_trips_and_can_be_unlinked(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    issue = {
        "severity": "major",
        "category": "准确性",
        "source_quote": "第一段",
        "target_quote": "第一段译文",
        "reason": "测试原因",
        "suggestion": "测试建议",
        "confidence": 0.9,
    }
    created = client.post(
        "/api/terms",
        json={
            "japanese": "第一段",
            "chinese": "第一段译文",
            "material_id": material["id"],
            "issue_json": issue,
        },
    )
    assert created.status_code == 200

    term = next(
        item for item in client.get("/api/bootstrap").json()["terms"]
        if item["id"] == created.json()["id"]
    )
    assert term["issue_json"] == issue

    updated = client.put(
        f"/api/terms/{term['id']}",
        json={
            "japanese": term["japanese"],
            "chinese": term["chinese"],
            "category": term["category"],
            "note": term["note"],
            "material_id": None,
            "segment_quote": term["segment_quote"],
            "attempt_id": None,
            "issue_json": term["issue_json"],
            "term_type": term["term_type"],
            "tags": [],
            "status": term["status"],
        },
    )
    assert updated.status_code == 200
    assert updated.json()["material_id"] is None
    assert updated.json()["attempt_id"] is None


def test_official_prompts_cover_both_directions_and_history_is_admin_only(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    admin = make_client(tmp_path, monkeypatch)
    admin_prompts = admin.get("/api/bootstrap").json()["prompts"]
    current_reviews = {
        item["language_pair"]: item
        for item in admin_prompts
        if item["scope"] == "official"
        and item["purpose"] == "review"
        and item["status"] == "current"
    }
    assert set(current_reviews) == {"ja-zh", "zh-ja"}

    old_prompt = current_reviews["zh-ja"]
    updated = admin.put(
        f"/api/prompts/{old_prompt['id']}",
        json={
            "name": old_prompt["name"],
            "version": "v1.1",
            "body": old_prompt["body"] + "\n管理员校订版本。",
            "purpose": "review",
            "language_pair": "zh-ja",
            "is_default": True,
            "reason": "校订中译日官方评阅提示词",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["id"] != old_prompt["id"]
    assert updated.json()["status"] == "current"
    assert updated.json()["supersedes_id"] == old_prompt["id"]

    learner = register_learner(app_module)
    learner_prompts = learner.get("/api/bootstrap").json()["prompts"]
    learner_ids = {item["id"] for item in learner_prompts}
    assert updated.json()["id"] in learner_ids
    assert old_prompt["id"] not in learner_ids
    assert all(
        item["status"] == "current"
        for item in learner_prompts
        if item["scope"] == "official"
    )


def test_learner_can_override_and_restore_the_official_prompt_default(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    make_client(tmp_path, monkeypatch)
    learner = register_learner(app_module)
    official = next(
        item
        for item in learner.get("/api/bootstrap").json()["prompts"]
        if item["scope"] == "official"
        and item["status"] == "current"
        and item["purpose"] == "reference_translation"
        and item["language_pair"] == "zh-ja"
    )
    custom = learner.post(f"/api/prompts/{official['id']}/copy").json()

    selected = learner.post(f"/api/prompts/{custom['id']}/default")
    assert selected.status_code == 200
    prompts = learner.get("/api/bootstrap").json()["prompts"]
    assert next(item for item in prompts if item["id"] == custom["id"])["is_default"] == 1

    restored = learner.post(f"/api/prompts/{official['id']}/default")
    assert restored.status_code == 200
    prompts = learner.get("/api/bootstrap").json()["prompts"]
    assert next(item for item in prompts if item["id"] == custom["id"])["is_default"] == 0


def test_model_prompt_labels_follow_translation_direction():
    app_module = importlib.import_module("backend.app")
    body = app_module.build_review_body(
        "zh-ja", "评阅要求", "大学生也需要家长会吗？", "大学生にも保護者会が必要だろうか。", ""
    )
    assert "【中文原文】" in body
    assert "【日语考生译文】" in body
    assert "【日文原文】" not in body

    reference_body = app_module.build_reference_body(
        "ja-zh", "参考译文要求", "共生が重要だ。", ""
    )
    assert "【日文原文】" in reference_body
    assert "【中文原文】" not in reference_body


def test_model_json_parser_accepts_fenced_json_and_rejects_missing_object():
    app_module = importlib.import_module("backend.app")
    assert app_module.parse_model_json("```json\n{\"translation\": \"自然な訳文\"}\n```")["translation"] == "自然な訳文"
    try:
        app_module.parse_model_json("模型没有给出结构化结果")
    except ValueError as error:
        assert "JSON" in str(error)
    else:
        raise AssertionError("missing JSON object should be rejected")


def test_reasoning_exhaustion_is_detected_for_deepseek_retry():
    app_module = importlib.import_module("backend.app")
    error = ValueError(
        "模型未返回可用文本（finish_reason=length，响应包含字段：role, content, reasoning_content）"
    )
    assert app_module.is_reasoning_exhaustion(error) is True


def test_retrying_one_model_keeps_other_successful_results(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    connection = app_module.connect()
    created_at = app_module.now()
    for provider_id, label, provider_type, model, base_url in [
        ("provider-ds", "Deepseek", "deepseek", "deepseek-v4-flash", "https://api.deepseek.com"),
        ("provider-liary", "LIARY", "openai_compatible", "gpt-test", "https://example.test/v1"),
    ]:
        connection.execute(
            """INSERT INTO provider_profiles
            (id, owner_id, label, provider_type, model, base_url, encrypted_key,
             key_present, is_demo, enabled, timeout_seconds, thinking_mode,
             reasoning_effort, api_style, created_at, secret_ref, connection_status)
            VALUES (?, 'owner-local', ?, ?, ?, ?, NULL, 1, 0, 1, 120,
                    'disabled', 'standard', 'auto', ?, NULL, 'verified')""",
            (provider_id, label, provider_type, model, base_url, created_at),
        )
    connection.commit()
    connection.close()

    liary_succeeds = False
    calls = []

    async def fake_call_provider(provider, *_args):
        calls.append(provider["id"])
        if provider["id"] == "provider-liary" and not liary_succeeds:
            return {"error": "请求超时"}
        score = 86 if provider["id"] == "provider-ds" else 82
        return {
            "total_score": score,
            "dimensions": {
                "accuracy": score,
                "completeness": score,
                "expression": score,
                "style": score,
                "terminology": score,
            },
            "issues": [],
            "strengths": ["测试优点"],
            "summary": f"{provider['label']} 完成评阅",
        }

    monkeypatch.setattr(app_module, "call_provider", fake_call_provider)
    payload = {
        "material_id": material["id"],
        "text": "第一段译文。\n\n第二段译文。",
        "duration_seconds": 30,
        "provider_ids": ["provider-ds", "provider-liary"],
        "answer_mode": "full",
        "segment_translations": [],
    }
    first = client.post("/api/evaluations", json=payload)
    assert first.status_code == 200
    first_payload = first.json()
    assert {
        item["provider_id"]: item["status"] for item in first_payload["results"]
    } == {"provider-ds": "completed", "provider-liary": "failed"}

    liary_succeeds = True
    second = client.post(
        "/api/evaluations",
        json={
            **payload,
            "provider_ids": ["provider-liary"],
            "base_run_id": first_payload["run"]["id"],
        },
    )
    assert second.status_code == 200
    second_payload = second.json()
    assert second_payload["run"]["attempt_id"] == first_payload["run"]["attempt_id"]
    assert second_payload["run"]["carried_provider_ids"] == ["provider-ds"]
    assert {
        item["provider_id"]: item["status"] for item in second_payload["results"]
    } == {"provider-ds": "completed", "provider-liary": "completed"}
    assert calls.count("provider-ds") == 1
    assert calls.count("provider-liary") == 2

    restored = client.get(
        f"/api/materials/{material['id']}/practice-state"
    ).json()
    assert restored["evaluation"]["run"]["id"] == second_payload["run"]["id"]
    assert len(restored["evaluation"]["results"]) == 2

    changed = client.post(
        "/api/evaluations",
        json={
            **payload,
            "text": "已经修改过的译文，不能沿用旧评分。",
            "provider_ids": ["provider-liary"],
            "base_run_id": second_payload["run"]["id"],
        },
    )
    assert changed.status_code == 200
    changed_payload = changed.json()
    assert changed_payload["run"]["attempt_id"] != second_payload["run"]["attempt_id"]
    assert changed_payload["run"]["carried_provider_ids"] == []
    assert changed_payload["run"]["carry_status"] == "snapshot_changed"
    assert [item["provider_id"] for item in changed_payload["results"]] == [
        "provider-liary"
    ]


def test_incremental_review_recovers_compatible_success_from_legacy_split_runs(
    tmp_path, monkeypatch
):
    app_module = importlib.import_module("backend.app")
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    connection = app_module.connect()
    created_at = app_module.now()
    for provider_id, label in [
        ("provider-ds", "Deepseek"),
        ("provider-liary", "LIARY"),
    ]:
        connection.execute(
            """INSERT INTO provider_profiles
            (id, owner_id, label, provider_type, model, base_url, encrypted_key,
             key_present, is_demo, enabled, timeout_seconds, thinking_mode,
             reasoning_effort, api_style, created_at, secret_ref, connection_status)
            VALUES (?, 'owner-local', ?, 'openai_compatible', 'test-model',
                    'https://example.test/v1', NULL, 1, 0, 1, 120,
                    'disabled', 'standard', 'auto', ?, NULL, 'verified')""",
            (provider_id, label, created_at),
        )
    connection.commit()
    connection.close()

    calls = []

    async def fake_call_provider(provider, *_args):
        calls.append(provider["id"])
        return {
            "total_score": 82,
            "dimensions": {
                "accuracy": 82,
                "completeness": 82,
                "expression": 82,
                "style": 82,
                "terminology": 82,
            },
            "issues": [],
            "strengths": ["测试优点"],
            "summary": f"{provider['label']} 完成评阅",
        }

    monkeypatch.setattr(app_module, "call_provider", fake_call_provider)
    payload = {
        "material_id": material["id"],
        "text": "同一份冻结译文。",
        "duration_seconds": 30,
        "answer_mode": "full",
        "segment_translations": [],
    }

    deepseek_run = client.post(
        "/api/evaluations",
        json={**payload, "provider_ids": ["provider-ds"]},
    ).json()
    liary_run = client.post(
        "/api/evaluations",
        json={**payload, "provider_ids": ["provider-liary"]},
    ).json()

    restored = client.get(
        f"/api/materials/{material['id']}/practice-state"
    ).json()
    assert restored["evaluation"]["run"]["id"] == liary_run["run"]["id"]
    assert {
        item["provider_id"] for item in restored["evaluation"]["results"]
    } == {"provider-ds", "provider-liary"}

    retried = client.post(
        "/api/evaluations",
        json={
            **payload,
            "provider_ids": ["provider-liary"],
            "base_run_id": liary_run["run"]["id"],
        },
    ).json()
    assert retried["run"]["attempt_id"] == liary_run["run"]["attempt_id"]
    assert retried["run"]["carried_provider_ids"] == ["provider-ds"]
    assert {
        item["provider_id"] for item in retried["results"]
    } == {"provider-ds", "provider-liary"}
    assert calls.count("provider-ds") == 1
    assert calls.count("provider-liary") == 2
    assert deepseek_run["run"]["id"] != liary_run["run"]["id"]


def test_failed_evaluation_does_not_hide_previous_success(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    connection = app_module.connect()
    attempt_id = "attempt_success"
    connection.execute(
        "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, 0, ?, 'full', '[]')",
        (
            attempt_id,
            material["id"],
            material["current_revision_id"],
            "owner-local",
            "成功译文",
            app_module.now(),
        ),
    )
    connection.execute(
        "INSERT INTO evaluation_runs (id, attempt_id, material_id, revision_id, preset_id, selected_provider_ids, status, snapshot_json, created_at, prompt_snapshot) VALUES ('run_success', ?, ?, ?, 'preset_catti_ja_zh_v2', '[]', 'completed', '{}', '2026-01-01T00:00:00+00:00', '')",
        (attempt_id, material["id"], material["current_revision_id"]),
    )
    connection.execute(
        "INSERT INTO model_results VALUES ('result_success', 'run_success', 'provider', '模型', 'model', 'completed', 88, '{\"accuracy\":88,\"completeness\":88,\"expression\":88,\"style\":88,\"terminology\":88}', '[]', '[]', '成功评阅', '2026-01-01T00:00:00+00:00')"
    )
    connection.execute(
        "INSERT INTO evaluation_runs (id, attempt_id, material_id, revision_id, preset_id, selected_provider_ids, status, snapshot_json, created_at, prompt_snapshot) VALUES ('run_failed', ?, ?, ?, 'preset_catti_ja_zh_v2', '[]', 'failed', '{}', '2026-01-02T00:00:00+00:00', '')",
        (attempt_id, material["id"], material["current_revision_id"]),
    )
    connection.commit()
    connection.close()

    state = client.get(f"/api/materials/{material['id']}/practice-state").json()
    assert state["evaluation"]["run"]["id"] == "run_success"
    assert state["latest_run"]["run"]["id"] == "run_failed"


def test_reference_translation_versions_archive_and_restore(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    material = client.post(
        "/api/materials",
        json={
            "title": "参考译文材料",
            "text": "共生が重要だ。",
            "language_pair": "ja-zh",
            "reference_text": "共生很重要。",
        },
    ).json()
    listing = client.get(f"/api/materials/{material['id']}/references")
    assert listing.status_code == 200
    reference = listing.json()["references"][0]
    assert reference["version"] == 1

    updated = client.put(
        f"/api/references/{reference['id']}",
        json={"text": "与当地社会共生非常重要。", "source_label": "人工修订"},
    )
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    assert updated.json()["text"] == "与当地社会共生非常重要。"

    archived = client.delete(f"/api/references/{reference['id']}")
    assert archived.status_code == 200
    assert client.get(f"/api/materials/{material['id']}/references").json()["references"] == []
    restored = client.post(f"/api/references/{reference['id']}/restore")
    assert restored.status_code == 200
    assert restored.json()["text"] == "与当地社会共生非常重要。"


def test_uploaded_material_keeps_selected_translation_direction(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    response = client.post(
        "/api/materials/upload",
        data={
            "title": "中文材料",
            "topic": "社会",
            "language_pair": "zh-ja",
            "catti_type": "中译日",
        },
        files={"file": ("sample.txt", "这是第一段。\n\n这是第二段。", "text/plain")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["language_pair"] == "zh-ja"
    assert response.json()["catti_type"] == "中译日"


def test_review_item_can_be_archived_restored_and_permanently_deleted(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    client = make_client(tmp_path, monkeypatch)
    connection = app_module.connect()
    connection.execute(
        """INSERT INTO review_items
        (id, owner_id, title, body, severity, category, status, next_review_at, created_at)
        VALUES ('review-trash', ?, '重复问题', '详情', 'major', '准确性', 'new', ?, ?)""",
        (app_module.DEFAULT_OWNER_ID, app_module.now(), app_module.now()),
    )
    connection.commit()
    connection.close()

    archived = client.delete("/api/review-items/review-trash")
    assert archived.status_code == 200
    trash = client.get("/api/trash").json()["items"]
    assert any(item["kind"] == "review" and item["id"] == "review-trash" for item in trash)
    assert client.post("/api/trash/review/review-trash/restore").status_code == 200
    assert client.delete("/api/review-items/review-trash").status_code == 200
    assert client.request("DELETE", "/api/trash/review/review-trash", json={}).status_code == 200


def test_archived_reference_is_listed_in_trash(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    material = client.post(
        "/api/materials",
        json={"title": "材料", "text": "原文", "reference_text": "参考译文"},
    ).json()
    reference = client.get(f"/api/materials/{material['id']}/references").json()["references"][0]
    assert client.delete(f"/api/references/{reference['id']}").status_code == 200
    trash = client.get("/api/trash").json()["items"]
    assert any(item["kind"] == "reference" and item["id"] == reference["id"] for item in trash)


def test_trash_payload_uses_one_query_and_preserves_kinds_order_and_ownership(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    make_client(tmp_path, monkeypatch)
    owner_id = app_module.DEFAULT_OWNER_ID
    connection = app_module.connect()
    connection.execute(
        """INSERT INTO materials
        (id, owner_id, title, difficulty, catti_type, language_pair, visibility, status, content_hash, created_at, updated_at)
        VALUES ('trash-material', ?, 'Material', 'L2', 'ja-zh', 'ja-zh', 'private', 'archived', 'hash', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO translation_records
        (id, owner_id, title, text, category, tags_json, visibility, status, archived, created_at, updated_at)
        VALUES ('trash-translation', ?, 'Translation', 'text', 'category', '[]', 'private', 'draft', 1, '2026-01-02T00:00:00+00:00', '2026-01-02T00:00:00+00:00')""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO terms
        (id, owner_id, japanese, chinese, status, next_review_at, created_at, updated_at, archived)
        VALUES ('trash-term', ?, 'Term', '词条', 'new', '2026-01-03T00:00:00+00:00', '2026-01-03T00:00:00+00:00', '2026-01-03T00:00:00+00:00', 1)""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO sources
        (id, owner_id, name, kind, trust_level, fetch_mode, rights_status, visibility, status, created_at)
        VALUES ('trash-source', ?, 'Source', 'website', 'high', 'manual', 'cleared', 'private', 'archived', '2026-01-05T00:00:00+00:00')""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO reference_translations
        (id, material_id, text, source_label, verification_status, created_at, owner_id, archived, updated_at)
        VALUES ('trash-reference', 'trash-material', 'reference text', 'Reference', 'verified', '2026-01-05T00:00:00+00:00', ?, 1, '2026-01-05T00:00:00+00:00')""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO review_items
        (id, owner_id, title, severity, status, next_review_at, created_at, archived, updated_at)
        VALUES ('trash-review', ?, 'Review', 'major', 'new', '2026-01-06T00:00:00+00:00', '2026-01-06T00:00:00+00:00', 1, '2026-01-06T00:00:00+00:00')""",
        (owner_id,),
    )
    connection.execute(
        """INSERT INTO translation_records
        (id, owner_id, title, text, category, tags_json, visibility, status, archived, created_at, updated_at)
        VALUES ('other-owner-translation', 'other-owner', 'Private', 'text', 'category', '[]', 'private', 'draft', 1, '2099-01-01T00:00:00+00:00', '2099-01-01T00:00:00+00:00')"""
    )
    connection.commit()

    class CountingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.queries = []

        def execute(self, query, values=()):
            self.queries.append(query)
            return self.wrapped.execute(query, values)

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

    counted_connection = CountingConnection(connection)
    owner_token = app_module.CURRENT_OWNER_ID.set(owner_id)
    try:
        items = app_module.trash_payload(counted_connection)
    finally:
        app_module.CURRENT_OWNER_ID.reset(owner_token)
        connection.close()

    assert len(counted_connection.queries) == 1
    assert counted_connection.queries[0].count("UNION ALL") == 5
    assert items == [
        {"id": "trash-review", "name": "Review", "trashed_at": "2026-01-06T00:00:00+00:00", "kind": "review"},
        {"id": "trash-source", "name": "Source", "trashed_at": "2026-01-05T00:00:00+00:00", "kind": "source"},
        {"id": "trash-reference", "name": "Reference", "trashed_at": "2026-01-05T00:00:00+00:00", "kind": "reference"},
        {"id": "trash-term", "name": "Term", "trashed_at": "2026-01-03T00:00:00+00:00", "kind": "term"},
        {"id": "trash-translation", "name": "Translation", "trashed_at": "2026-01-02T00:00:00+00:00", "kind": "translation"},
        {"id": "trash-material", "name": "Material", "trashed_at": "2026-01-01T00:00:00+00:00", "kind": "material"},
    ]


def test_blank_segment_draft_is_saved_and_stale_write_is_ignored(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    url = f"/api/materials/{material['id']}/practice-draft"
    payload = {
        "answer_mode": "segment",
        "text": "",
        "segment_translations": [{"segment_id": item["id"], "text": ""} for item in material["segments"]],
        "provider_ids": [],
        "duration_seconds": 0,
        "timer_seconds": 3590,
        "context_key": "material",
        "translation_record_id": None,
        "save_sequence": 2,
        "client_version": "pytest",
    }
    saved = client.put(url, json=payload)
    assert saved.status_code == 200
    stale = client.put(url, json={**payload, "text": "旧内容", "save_sequence": 1})
    assert stale.status_code == 200
    assert stale.json()["stale_ignored"] is True
    restored = client.get(f"/api/materials/{material['id']}/practice-state").json()
    assert restored["draft"]["text"] == ""
    assert restored["draft"]["save_sequence"] == 2


def test_translation_library_context_restores_its_own_text(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    material = create_material(client)
    translation = client.post(
        "/api/translations",
        json={
            "title": "我的译文",
            "text": "第一段译文。\n\n第二段译文。",
            "material_id": material["id"],
            "revision_id": material["current_revision_id"],
            "answer_mode": "segment",
            "segment_translations": [
                {"segment_id": material["segments"][0]["id"], "text": "第一段译文。"},
                {"segment_id": material["segments"][1]["id"], "text": "第二段译文。"},
            ],
        },
    )
    assert translation.status_code == 200
    state = client.get(
        f"/api/materials/{material['id']}/practice-state",
        params={"translation_id": translation.json()["id"]},
    )
    assert state.status_code == 200
    payload = state.json()
    assert payload["context_key"] == f"translation:{translation.json()['id']}"
    assert payload["draft"]["text"] == "第一段译文。\n\n第二段译文。"
    assert payload["draft"]["answer_mode"] == "segment"


def test_supplied_pdf_builds_title_plus_six_body_translation_units():
    app_module = importlib.import_module("backend.app")
    fixture = Path(r"D:\资料\瑞译\强化班\强化班作业原文\9-1 日本学生学习能力下降问题（作业原文）.pdf")
    if not fixture.exists():
        import pytest
        pytest.skip("local supplied PDF is not present")
    blocks, quality, mode = app_module.classify_blocks(fixture)
    body = [item for item in blocks if item["included"] and item["role"] == "body"]
    translation_units = [
        item
        for item in blocks
        if item["included"] and item["role"] in {"title", "body"}
    ]
    excluded = "\n".join(item["text"] for item in blocks if not item["included"])
    assert quality >= 0.8
    assert mode == "native_layout"
    assert len(body) == 6
    assert len(translation_units) == 7
    assert translation_units[0]["role"] == "title"
    assert "学力の低下" in translation_units[0]["text"]
    assert "微博" in excluded
    assert "601" in excluded
    assert all("微博" not in item["text"] for item in body)


def test_people_japanese_bilingual_page_extracts_aligned_source_and_reference():
    app_module = importlib.import_module("backend.app")
    html = """
    <html><body>
      <div class="content">ホーム 新着 経済 社会 政治</div>
      <div class="w1000 j-d2txt j-d2txt-fanyi clearfix">
        <p></p><p></p>
        <p>第一段中文原文，介绍义乌的生肖商品。</p>
        <p>第1段の日本語訳。義烏の干支商品を紹介する。</p>
        <p>第二段中文原文，说明消费需求变化。</p>
        <p>第2段の日本語訳。消費ニーズの変化を説明する。</p>
      </div>
    </body></html>
    """.encode("utf-8")

    result = app_module.extract_web_content(
        html,
        "https://j.people.com.cn/n3/2026/0708/c95961-20475486.html",
    )

    assert result["adapter"] == "people_japanese_bilingual"
    assert result["language_pair"] == "zh-ja"
    assert len(result["pairs"]) == 2
    assert result["pairs"][0]["source_text"].startswith("第一段中文原文")
    assert result["pairs"][0]["reference_text"].startswith("第1段の日本語訳")
    assert "ホーム" not in result["source_text"]
    assert result["reference_text"].count("日本語訳") == 2


def test_wechat_bilingual_page_extracts_article_pairs_and_ignores_surrounding_content():
    app_module = importlib.import_module("backend.app")
    html = """
    <html><body>
      <h1 id="activity-name">【天声人语】先駆者たち（20220803）</h1>
      <div id="js_content" class="rich_media_content">
        <p>感谢下面同学义务提供稿件</p>
        <p>▲原文和翻译内容不代表本公众号立场，仅供日语学习使用。</p>
        <p><span style="color: rgb(10, 10, 3)">黒人として先駆者となった者たちが、長く記憶にとどめられる。米国ではそんな例がいくつもある▼</span></p>
        <p><span style="color: rgb(0, 176, 80)">那些黑人先驱者们将被人们久久铭记。美国有许多这样的例子。</span></p>
        <p><span style="color: rgb(10, 10, 3)">差別と闘いながらチャンピオンになったボクサーや、女性数学者などもいる▼</span></p>
        <p><span style="color: rgb(0, 176, 80)">此外，还有与歧视斗争的拳击冠军和女性数学家等先驱者。</span></p>
        <p>1. 大リーグ</p>
        <p>美国职业棒球联盟</p>
        <p>今年日语考研用到天声人语素材的高校</p>
      </div>
    </body></html>
    """.encode("utf-8")

    result = app_module.extract_web_content(
        html,
        "https://mp.weixin.qq.com/s?__biz=test&mid=1&idx=1",
    )

    assert result["adapter"] == "wechat_bilingual"
    assert result["language_pair"] == "ja-zh"
    assert result["detected_title"] == "【天声人语】先駆者たち（20220803）"
    assert len(result["pairs"]) == 2
    assert result["pairs"][0]["source_text"].startswith("黒人として")
    assert result["pairs"][0]["reference_text"].startswith("那些黑人")
    assert "义务提供稿件" not in result["source_text"]
    assert "美国职业棒球联盟" not in result["reference_text"]


def test_wechat_fetch_uses_browser_request_headers_without_weakening_redirect_checks():
    app_module = importlib.import_module("backend.app")

    headers = app_module.remote_request_headers(
        "https://mp.weixin.qq.com/s?__biz=test&mid=1&idx=1"
    )

    assert "Mozilla/5.0" in headers["User-Agent"]
    assert "text/html" in headers["Accept"]
    assert headers["Accept-Language"].startswith("zh-CN")


def test_wechat_bilingual_page_extracts_nested_sections_and_line_break_pairs():
    app_module = importlib.import_module("backend.app")
    html = """
    <html><body>
      <h1 id="activity-name">【日中对译】学びを支える技術</h1>
      <div id="js_content" class="rich_media_content">
        <section><span>デジタル技術は人々の学び方を変えつつあり、使い手には判断力が求められる。</span></section>
        <section><span>数字技术正在改变人们的学习方式，使用者也需要具备判断能力。</span></section>
        <p><span>便利な道具ほど、目的を意識して使わなければ学習の質を高めることはできない。</span><br>
        <span>工具越便利，越需要带着明确目的使用，否则就无法真正提高学习质量。</span></p>
        <section><span>注：本文仅供日语学习使用，请勿用于商业用途。</span></section>
      </div>
    </body></html>
    """.encode("utf-8")

    result = app_module.extract_web_content(
        html,
        "https://mp.weixin.qq.com/s?__biz=test&mid=2&idx=1",
    )

    assert result["adapter"] == "wechat_bilingual"
    assert result["language_pair"] == "ja-zh"
    assert len(result["pairs"]) == 2
    assert result["pairs"][1]["source_text"].startswith("便利な道具ほど")
    assert result["pairs"][1]["reference_text"].startswith("工具越便利")
    assert "本文仅供" not in result["reference_text"]


def test_wechat_captcha_redirect_has_actionable_error_code():
    app_module = importlib.import_module("backend.app")

    error = app_module.remote_redirect_error(
        "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=test"
    )

    assert error.status_code == 422
    assert error.detail["code"] == "wechat_verification_required"
    assert "复制" in error.detail["message"]


def test_wechat_captured_text_preview_pairs_bilingual_body_without_refetch(
    tmp_path, monkeypatch
):
    client = make_client(tmp_path, monkeypatch)
    captured = """
    【天声人语】学びを支える道具

    デジタル技術は人々の学び方を変えつつあり、使い手には判断力が求められる。

    数字技术正在改变人们的学习方式，使用者也需要具备判断能力。

    便利な道具ほど、目的を意識して使わなければ学習の質を高めることはできない。

    工具越便利，越需要带着明确目的使用，否则就无法真正提高学习质量。

    注：本文仅供日语学习使用，请勿用于商业用途。
    """

    response = client.post(
        "/api/materials/import-url/preview",
        json={
            "title": "微信公众号复制正文测试",
            "url": "https://mp.weixin.qq.com/s?__biz=test&mid=3&idx=1",
            "captured_content": captured,
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["adapter"] == "wechat_captured_bilingual"
    assert result["language_pair"] == "ja-zh"
    assert len(result["pairs"]) == 2
    assert "本文仅供" not in result["reference_text"]


def test_wechat_capture_pairs_grouped_source_then_grouped_translation():
    app_module = importlib.import_module("backend.app")
    captured = """
    【日中对译】学びを支える道具

    デジタル技術は人々の学び方を変えつつあり、使い手には判断力が求められる。

    便利な道具ほど、目的を意識して使わなければ学習の質を高めることはできない。

    数字技术正在改变人们的学习方式，使用者也需要具备判断能力。

    工具越便利，越需要带着明确目的使用，否则就无法真正提高学习质量。
    """

    result = app_module.extract_wechat_captured_bilingual(captured)

    assert result is not None
    assert result["language_pair"] == "ja-zh"
    assert len(result["pairs"]) == 2
    assert result["pairs"][0]["reference_text"].startswith("数字技术")
    assert result["pairs"][1]["source_text"].startswith("便利な道具ほど")


def test_calibrated_wechat_capture_import_does_not_request_blocked_page(
    tmp_path, monkeypatch
):
    client = make_client(tmp_path, monkeypatch)
    app_module = importlib.import_module("backend.app")

    async def unexpected_fetch(*_args, **_kwargs):
        raise AssertionError("calibrated captured content must not be fetched again")

    monkeypatch.setattr(app_module, "fetch_remote_page", unexpected_fetch)
    response = client.post(
        "/api/materials/import-url",
        json={
            "title": "微信公众号人工校准导入",
            "url": "https://mp.weixin.qq.com/s?__biz=test&mid=4&idx=1",
            "adapter": "wechat_captured_bilingual",
            "language_pair": "ja-zh",
            "confirmed_pairs": [
                {
                    "id": "pair-1",
                    "source_text": "デジタル技術は学び方を変え、使い手には判断力が求められる。",
                    "reference_text": "数字技术改变了学习方式，也要求使用者具备判断能力。",
                    "source_language": "ja",
                    "target_language": "zh",
                    "included": True,
                }
            ],
        },
    )

    assert response.status_code == 200
    material = response.json()
    assert material["current_text"].startswith("デジタル技術")
    assert material["references"][0]["text"].startswith("数字技术")


def test_pinned_resolver_uses_only_prevalidated_addresses(monkeypatch):
    app_module = importlib.import_module("backend.app")
    resolver = app_module.PinnedResolver(
        "example.test",
        [(socket.AF_INET, "93.184.216.34")],
    )
    resolved = asyncio.run(resolver.resolve("example.test", 443))
    assert resolved == [
        {
            "hostname": "example.test",
            "host": "93.184.216.34",
            "port": 443,
            "family": socket.AF_INET,
            "proto": 0,
            "flags": 0,
        }
    ]


def test_remote_fetch_revalidates_dns_and_rejects_rebound_private_ip(monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(
        app_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
        ],
    )
    with pytest.raises(app_module.HTTPException) as error:
        asyncio.run(app_module.fetch_remote_page("https://example.test/article"))
    assert error.value.status_code == 422
    assert "内网" in str(error.value.detail)


def test_remote_resolution_rejects_non_global_cgnat_address(monkeypatch):
    app_module = importlib.import_module("backend.app")
    monkeypatch.setattr(
        app_module.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))
        ],
    )
    with pytest.raises(app_module.HTTPException) as error:
        app_module.resolve_public_addresses("example.test", 443)
    assert error.value.status_code == 422
    assert "内网" in str(error.value.detail)


def test_remote_fetch_applies_a_separate_dns_resolution_timeout(monkeypatch):
    app_module = importlib.import_module("backend.app")

    def slow_resolution(*_args):
        time.sleep(0.05)
        return [(socket.AF_INET, "93.184.216.34")]

    monkeypatch.setattr(app_module, "resolve_public_addresses", slow_resolution)
    monkeypatch.setattr(app_module, "DNS_RESOLUTION_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(app_module.HTTPException) as error:
        asyncio.run(app_module.fetch_remote_page("https://example.test/article"))
    assert error.value.status_code == 422
    assert "DNS" in str(error.value.detail)


def test_url_preview_then_confirmed_pairs_create_aligned_reference(tmp_path, monkeypatch):
    app_module = importlib.import_module("backend.app")
    html = """
    <html><body>
      <div class="content">ホーム 新着 経済 社会 政治</div>
      <div class="j-d2txt j-d2txt-fanyi">
        <p>第一段中文原文。</p><p>第1段の日本語訳。</p>
        <p>第二段中文原文。</p><p>第2段の日本語訳。</p>
      </div>
    </body></html>
    """.encode("utf-8")

    async def fake_fetch_remote_page(url):
        return html, "text/html; charset=utf-8"

    monkeypatch.setattr(app_module, "fetch_remote_page", fake_fetch_remote_page)
    client = make_client(tmp_path, monkeypatch)
    request_payload = {
        "title": "人民网中日对译测试",
        "url": "https://j.people.com.cn/n3/2026/0708/c95961-20475486.html",
        "topic": "经济",
        "language_pair": "ja-zh",
        "catti_type": "日译中",
    }
    preview = client.post("/api/materials/import-url/preview", json=request_payload)
    assert preview.status_code == 200
    assert preview.json()["language_pair"] == "zh-ja"
    assert len(preview.json()["pairs"]) == 2

    pairs = preview.json()["pairs"]
    pairs[0]["source_text"] = "人工校准后的第一段中文原文。"
    confirmed = client.post(
        "/api/materials/import-url",
        json={**request_payload, "language_pair": "zh-ja", "catti_type": "中译日", "confirmed_pairs": pairs},
    )
    assert confirmed.status_code == 200
    material = confirmed.json()
    assert material["language_pair"] == "zh-ja"
    assert len(material["segments"]) == 2
    assert material["segments"][0]["text"] == "人工校准后的第一段中文原文。"

    references = client.get(f"/api/materials/{material['id']}/references")
    assert references.status_code == 200
    saved_reference = references.json()["references"][0]
    assert saved_reference["text"] == "第1段の日本語訳。\n\n第2段の日本語訳。"
    assert len(saved_reference["segments"]) == 2
