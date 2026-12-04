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

    def test_provider_exception_sanitized_message_redacts_secrets_queries_and_pii(self):
        from naturwell.provider_gateway import ProviderErrorCode

        raw_msg = (
            "Upstream error at https://google.serper.dev/search?q=secret+query&api_key=serper-key-98765 "
            "with Authorization Bearer sk-live-abcdef1234567890 for contact ceo.pii@example-clinic.de"
        )
        pe = ProviderException(
            code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
            message=raw_msg,
            status_code=429,
            retryable=True,
        )
        sanitized = pe.sanitized_message
        self.assertIsInstance(sanitized, str)
        self.assertNotIn("serper-key-98765", sanitized)
        self.assertNotIn("q=secret+query", sanitized)
        self.assertNotIn("sk-live-abcdef1234567890", sanitized)
        self.assertNotIn("ceo.pii@example-clinic.de", sanitized)

    def test_real_ai_pilot_and_orchestrator_handle_provider_exception_without_attribute_error(self):
        from uuid import uuid4
        from naturwell.ai_providers import get_ai_outreach_provider
        from naturwell.logging import logger
        from naturwell.models import Evidence, OutreachCampaign
        from naturwell.outreach_orchestrator import OutreachOrchestrator
        from naturwell.provider_gateway import ProviderErrorCode
        from naturwell.rate_limiter import rate_limiter
        from naturwell.services import generate_campaign_drafts

        rate_limiter.reset()
        logger.clear_memory_logs()

        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Sanitize Klinik GmbH",
                website_url="https://sanitize-klinik.de",
                market="DE",
                sector="Rehabilitation",
                contact_email="kontakt@sanitize-klinik.de",
                evidence=[Evidence("https://sanitize-klinik.de", "Rehabilitation coordination", "service")],
            )
        )
        self.repo.update_lead_score(lead_id, 82, ["Qualified"])
        outreach_camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(id=str(uuid4()), name="Sanitize Camp", market="DE", language="de"),
            lead_ids=[lead_id],
        )
        generate_campaign_drafts(self.repo, outreach_camp_id)
        draft_id = self.repo.list_email_drafts(outreach_camp_id)[0]["id"]

        leaky_secret = "sk-leaky-token-9988776655"
        leaky_pii = "hidden.person@private-hospital.de"
        leaky_query = "apiKey=serper_998877"

        def failing_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
                message=f"429 at https://api.openai.com/v1/chat/completions?{leaky_query} Bearer {leaky_secret} user {leaky_pii}",
                status_code=429,
                retryable=False,
            )

        provider = OpenAICompatibleAIProvider(api_key=leaky_secret, transport=failing_transport)
        registry.register_ai_provider("openai", provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            ai_provider_enabled=True,
            live_ai_pilot_enabled=True,
            ai_provider="openai",
            ai_api_key=leaky_secret,
            ai_max_retries=0,
            ai_fallback_to_mock=False,
        )
        api_module.ai_provider = get_ai_outreach_provider(api_module.settings, self.repo)

        # 1. /ops/ai/pilot/real must return 429 (NOT 500 from AttributeError) and never leak secrets
        resp = self.client.post(
            "/ops/ai/pilot/real",
            json={"draft_id": draft_id},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 429)
        for forbidden in (leaky_secret, leaky_pii, leaky_query):
            self.assertNotIn(forbidden, resp.text)

        # Pilot failure audit & run record must exist
        audits = [a["action"] for a in self.repo.list_audit_logs(limit=20)]
        self.assertIn("real_ai_pilot_failed", audits)

        # 2. OutreachOrchestrator must catch ProviderException cleanly into 'partial' run
        lead2_id = self.repo.add_lead(
            LeadInput(
                company_name="Orchestrator Fail Klinik",
                website_url="https://orch-fail-klinik.de",
                market="DE",
                sector="Rehabilitation",
                contact_email="info@orch-fail-klinik.de",
                evidence=[Evidence("https://orch-fail-klinik.de", "Reha service", "service")],
            )
        )
        self.repo.update_lead_score(lead2_id, 85, ["Qualified"])
        camp2_id = self.repo.create_outreach_campaign(
            OutreachCampaign(id=str(uuid4()), name="Orch Fail Camp", market="DE", language="de")
        )
        orch = OutreachOrchestrator(self.repo, api_module.ai_provider)
        run = orch.orchestrate(campaign_id=camp2_id, lead_ids=[lead2_id], is_dry_run=False, generate_ai_drafts=True)
        self.assertEqual(run.status, "partial")
        self.assertEqual(run.metrics["provider_errors"], 1)

        q_items = self.repo.list_review_queue_items(campaign_id=camp2_id)
        self.assertEqual(len(q_items), 1)
        issues_str = q_items[0]["validation_issues"]
        for forbidden in (leaky_secret, leaky_pii, leaky_query):
            self.assertNotIn(forbidden, issues_str)

        logs_str = json.dumps(logger.get_recent_logs(limit=100))
        for forbidden in (leaky_secret, leaky_pii, leaky_query):
            self.assertNotIn(forbidden, logs_str)


if __name__ == "__main__":
    unittest.main()
