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
from naturwell.models import Evidence, LeadInput, OutreachCampaign, ProviderPilotRun
from naturwell.provider_gateway import registry
from naturwell.repository import Repository
from naturwell.services import generate_campaign_drafts


class TestPilotCostAccounting(unittest.TestCase):
    """Hermetic verification of Phase 5.3 Pilot Cost & Token Accounting."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_cost_accounting.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Klinikum Nuernberg",
                website_url="https://klinikum-nuernberg.de",
                market="DE",
                sector="Neurology",
                contact_email="kontakt@klinikum-nuernberg.de",
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Nuernberg Pilot",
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

    def test_cost_accounting_records_pilot_runs(self):
        mock_response = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({
                            "subject_variants": ["Kooperationsanfrage Nuernberg"],
                            "body_text": "Sehr geehrte Damen und Herren,\n\nwir bieten Lösungen für Ihre Klinik.\n\nMit freundlichen Grüßen,\nNaturwell",
                        })
                    }
                }
            ]
        }

        def mock_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(mock_response).encode("utf-8")

        provider = OpenAICompatibleAIProvider(api_key="sk-cost-test", transport=mock_transport)
        registry.register_ai_provider("openai", provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-cost-test",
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
        self.assertIn("estimated_cost", data)
        self.assertGreaterEqual(data["estimated_cost"], 0.0)

        # Query /ops/pilot/runs
        runs_resp = self.client.get(
            "/ops/pilot/runs",
            headers={"X-Actor-Role": Role.ADMIN.value, "X-Actor-Id": "admin-1"},
        )
        self.assertEqual(runs_resp.status_code, 200)
        runs_data = runs_resp.json()
        self.assertGreaterEqual(runs_data["count"], 1)


if __name__ == "__main__":
    unittest.main()
