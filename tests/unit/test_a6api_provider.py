"""Unit tests for A6API OpenAI-compatible provider (gpt-6.2-sol)."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.knowledge import rag
from app.services import llm_client


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    llm_client._provider_cooldown_until.clear()
    yield
    llm_client._provider_cooldown_until.clear()


def test_available_providers_prefers_a6api_when_configured():
    settings = SimpleNamespace(
        DEFAULT_LLM_PROVIDER="a6api",
        A6API_API_KEY="sk-a6-test",
        GEMINI_API_KEY="gem-test",
        GROQ_API_KEY="",
        OPENAI_API_KEY="",
    )
    assert llm_client._available_providers(settings) == ["a6api", "gemini"]


@pytest.mark.asyncio
async def test_generate_json_uses_a6api_base_url_and_model(monkeypatch):
    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=5),
            )

    def fake_get_client(api_key, base_url, timeout_s):
        captured["api_key"] = api_key
        captured["base_url"] = base_url
        return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))

    monkeypatch.setattr(llm_client, "_get_openai_client", fake_get_client)
    settings = SimpleNamespace(
        DEFAULT_LLM_PROVIDER="a6api",
        A6API_API_KEY="sk-a6-test",
        A6API_BASE_URL="https://api.a6api.com/v1",
        A6API_MODEL="gpt-6.2-sol",
        GEMINI_API_KEY="",
        GROQ_API_KEY="",
        OPENAI_API_KEY="",
        INTENT_LLM_MODEL="gemini-3.5-flash-lite",
        DEFAULT_LLM_MODEL="gemini-3.5-flash-lite",
    )
    raw = await llm_client.generate_json(
        "Trả về JSON",
        response_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        settings_override=settings,
    )
    assert raw == '{"ok": true}'
    assert captured["api_key"] == "sk-a6-test"
    assert captured["base_url"] == "https://api.a6api.com/v1"
    assert captured["model"] == "gpt-6.2-sol"
    assert captured["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_generate_json_a6api_retries_without_response_format_on_400(monkeypatch):
    calls = []

    class FakeBadReq(Exception):
        status_code = 400

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(dict(kwargs))
            if "response_format" in kwargs:
                raise FakeBadReq("response_format is not supported")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=4),
            )

    monkeypatch.setattr(
        llm_client, "_get_openai_client",
        lambda *a: SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
    )
    settings = SimpleNamespace(
        DEFAULT_LLM_PROVIDER="a6api",
        A6API_API_KEY="sk-a6-test",
        A6API_BASE_URL="https://api.a6api.com/v1",
        A6API_MODEL="gpt-6.2-sol",
        GEMINI_API_KEY="",
        GROQ_API_KEY="",
        OPENAI_API_KEY="",
    )
    out = await llm_client.generate_json(
        "Trả JSON", response_schema={"type": "object"}, settings_override=settings
    )
    assert out == '{"ok": true}'
    assert len(calls) == 2
    assert "response_format" in calls[0]
    assert "response_format" not in calls[1]


def test_rag_selects_a6api_and_model():
    settings = SimpleNamespace(
        DEFAULT_LLM_PROVIDER="a6api",
        A6API_API_KEY="sk-a6-test",
        A6API_BASE_URL="https://api.a6api.com/v1",
        A6API_MODEL="gpt-6.2-sol",
        GEMINI_API_KEY="gem-test",
        GROQ_API_KEY="",
        OPENAI_API_KEY="",
        INTENT_LLM_MODEL="gemini-3.5-flash-lite",
        DEFAULT_LLM_MODEL="gemini-3.5-flash-lite",
    )
    provider, key = rag._configured_provider(settings)
    assert provider == "a6api"
    assert key == "sk-a6-test"
    assert rag._model_name(settings, "a6api") == "gpt-6.2-sol"
