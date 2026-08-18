from __future__ import annotations

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from naturwell.ai_providers import (
    AIGenerationRequest,
    MockAIOutreachProvider,
    OpenAICompatibleAIProvider,
    get_ai_outreach_provider,
)
from naturwell.config import Settings
from naturwell.discovery import (
    LiveWebSearchProvider,
    MockWebSearchProvider,
    get_search_provider,
)
from naturwell.models import Evidence, LeadInput
from naturwell.provider_gateway import (
    AIProviderGateway,
    CircuitBreakerState,
    ProviderErrorCode,
    ProviderException,
    WebSearchGateway,
    registry,
)
from naturwell.repository import Repository


class TestProviderGateway(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_provider_gateway.db")
        self.repo = Repository(self.db_path)

        # Base Lead & Campaign
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Bavaria Health Care GmbH",
                website_url="https://bavaria-healthcare.de",
                market="DE",
                sector="Patient Management",
                contact_email="contact@bavaria-healthcare.de",
                contact_name="Hans Bauer",
                website_languages=["de"],
                audience_language="de",
                evidence=[
                    Evidence(
                        source_url="https://bavaria-healthcare.de",
                        excerpt="Specialized in international patient coordination in Germany.",
                        field="sector",
                    )
                ],
            )
        )
        self.campaign_id = self.repo.add_campaign(name="German Pilot", market="DE")
        self.lead = self.repo.get_lead(self.lead_id)
        self.campaign = self.repo.get_campaign(self.campaign_id)

    def tearDown(self):
        registry.reset_all_circuits()
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_gateway_routes_to_mock_when_disabled(self):
        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            ai_provider_enabled=False,
            ai_provider="openai",
        )
        gateway = AIProviderGateway(settings, self.repo)
        req = AIGenerationRequest(
            draft_id="d1",
            campaign_id=self.campaign_id,
            recipient_id="r1",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
            verified_evidence=[
                Evidence(
                    source_url="https://bavaria-healthcare.de",
                    excerpt="Specialized in international patient coordination in Germany.",
                    field="sector",
                )
            ],
        )

        result = gateway.generate(req)
        self.assertEqual(result.provider, "mock")
        self.assertTrue(result.validation_result.is_valid)

    def test_gateway_rejects_unconfigured_external_provider(self):
        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="",  # Missing key
            ai_fallback_to_mock=False,
        )
        gateway = AIProviderGateway(settings, self.repo)
        req = AIGenerationRequest(
            draft_id="d2",
            campaign_id=self.campaign_id,
            recipient_id="r2",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
        )

        with self.assertRaises(ProviderException) as ctx:
            gateway.generate(req)
        self.assertEqual(ctx.exception.code, ProviderErrorCode.PROVIDER_NOT_CONFIGURED.value)

    def test_gateway_executes_fallback_to_mock_when_unconfigured_and_fallback_enabled(self):
        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="",  # Missing key
            ai_fallback_to_mock=True,
        )
        gateway = AIProviderGateway(settings, self.repo)
        req = AIGenerationRequest(
            draft_id="d3",
            campaign_id=self.campaign_id,
            recipient_id="r3",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
            verified_evidence=[
                Evidence(
                    source_url="https://bavaria-healthcare.de",
                    excerpt="Specialized in international patient coordination in Germany.",
                    field="sector",
                )
            ],
        )

        result = gateway.generate(req)
        self.assertEqual(result.provider, "mock")
        self.assertTrue(result.validation_result.is_valid)

        # Check recorded provider events in repository
        events = self.repo.list_provider_events()
        self.assertTrue(any(e["fallback_used"] for e in events))

    def test_gateway_with_mocked_transport_success(self):
        # Fake successful OpenAI JSON response
        fake_response_content = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": [
                                "Kooperationsanfrage: Naturwell & Bavaria Health Care GmbH",
                                "Partnerschaft im Medizintourismus",
                                "Naturwell Healthcare Vorstellung",
                            ],
                            "body_text": "Guten Tag Hans Bauer,\n\nwir schätzen Ihre Spezialisierung auf internationale Patientenkoordination in Deutschland.\n\nMit freundlichen Grüßen,\nNaturwell Healthcare",
                        })
                    }
                }
            ]
        }
        fake_response_bytes = json.dumps(fake_response_content).encode("utf-8")

        def mock_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, fake_response_bytes

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-test-secret-key-12345",
            api_url="https://api.openai.com/v1/chat/completions",
            transport=mock_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-test-secret-key-12345",
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d4",
            campaign_id=self.campaign_id,
            recipient_id="r4",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
            verified_evidence=[
                Evidence(
                    source_url="https://bavaria-healthcare.de",
                    excerpt="internationale Patientenkoordination",
                    field="sector",
                )
            ],
        )

        result = gateway.generate(req)
        self.assertEqual(result.provider, "openai")
        self.assertTrue(result.validation_result.is_valid)
        self.assertEqual(len(result.subject_variants), 3)

    def test_gateway_transient_error_retries(self):
        call_count = 0

        def flaky_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return 503, b"Service Unavailable"
            # Second call succeeds
            fake_response_content = {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({
                                "subject_variants": ["Kooperation", "Partner", "Naturwell"],
                                "body_text": "Guten Tag Hans Bauer,\n\nwir unterstützen internationale Behandlungen.\n\nFreundliche Grüße",
                            })
                        }
                    }
                ]
            }
            return 200, json.dumps(fake_response_content).encode("utf-8")

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-test-secret-key-12345",
            transport=flaky_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-test-secret-key-12345",
            ai_max_retries=2,
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d5",
            campaign_id=self.campaign_id,
            recipient_id="r5",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
        )

        result = gateway.generate(req)
        self.assertEqual(call_count, 2)
        self.assertEqual(result.provider, "openai")

    def test_gateway_non_retryable_auth_failure(self):
        call_count = 0

        def auth_fail_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            nonlocal call_count
            call_count += 1
            return 401, b"Unauthorized: Invalid API Key"

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-bad-key",
            transport=auth_fail_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-bad-key",
            ai_max_retries=3,
            ai_fallback_to_mock=False,
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d6",
            campaign_id=self.campaign_id,
            recipient_id="r6",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
        )

        with self.assertRaises(ProviderException) as ctx:
            gateway.generate(req)

        self.assertEqual(ctx.exception.code, ProviderErrorCode.PROVIDER_AUTH_FAILED.value)
        # Should not have retried on 401
        self.assertEqual(call_count, 1)

    def test_search_gateway_mock_and_fallback(self):
        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            search_provider_enabled=False,
            search_provider="mock",
        )
        search_gw = WebSearchGateway(settings, self.repo)
        results = search_gw.search("Patientenvermittlung Deutschland", market="DE", limit=5)
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0].source, "mock_search")


if __name__ == "__main__":
    unittest.main()
