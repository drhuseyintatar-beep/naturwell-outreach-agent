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


class TestPilotAudit(unittest.TestCase):
    """Hermetic verification of Phase 5.3 Audit Events."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_pilot_audit.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Audit Reha",
                website_url="https://audit-reha.de",
                market="DE",
                sector="Rehabilitation",
                contact_email="info@audit-reha.de",
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Audit Campaign",
                market="DE",
                language="de",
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

    def test_audit_records_pilot_events_without_secrets(self):
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Audit Test Subject"],
                            "body_text": "Audit Test Body Text.",
                        })
                    }
                }
            ]
        }

        def mock_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(mock_response).encode("utf-8")

        fake_api_key = "sk-super-secret-audit-key-999"
        provider = OpenAICompatibleAIProvider(api_key=fake_api_key, transport=mock_transport)
        registry.register_ai_provider("openai", provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key=fake_api_key,
        )
        from naturwell.ai_providers import get_ai_outreach_provider
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": self.draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)

        # Inspect audit events in DB
        events = self.repo.list_audit_logs(limit=50)
        actions = [e["action"] for e in events]
        self.assertIn("real_ai_pilot_started", actions)
        self.assertIn("real_ai_pilot_succeeded", actions)

        # Ensure NO secret in audit details
        for e in events:
            self.assertNotIn(fake_api_key, e["details"])
            self.assertNotIn("Bearer", e["details"])


if __name__ == "__main__":
    unittest.main()
