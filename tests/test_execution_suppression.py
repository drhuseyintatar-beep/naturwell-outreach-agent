import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.models import Evidence, LeadInput, OutreachCampaign, CampaignRecipient, EmailDraft, ExecutionIntent
from naturwell.repository import Repository
from naturwell.config import Settings
from naturwell.auth import Role


class TestExecutionSuppression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_exec_suppression.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        set_repository(self.repo)

        # Setup standard rows
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Suppressed Klinik",
                website_url="https://www.suppressed-klinik.de",
                market="DE",
                sector="reha",
                contact_email="optout@suppressed-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="service", field="service")],
            )
        )
        self.camp = OutreachCampaign(
            id=str(uuid4()),
            name="Suppression Campaign",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        self.repo.create_outreach_campaign(self.camp, [self.lead_id])
        recs = self.repo.list_campaign_recipients(self.camp.id)
        self.rec_id = recs[0]["id"]

        self.draft_id = str(uuid4())
        self.repo._write(
            """
            INSERT INTO email_drafts (
                id, campaign_id, recipient_id, lead_id, subject, body_text, language, status,
                validation_status, approved_by, approved_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.draft_id, self.camp.id, self.rec_id, self.lead_id, "Subject", "Body text", "de", "approved", "passed", "operator", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.client = TestClient(app)

        api_module.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )

    def tearDown(self):
        set_repository(self.orig_repo)
        self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_suppressed_recipient_blocks_simulation(self):
        # 1. Verify initially eligible
        resp = self.client.post(
            "/outreach/execution/simulate",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["eligibility"])

        # 2. Add email to suppression
        self.repo.add_suppression("optout@suppressed-klinik.de", "operator", "opt-out request")

        # 3. Simulate again - must be blocked by SUPPRESSION_ACTIVE
        resp2 = self.client.post(
            "/outreach/execution/simulate",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertFalse(resp2.json()["eligibility"])
        self.assertIn("SUPPRESSION_ACTIVE", resp2.json()["blocking_reasons"])

    def test_suppressed_recipient_blocks_execute(self):
        # 1. Verify initially eligible via simulation
        resp = self.client.post(
            "/outreach/execution/simulate",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["eligibility"])

        # 2. Add email to suppression
        self.repo.add_suppression("optout@suppressed-klinik.de", "operator", "opt-out request")

        # 3. Execute - must return 400 with SUPPRESSION_ACTIVE
        resp2 = self.client.post(
            "/outreach/execution/execute",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp2.status_code, 400)
        self.assertEqual(resp2.json()["detail"], "SUPPRESSION_ACTIVE")
