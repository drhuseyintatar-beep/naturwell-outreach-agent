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


class TestExecutionSafety(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_exec_safety.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        set_repository(self.repo)

        # Setup standard rows
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Safety Klinik",
                website_url="https://www.safety-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@safety-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="service", field="service")],
            )
        )
        self.camp = OutreachCampaign(
            id=str(uuid4()),
            name="Safety Campaign",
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

    def tearDown(self):
        set_repository(self.orig_repo)
        self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_execute_blocked_by_global_disabled(self):
        # Disable execution in settings
        api_module.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=False,  # disabled!
            outreach_send_kill_switch=False,
        )

        resp = self.client.post(
            "/outreach/execution/execute",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"], "EXECUTION_DISABLED")

    def test_execute_blocked_by_global_kill_switch(self):
        # Enable execution but keep kill switch active
        api_module.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=True,  # active!
        )

        resp = self.client.post(
            "/outreach/execution/execute",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["detail"], "SEND_KILL_SWITCH_ACTIVE")
