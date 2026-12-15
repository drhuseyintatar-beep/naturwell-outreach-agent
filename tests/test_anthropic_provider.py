"""Claude (Anthropic Messages API) adapter: request shape, key isolation, parsing."""

from __future__ import annotations

import json

import pytest

from naturwell import ai_providers
from naturwell.ai_providers import (
    ANTHROPIC_API_URL,
    AIGenerationRequest,
    AnthropicAIProvider,
    OpenAICompatibleAIProvider,
)
from naturwell.config import Settings
from naturwell.models import Evidence
from naturwell.provider_gateway import AIProviderGateway, ProviderException, ProviderRegistry

FAKE_KEY = "sk-ant-test-not-a-real-key"
GOOD_BODY = (
    "Sehr geehrte Damen und Herren,\n\nwir sind auf Sie aufmerksam geworden.\n\n"
    "Naturwell Healthcare\ninfo@naturwell.com.tr"
)


def _request() -> AIGenerationRequest:
    return AIGenerationRequest(
        draft_id="d1",
        campaign_id="c1",
        recipient_id="r1",
        lead_id="l1",
        lead={"company_name": "Musterreise Medizin GmbH", "contact_name": None, "market": "DE", "sector": "Travel"},
        campaign={},
        verified_evidence=[Evidence("https://example.de", "Beratung zu Zahnbehandlungen", "service")],
    )


def _reply(text: str, stop_reason: str = "end_turn") -> bytes:
    # Claude 5.5 models think by default, so a thinking block precedes the text.
    return json.dumps(
        {
            "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}],
            "stop_reason": stop_reason,
        }
    ).encode()


def _good_reply() -> bytes:
    return _reply(json.dumps({"subject_variants": ["Anfrage", "Kooperation", "Austausch"], "body_text": GOOD_BODY}))


class Transport:
    def __init__(self, status: int = 200, body: bytes | None = None) -> None:
        self.status = status
        self.body = _good_reply() if body is None else body
        self.calls: list[tuple[str, dict[str, str], dict]] = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, json.loads(body)))
        return self.status, self.body


def test_request_uses_messages_api_shape():
    transport = Transport()
    AnthropicAIProvider(api_key=FAKE_KEY, transport=transport).generate_outreach(_request())

    url, headers, body = transport.calls[0]
    assert url == ANTHROPIC_API_URL == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == FAKE_KEY
    assert headers["anthropic-version"]
    assert "Authorization" not in headers
    assert body["model"] == "claude-haiku-5-5"
    assert "Bursa" in body["system"]
    assert [m["role"] for m in body["messages"]] == ["user"]
    # Haiku/Sonnet 5.5 answer HTTP 400 to non-default sampling parameters.
    assert not {"temperature", "top_p", "top_k"} & body.keys()


def test_output_budget_leaves_room_for_thinking():
    transport = Transport()
    AnthropicAIProvider(api_key=FAKE_KEY, max_output_tokens=1000, transport=transport).generate_outreach(_request())
    assert transport.calls[0][2]["max_tokens"] >= 4000


def test_result_skips_thinking_and_records_prompt_version():
    result = AnthropicAIProvider(api_key=FAKE_KEY, transport=Transport()).generate_outreach(_request())
    assert result.provider == "anthropic"
    assert result.prompt_version == "v2"
    assert result.body_text == GOOD_BODY
    assert result.validation_result.is_valid


def test_hallucination_guard_still_runs():
    body = _reply(json.dumps({"subject_variants": ["Anfrage"], "body_text": "Wir sind nach ISO 9001 zertifiziert."}))
    result = AnthropicAIProvider(api_key=FAKE_KEY, transport=Transport(body=body)).generate_outreach(_request())
    assert result.status == "needs_review"
    assert not result.validation_result.is_valid


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1/chat/completions",
        "http://api.anthropic.com/v1/messages",
        "https://api.anthropic.com.evil.example/v1/messages",
        "https://api.anthropic.com@evil.example/v1/messages",
    ],
)
def test_claude_key_is_never_sent_to_another_host(url):
    transport = Transport()
    provider = AnthropicAIProvider(api_key=FAKE_KEY, api_url=url, transport=transport)
    with pytest.raises(ProviderException) as exc:
        provider.generate_outreach(_request())
    assert exc.value.code == "PROVIDER_NOT_CONFIGURED"
    assert transport.calls == []
    assert provider.health().available is False


def test_openai_adapter_refuses_a_claude_key():
    transport = Transport()
    with pytest.raises(ProviderException) as exc:
        OpenAICompatibleAIProvider(api_key=FAKE_KEY, transport=transport).generate_outreach(_request())
    assert exc.value.code == "PROVIDER_NOT_CONFIGURED"
    assert FAKE_KEY not in str(exc.value)
    assert transport.calls == []


def test_non_claude_model_name_is_rejected_before_the_call():
    transport = Transport()
    with pytest.raises(ProviderException) as exc:
        AnthropicAIProvider(api_key=FAKE_KEY, model_name="gpt-4o-mini", transport=transport).generate_outreach(_request())
    assert exc.value.code == "PROVIDER_NOT_CONFIGURED"
    assert transport.calls == []


@pytest.mark.parametrize(
    "body",
    [
        _reply("", stop_reason="refusal"),
        _reply('{"subject_variants": ["a"], "body_te', stop_reason="max_tokens"),
        _reply("no json here"),
        _reply('{"subject_variants": [], "body_text": "x"}'),
        _reply('{"subject_variants": ["a"], "body_text": ""}'),
        _reply('{"subject_variants": "abc", "body_text": "x"}'),
        b"not json",
        b"[]",
    ],
)
def test_unusable_answers_never_become_a_draft(body):
    with pytest.raises(ProviderException) as exc:
        AnthropicAIProvider(api_key=FAKE_KEY, transport=Transport(body=body)).generate_outreach(_request())
    assert exc.value.code == "PROVIDER_INVALID_RESPONSE"
    assert exc.value.retryable is False


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (400, "PROVIDER_INVALID_RESPONSE", False),
        (401, "PROVIDER_AUTH_FAILED", False),
        (402, "PROVIDER_INVALID_RESPONSE", False),
        (403, "PROVIDER_AUTH_FAILED", False),
        (429, "PROVIDER_RATE_LIMITED", True),
        (500, "PROVIDER_UNAVAILABLE", True),
        (529, "PROVIDER_UNAVAILABLE", True),
    ],
)
def test_http_errors_are_mapped(status, code, retryable):
    with pytest.raises(ProviderException) as exc:
        AnthropicAIProvider(api_key=FAKE_KEY, transport=Transport(status, b"{}")).generate_outreach(_request())
    assert (exc.value.code, exc.value.retryable) == (code, retryable)


def test_gateway_routes_anthropic_setting_to_claude(monkeypatch):
    fresh = ProviderRegistry()
    monkeypatch.setattr(ai_providers, "registry", fresh)
    monkeypatch.setattr("naturwell.provider_gateway.registry", fresh)
    settings = Settings(
        external_provider_mode=True, ai_provider_enabled=True, ai_provider="anthropic", ai_api_key=FAKE_KEY
    )
    ai_providers.register_standard_ai_providers(settings)
    provider = fresh.get_ai_provider("anthropic")
    assert isinstance(provider, AnthropicAIProvider)
    provider.transport = Transport()
    result = AIProviderGateway(settings).generate_outreach(_request())
    assert (result.provider, result.model) == ("anthropic", "claude-haiku-5-5")
