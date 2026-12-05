from __future__ import annotations

import gc
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryCandidate, Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


orig_socket_connect = socket.socket.connect


def safe_socket_connect(sock, address, *args, **kwargs):
    host = address[0] if isinstance(address, tuple) and len(address) > 0 else str(address)
    if str(host) in ("127.0.0.1", "localhost", "::1"):
        return orig_socket_connect(sock, address, *args, **kwargs)
    raise AssertionError(f"SECURITY_VIOLATION: Outbound network connection attempted to '{host}' during test execution!")


class AISafetyAndInvariantTests(unittest.TestCase):
    """Hard safety invariant tests for Phase 4.3 AI Outreach Engine."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "ai_safety_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            ai_api_key="SUPER_SECRET_AI_KEY_12345",
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings

        api_module.repo = self.repo
        api_module.mailer = self.mailer
        api_module.qualification_engine = self.qual_engine
        api_module.settings = self.settings

        self.client = TestClient(
            api_module.app,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

        # Create test lead & campaign
        self.lead_id = self.repo.add_lead(LeadInput(
            company_name="Munich Healthcare Services GmbH",
            website_url="https://munich-health.de",
            market="DE",
            sector="Patient Coordination",
            contact_email="service@munich-health.de",
            contact_name="Stefan Huber",
            evidence=[Evidence(source_url="https://munich-health.de", excerpt="Patientenkoordination und Facharztvermittlung", field="service")],
        ))

        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Munich Medical Outreach",
                market="DE",
                language="de",
                status="draft",
            ),
            lead_ids=[self.lead_id],
        )

        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.draft_id = drafts[0]["id"]

    def tearDown(self) -> None:
        api_module.repo = self.orig_repo
        api_module.mailer = self.orig_mailer
        api_module.qualification_engine = self.orig_engine
        api_module.settings = self.orig_settings

        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. Hard invariant: TEST_MODE=true and REQUIRE_HUMAN_APPROVAL=true
    def test_01_global_safety_invariants(self) -> None:
        self.assertTrue(self.settings.test_mode)
        self.assertTrue(self.settings.require_human_approval)

    # 2. Zero socket connections during AI generation & validation
    def test_02_zero_socket_network_transmissions(self) -> None:
        with patch.object(socket.socket, "connect", safe_socket_connect):
            # AI Generation
            res_gen = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
            self.assertEqual(res_gen.status_code, 200)

            # AI Validation
            res_val = self.client.post(f"/outreach/drafts/{self.draft_id}/validate")
            self.assertEqual(res_val.status_code, 200)

            # Batch Campaign Generation
            res_batch = self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-ai")
            self.assertEqual(res_batch.status_code, 200)

    # 3. Invalid draft CANNOT be approved (Approval Gate Enforced)
    def test_03_failing_validation_draft_blocked_from_approval(self) -> None:
        # Generate with test hallucination injected
        res_gen = self.client.post(
            f"/outreach/drafts/{self.draft_id}/generate-ai",
            json={"test_hallucination": "unsupported_metrics"},
        )
        self.assertEqual(res_gen.status_code, 200)
        data = res_gen.json()
        self.assertEqual(data["validation_status"], "failed")

        # Attempt to approve draft
        res_app = self.client.post(f"/outreach/drafts/{self.draft_id}/approve")
        self.assertEqual(res_app.status_code, 400)
        self.assertIn("CANNOT_APPROVE_FAILED_VALIDATION", res_app.json()["detail"])

        # Draft remains in unapproved state
        draft = self.repo.get_email_draft(self.draft_id)
        self.assertNotEqual(draft["status"], "approved")

    # 4. AI cannot auto-promote candidate to lead
    def test_04_ai_cannot_auto_promote_candidate(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Unpromoted Candidate GmbH",
            website_url="https://unpromoted-candidate.de",
            market="DE",
            sector="Patient Coordination",
            contact_email="info@unpromoted-candidate.de",
            evidence=[Evidence(source_url="https://unpromoted-candidate.de", excerpt="Some unpromoted service", field="service")],
        )
        cand_id = self.repo.add_candidate(cand)

        leads_before = self.repo.list_leads()
        lead_ids_before = {l["id"] for l in leads_before}

        # Running AI generation cannot create leads
        self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")

        leads_after = self.repo.list_leads()
        lead_ids_after = {l["id"] for l in leads_after}
        self.assertEqual(lead_ids_before, lead_ids_after)

    # 5. Suppressed email cannot be bypassed even with AI draft
    def test_05_suppression_enforced_for_ai_drafts(self) -> None:
        # Suppress recipient
        self.repo.add_suppression("service@munich-health.de", reason="OPTOUT")

        # Generate AI draft
        res_gen = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(res_gen.status_code, 200)

        # Human tries to approve
        res_app = self.client.post(f"/outreach/drafts/{self.draft_id}/approve")
        self.assertEqual(res_app.status_code, 400)
        self.assertIn("RECIPIENT_SUPPRESSED", res_app.json()["detail"])

    # 6. Secret sanitization in AI responses
    def test_06_secret_sanitization_in_ai_responses(self) -> None:
        res = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(res.status_code, 200)
        body_str = res.text

        self.assertNotIn("SUPER_SECRET_AI_KEY_12345", body_str)
        self.assertNotIn("ai_api_key", body_str)

    # 7. Audit trail records AI actions
    def test_07_audit_trail_recorded(self) -> None:
        self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.client.post(f"/outreach/drafts/{self.draft_id}/validate")

        audit_logs = self.repo.list_audit_logs(limit=50)
        actions = [log["action"] for log in audit_logs]

        self.assertIn("ai_generation_completed", actions)
        self.assertIn("ai_generation_validated", actions)


if __name__ == "__main__":
    unittest.main()
