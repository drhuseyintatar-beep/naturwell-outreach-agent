from __future__ import annotations

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path

from naturwell.ai_providers import (
    AIGenerationRequest,
    OpenAICompatibleAIProvider,
)
from naturwell.ai_validation import validate_generated_draft
from naturwell.config import Settings
from naturwell.logging import redact_sensitive_data
from naturwell.models import Evidence, LeadInput
from naturwell.provider_gateway import (
    AIProviderGateway,
    registry,
)
from naturwell.repository import Repository


class TestProviderSecurity(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_provider_security.db")
        self.repo = Repository(self.db_path)

        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Alpen Reha Klinik",
                website_url="https://alpen-reha.de",
                market="DE",
                sector="Orthopedic Rehabilitation",
                contact_email="partner@alpen-reha.de",
                contact_name="Dr. Julia Weber",
                website_languages=["de"],
                audience_language="de",
                evidence=[
                    Evidence(
                        source_url="https://alpen-reha.de",
                        excerpt="Specialized in inpatient orthopedic rehabilitation.",
                        field="sector",
                    )
                ],
            )
        )
        self.campaign_id = self.repo.add_campaign(name="Alpen Campaign", market="DE")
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

    def test_absolute_safety_invariants_defaults(self):
        settings = Settings()
        self.assertTrue(settings.test_mode)
        self.assertTrue(settings.require_human_approval)
        self.assertFalse(settings.external_provider_mode)
        self.assertFalse(settings.ai_provider_enabled)
        self.assertFalse(settings.search_provider_enabled)

    def test_secret_redaction_in_config_safe_dict(self):
        settings = Settings(
            hostinger_email_password="super-secret-password-12345",
            ai_api_key="sk-live-secret-ai-token-xyz987",
            search_api_key="serper-secret-key-abc543",
        )
        safe = settings.safe_dict()
        safe_str = json.dumps(safe)

        self.assertNotIn("super-secret-password-12345", safe_str)
        self.assertNotIn("sk-live-secret-ai-token-xyz987", safe_str)
        self.assertNotIn("serper-secret-key-abc543", safe_str)
        self.assertNotIn("ai_api_key", safe)
        self.assertNotIn("search_api_key", safe)
        self.assertNotIn("hostinger_email_password", safe)

    def test_hallucination_validator_cannot_be_bypassed_by_external_ai(self):
        fake_hallucinated_response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Partnership with Dr. Unverified"],
                            "body_text": "Guten Tag Dr. Unverified,\n\nwir garantieren eine Erfolgsquote von 99% und sind exklusiver Partner der Charité Berlin.\n\nFreundliche Grüße",
                        })
                    }
                }
            ]
        }

        def fake_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(fake_hallucinated_response).encode("utf-8")

        external_p = OpenAICompatibleAIProvider(
            api_key="sk-test",
            transport=fake_transport,
        )
        registry.register_ai_provider("openai", external_p)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-test",
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d_sec_1",
            campaign_id=self.campaign_id,
            recipient_id="r_sec_1",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
            verified_evidence=[
                Evidence(
                    source_url="https://alpen-reha.de",
                    excerpt="Specialized in inpatient orthopedic rehabilitation.",
                    field="sector",
                )
            ],
        )

        result = gateway.generate(req)
        # Validation MUST fail due to invented claims
        self.assertFalse(result.validation_result.is_valid)
        self.assertEqual(result.status, "needs_review")
        self.assertGreater(len(result.validation_result.issues), 0)


if __name__ == "__main__":
    unittest.main()
