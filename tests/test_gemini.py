import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_service import GeminiService, redact_secrets


class FakeInteractions:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(output_text=reply)


def fake_client(models):
    return SimpleNamespace(aio=SimpleNamespace(interactions=models))


def test_classification_uses_schema_and_redacts_credentials():
    models = FakeInteractions([
        '{"intent":"search_videos","query":"Python","video_id":"","order":"relevance","answer":""}'
    ])
    service = GeminiService("not-used", client=fake_client(models))
    result = asyncio.run(service.classify("AIza0123456789012345678901", []))

    assert result["intent"] == "search_videos"
    assert "AIza0123456789012345678901" not in models.calls[0]["input"]
    assert models.calls[0]["response_format"]["mime_type"] == "application/json"
    assert models.calls[0]["api_version"] == "v1"
    assert models.calls[0]["store"] is False


def test_gemini_rejects_unrecognized_route():
    service = GeminiService(
        "not-used",
        client=fake_client(FakeInteractions([
            '{"intent":"run_sql","query":"","video_id":"","order":"relevance","answer":""}'
        ])),
    )

    with pytest.raises(RuntimeError, match="unsupported route"):
        asyncio.run(service.classify("hello", []))


def test_transient_errors_are_retried_a_bounded_number_of_times(monkeypatch):
    class TemporaryFailure(RuntimeError):
        code = 503

    models = FakeInteractions([
        TemporaryFailure("temporary"),
        '{"intent":"chat","query":"","video_id":"","order":"relevance","answer":"Привет!"}',
    ])
    monkeypatch.setattr("gemini_service.asyncio.sleep", AsyncMock())
    service = GeminiService("not-used", retries=1, client=fake_client(models))

    route = asyncio.run(service.classify("Привет", []))

    assert route["intent"] == "chat"
    assert route["answer"] == "Привет!"
    assert len(models.calls) == 2


def test_request_timeout_surfaces_ai_unavailable():
    class HangingInteractions:
        async def create(self, **kwargs):
            await asyncio.sleep(1)

    service = GeminiService(
        "not-used",
        timeout_seconds=0.01,
        retries=0,
        client=fake_client(HangingInteractions()),
    )
    with pytest.raises(RuntimeError, match="временно недоступен"):
        asyncio.run(service.answer("hello", []))


def test_redaction_covers_bearer_and_google_tokens():
    safe = redact_secrets("Bearer abcdefghijklmnopqrstuvwxyz ya29.abcdefghijklmnopqrstuv")

    assert "abcdefghijklmnopqrstuvwxyz" not in safe
    assert "ya29." not in safe
