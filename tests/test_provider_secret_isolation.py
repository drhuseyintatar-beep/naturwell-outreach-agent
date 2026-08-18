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
from naturwell.models import LeadInput
from naturwell.provider_gateway import AIProviderGateway, ProviderException, registry
from naturwell.repository import Repository


class TestProviderSecretIsolation(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_secret_isolation.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Secret Test Lead",
                website_url="https://secret-test.de",
                market="DE",
                sector="Healthcare",
                contact_email="secret@secret-test.de",
            )
        )
        self.campaign_id = self.repo.add_campaign(name="Secret Campaign", market="DE")
        self.lead = self.repo.get_lead(self.lead_id)
        self.campaign = self.repo.get_campaign(self.campaign_id)

        self.fake_secret = "TEST_SECRET_123456789"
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

    def test_secret_is_never_leaked_in_exceptions_or_events(self):
        def auth_error_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            # Assert authorization header was passed to the transport internally
            self.assertIn(f"Bearer {self.fake_secret}", headers.get("Authorization", ""))
            return 401, b"Unauthorized: Invalid API Key"

        provider = OpenAICompatibleAIProvider(
            api_key=self.fake_secret,
            transport=auth_error_transport,
        )
        registry.register_ai_provider("openai", provider)

        settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            ai_provider="openai",
            ai_api_key=self.fake_secret,
            ai_fallback_to_mock=False,
        )
        gateway = AIProviderGateway(settings, self.repo)

        req = AIGenerationRequest(
            draft_id="d_sec_test",
            campaign_id=self.campaign_id,
            recipient_id="r_sec",
            lead_id=self.lead_id,
            lead=self.lead,
            campaign=self.campaign,
        )

        try:
            gateway.generate(req)
        except ProviderException as pe:
            # Exception message must NOT contain the secret
            self.assertNotIn(self.fake_secret, str(pe))
            self.assertNotIn(self.fake_secret, json.dumps(pe.details))

        # Check DB provider_events table
        events = self.repo.list_provider_events(limit=50)
        events_json = json.dumps(events)
        self.assertNotIn(self.fake_secret, events_json)

        # Check API health endpoint
        resp = self.client.get("/health/providers")
        self.assertNotIn(self.fake_secret, resp.text)

        # Check API ops endpoint
        resp_ops = self.client.get("/ops/providers", headers=self.admin_headers)
        self.assertNotIn(self.fake_secret, resp_ops.text)

        # Search entire SQLite DB file for the fake secret
        with open(self.db_path, "rb") as f:
            raw_db_bytes = f.read()
        self.assertNotIn(self.fake_secret.encode("utf-8"), raw_db_bytes)


if __name__ == "__main__":
    unittest.main()
