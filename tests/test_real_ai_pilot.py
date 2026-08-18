from __future__ import annotations

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.ai_providers import OpenAICompatibleAIProvider
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.provider_gateway import registry
from naturwell.repository import Repository
from naturwell.services import generate_campaign_drafts


class TestRealAIPilot(unittest.TestCase):
    """Hermetic verification of Phase 5.3 Controlled Real AI Provider Pilot."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_real_ai_pilot.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        # Base Lead & Campaign
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Charite Rehabilitation Center",
                website_url="https://charite-reha.de",
                market="DE",
                sector="Neurological Rehabilitation",
                contact_email="partner@charite-reha.de",
                contact_name="Dr. med. Stefan Meyer",
                website_languages=["de"],
                audience_language="de",
                evidence=[
                    Evidence(
                        source_url="https://charite-reha.de",
                        excerpt="Specialized inpatient post-acute neurological care in Berlin.",
                        field="sector",
                    )
                ],
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Charite Pilot Campaign",
                market="DE",
                language="de",
                status="draft",
            ),
            lead_ids=[self.lead_id],
        )
        generate_campaign_drafts(self.repo, self.campaign_id)
        drafts = self.repo.list_email_drafts(campaign_id=self.campaign_id)
        self.draft_id = drafts[0]["id"]

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.client = TestClient(app)

    def tearDown(self):
        registry.reset_all_circuits()
        set_repository(self.orig_repo)
        api_module.settings = self.orig_settings
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_real_ai_pilot_gating_disabled_fails_closed(self):
        # All gates disabled
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            ai_provider_enabled=False,
            live_ai_pilot_enabled=False,
        )
        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("PILOT_DISABLED", resp.json()["detail"])

    def test_real_ai_pilot_one_gate_disabled_fails_closed(self):
        # live_ai_pilot_enabled is False
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=False,
        )
        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("PILOT_DISABLED", resp.json()["detail"])

    def test_real_ai_pilot_successful_generation_and_accounting(self):
        mock_ai_response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Kooperation im Bereich Neurological Rehabilitation"],
                            "body_text": "Sehr geehrter Dr. Meyer,\n\nmit Bezug auf Ihre Spezialisierung im Bereich Neurological Rehabilitation möchten wir eine partnerschaftliche Kooperation anregen.\n\nMit freundlichen Grüßen,\nNaturwell Team",
                        })
                    }
                }
            ]
        }

        def mock_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(mock_ai_response).encode("utf-8")

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-real-pilot-test",
            transport=mock_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-real-pilot-test",
        )
        from naturwell.ai_providers import get_ai_outreach_provider
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["validation_status"], "passed")
        self.assertEqual(data["provider"], "openai")
        self.assertGreater(data["draft_version"], 1)
        self.assertIn("token_usage", data)
        self.assertGreater(data["token_usage"]["total_tokens"], 0)

        # Check DB pilot run
        run = self.repo.get_provider_pilot_run(data["pilot_run_id"])
        self.assertIsNotNone(run)
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["provider_name"], "openai")

    def test_real_ai_pilot_hallucination_rejection(self):
        fake_hallucinated = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Exklusive Partnerschaft mit 500 Betten"],
                            "body_text": "Guten Tag Dr. Meyer,\n\nwir haben bereits 500 Betten in Ihrer Klinik belegt und heilen alle Krankheiten zu 100%.\n\nBeste Grüße",
                        })
                    }
                }
            ]
        }

        def mock_hallucinate_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(fake_hallucinated).encode("utf-8")

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-real-pilot-test",
            transport=mock_hallucinate_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-real-pilot-test",
        )
        from naturwell.ai_providers import get_ai_outreach_provider
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "validation_failed")
        self.assertEqual(data["validation_status"], "validation_failed")
        self.assertGreater(len(data["validation_issues"]), 0)


if __name__ == "__main__":
    unittest.main()
