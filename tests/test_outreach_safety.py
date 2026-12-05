from __future__ import annotations

import gc
import smtplib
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


class OutreachSafetyTests(unittest.TestCase):
    """Unit tests for Phase 4.2 Safety Invariants, Zero SMTP, and Audit Ledger Integrity."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "outreach_safety_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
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

        self.lead_id = self.repo.add_lead(LeadInput(
            company_name="Safety Clinic GmbH",
            website_url="https://safety-clinic.de",
            market="DE",
            sector="Medical Care",
            contact_email="office@safety-clinic.de",
            contact_name="Dr. Otto Safety",
            evidence=[Evidence(source_url="https://safety-clinic.de", excerpt="Klinische Versorgung Deutschland", field="service")],
        ))

        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Safety Test Campaign",
                market="DE",
                language="de",
                status="draft",
            ),
            lead_ids=[self.lead_id],
        )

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

    # 1. Zero real SMTP calls (monkeypatch guard)
    def test_01_zero_real_smtp_calls_during_simulation(self) -> None:
        def smtp_trap(*args: object, **kwargs: object) -> None:
            raise RuntimeError("CRITICAL_SAFETY_VIOLATION: SMTP_SOCKET_ATTEMPTED")

        with patch("smtplib.SMTP", side_effect=smtp_trap), patch("smtplib.SMTP_SSL", side_effect=smtp_trap):
            # Generate draft
            self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
            draft = self.repo.list_email_drafts(self.campaign_id)[0]

            # Approve draft
            self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "safety_officer"})

            # Simulate send
            sim_res = self.client.post(f"/outreach/drafts/{draft['id']}/simulate-send")
            self.assertEqual(sim_res.status_code, 200)
            self.assertTrue(sim_res.json()["simulation"])
            self.assertFalse(sim_res.json()["sent"])

    # 2. Candidate cannot directly become campaign recipient
    def test_02_candidate_direct_addition_blocked(self) -> None:
        cand_id = self.repo.add_candidate(DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Raw Candidate",
            website_url="https://raw-candidate.de",
            market="DE",
            sector="Healthcare",
            discovered_at="2026-08-14T00:00:00Z",
            created_at="2026-08-14T00:00:00Z",
        ))

        res = self.client.post("/outreach/campaigns", json={
            "name": "Candidate Attempt Campaign",
            "market": "DE",
            "lead_ids": [cand_id],
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT", res.json()["detail"])

    # 3. Suppressed email blocked from approval and simulation
    def test_03_suppressed_email_blocked_during_approval(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]

        # Add recipient to suppressions
        self.repo.add_suppression("office@safety-clinic.de", "unsubscribed")

        # Approval fails
        app_res = self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "operator"})
        self.assertEqual(app_res.status_code, 400)
        self.assertIn("RECIPIENT_SUPPRESSED", app_res.json()["detail"])

    # 4. Simulation before approval is rejected
    def test_04_simulate_before_approval_rejected(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]

        sim_res = self.client.post(f"/outreach/drafts/{draft['id']}/simulate-send")
        self.assertEqual(sim_res.status_code, 400)
        self.assertIn("APPROVAL_REQUIRED", sim_res.json()["detail"])

    # 5. Zero secret and traceback leakage
    def test_05_no_secret_or_traceback_leakage(self) -> None:
        res = self.client.get("/outreach/campaigns/non-existent-id")
        self.assertEqual(res.status_code, 404)
        self.assertNotIn("traceback", res.text.lower())
        self.assertNotIn("password", res.text.lower())
        self.assertNotIn("c:\\users", res.text.lower())

    # 6. Audit trail ledger records all events
    def test_06_audit_trail_ledger_integrity(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]

        self.client.patch(f"/outreach/drafts/{draft['id']}", json={
            "subject": "Modified Subject",
            "body_text": "Modified Body",
            "change_summary": "Editing test",
        })
        self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "approver_mary"})
        self.client.post(f"/outreach/drafts/{draft['id']}/simulate-send")

        logs = self.repo.list_audit_logs(limit=50)
        actions = [log["action"] for log in logs]

        self.assertIn("campaign_created", actions)
        self.assertIn("campaign_recipient_added", actions)
        self.assertIn("draft_generated", actions)
        self.assertIn("draft_updated", actions)
        self.assertIn("draft_version_created", actions)
        self.assertIn("draft_approved", actions)
        self.assertIn("outreach_send_simulated", actions)

    # 7. Idempotent approval
    def test_07_idempotent_approval(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]

        r1 = self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "op1"}, headers={"X-Test-Actor": "op1", "X-Test-Role": "admin"})
        self.assertEqual(r1.status_code, 200)

        r2 = self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "op2"}, headers={"X-Test-Actor": "op2", "X-Test-Role": "admin"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["approved_by"], "op1")  # preserved initial approver


if __name__ == "__main__":
    unittest.main()
