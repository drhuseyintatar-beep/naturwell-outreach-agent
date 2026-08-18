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
from naturwell.ai_providers import (
    AIGenerationRequest,
    OpenAICompatibleAIProvider,
)
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.provider_gateway import registry
from naturwell.repository import Repository
from naturwell.services import generate_campaign_drafts


class TestLiveAIPilot(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_live_ai.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        # Setup test data
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Schwarzwald Kliniken",
                website_url="https://schwarzwald-kliniken.de",
                market="DE",
                sector="Neurological Rehabilitation",
                contact_email="kontakt@schwarzwald-kliniken.de",
                contact_name="Prof. Dr. Hans Mueller",
                website_languages=["de"],
                audience_language="de",
                evidence=[
                    Evidence(
                        source_url="https://schwarzwald-kliniken.de/reha",
                        excerpt="Specialized in post-stroke neurological rehabilitation in Baden-Wuerttemberg.",
                        field="service",
                    )
                ],
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Schwarzwald Pilot",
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

    def test_live_ai_pilot_fails_closed_when_external_mode_disabled(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
        )
        resp = self.client.post(
            "/ops/ai/pilot/test",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("EXTERNAL_PROVIDER_MODE_DISABLED", resp.json()["detail"])

    def test_live_ai_pilot_fails_closed_when_ai_provider_disabled(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=False,
            live_ai_pilot_enabled=True,
        )
        resp = self.client.post(
            "/ops/ai/pilot/test",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("AI_PROVIDER_DISABLED", resp.json()["detail"])

    def test_live_ai_pilot_fails_closed_when_live_pilot_flag_disabled(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=False,
        )
        resp = self.client.post(
            "/ops/ai/pilot/test",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("LIVE_AI_PILOT_DISABLED", resp.json()["detail"])

    def test_live_ai_pilot_successful_generation_and_version_creation(self):
        mock_ai_response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Kooperationsanfrage für Schwarzwald Kliniken"],
                            "body_text": "Sehr geehrter Prof. Dr. Mueller,\n\nmit Bezug auf Ihre Spezialisierung im Bereich Neurological Rehabilitation möchten wir eine B2B-Kooperation vorschlagen.\n\nMit freundlichen Grüßen,\nNaturwell Healthcare",
                        })
                    }
                }
            ]
        }

        def mock_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(mock_ai_response).encode("utf-8")

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-live-pilot-test",
            transport=mock_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-live-pilot-test",
        )
        from naturwell.ai_providers import get_ai_outreach_provider
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        resp = self.client.post(
            "/ops/ai/pilot/test",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["validation_status"], "passed")
        self.assertEqual(data["provider"], "openai")
        self.assertGreater(data["draft_version"], 1)

        # Check generation record in DB
        record = self.repo.get_ai_generation_record(data["generation_id"])
        self.assertIsNotNone(record)
        self.assertEqual(record["provider"], "openai")
        self.assertEqual(record["validation_status"], "passed")

    def test_live_ai_pilot_hallucination_failure_blocks_approval(self):
        fake_hallucinated = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Exklusive Partnerschaft mit 10.000 Patienten"],
                            "body_text": "Hallo Herr Mueller,\n\nwir haben bereits über 10.000 gemeinsame Patienten behandelt und garantieren eine Heilungsrate von 100%.\n\nGrüße",
                        })
                    }
                }
            ]
        }

        def mock_hallucinate_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(fake_hallucinated).encode("utf-8")

        openai_provider = OpenAICompatibleAIProvider(
            api_key="sk-live-pilot-test",
            transport=mock_hallucinate_transport,
        )
        registry.register_ai_provider("openai", openai_provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-live-pilot-test",
        )
        from naturwell.ai_providers import get_ai_outreach_provider
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        resp = self.client.post(
            "/ops/ai/pilot/test",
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
