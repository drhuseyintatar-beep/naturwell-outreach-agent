from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.ai_providers import (
    AIGenerationRequest,
    OpenAICompatibleAIProvider,
)
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.discovery import LiveWebSearchProvider
from naturwell.models import Evidence, LeadInput
from naturwell.provider_gateway import AIProviderGateway, ProviderException, registry
from naturwell.repository import Repository


class TestProviderCostControls(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_cost_controls.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Bayern Reha",
                website_url="https://bayern-reha.de",
                market="DE",
                sector="Orthopedics",
                contact_email="info@bayern-reha.de",
            )
        )
        self.campaign_id = self.repo.add_campaign(name="Bayern Campaign", market="DE")
        self.lead = self.repo.get_lead(self.lead_id)
        self.campaign = self.repo.get_campaign(self.campaign_id)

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

    def test_search_pilot_enforces_hard_limit_10(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="mock",
        )

        # Attempt with limit = 50 (should be rejected by schema validation 422 or bounded)
        resp = self.client.post(
            "/ops/search/pilot",
            json={"query": "reha", "market": "DE", "limit": 50},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 422)

    def test_ai_gateway_retry_is_strictly_bounded(self):
        call_count = 0

        def failing_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            nonlocal call_count
            call_count += 1
            return 503, b"Service Unavailable"

        provider = OpenAICompatibleAIProvider(
            api_key="sk-test",
            transport=failing_transport,
        )
        registry.register_ai_provider("openai", provider)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key="sk-test",
            ai_max_retries=2,
            ai_fallback_to_mock=False,
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d_cost_1",
            campaign_id=self.campaign_id,
            recipient_id="r1",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
        )

        with self.assertRaises(ProviderException):
            gateway.generate(req)

        # Initial call + 2 retries = exactly 3 calls (no retry explosion)
        self.assertEqual(call_count, 3)


if __name__ == "__main__":
    unittest.main()
