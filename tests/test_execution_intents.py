import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from naturwell.models import Evidence, LeadInput, OutreachCampaign, CampaignRecipient, EmailDraft, ExecutionIntent
from naturwell.repository import Repository
from naturwell.config import Settings


class TestExecutionIntents(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_exec_intents.db")
        self.repo = Repository(self.db_path)

        # Setup standard mock rows for foreign key constraints
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Test Co",
                website_url="https://test.com",
                market="DE",
                sector="reha",
                contact_email="test@test.com",
                evidence=[Evidence(source_url="http://1", excerpt="service", field="service")],
            )
        )

        self.campaign_id = str(uuid4())
        self.recipient_id = str(uuid4())
        self.draft_id = str(uuid4())

        self.repo._write(
            "INSERT INTO outreach_campaigns (id, name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (self.campaign_id, "Test Camp", "running", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )
        self.repo._write(
            "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.recipient_id, self.campaign_id, self.lead_id, "test@test.com", "Test Co", "queued", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )
        self.repo._write(
            "INSERT INTO email_drafts (id, campaign_id, recipient_id, lead_id, subject, body_text, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.draft_id, self.campaign_id, self.recipient_id, self.lead_id, "Hello", "Body", "approved", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )

    def tearDown(self):
        self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_create_and_get_intent(self):
        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            draft_id=self.draft_id,
            approval_id="app-123",
            created_at="2026-08-15T12:00:00Z",
            status="created",
            policy_version="v1",
            eligibility_snapshot={"eligible": True},
            simulation_only=True,
            provider="mock",
            idempotency_key="key-abc",
        )
        iid = self.repo.create_execution_intent(intent)
        row = self.repo.get_execution_intent(iid)
        self.assertEqual(row["id"], iid)
        self.assertEqual(row["status"], "created")
        self.assertEqual(row["idempotency_key"], "key-abc")

    def test_state_transitions(self):
        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            draft_id=self.draft_id,
            approval_id=None,
            created_at="2026-08-15T12:00:00Z",
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=True,
            provider="mock",
        )
        iid = self.repo.create_execution_intent(intent)

        # Transition created -> eligible (allowed)
        self.repo.update_execution_intent_status(iid, "eligible")
        row = self.repo.get_execution_intent(iid)
        self.assertEqual(row["status"], "eligible")

        # Transition eligible -> simulated (allowed)
        self.repo.update_execution_intent_status(iid, "simulated")
        row = self.repo.get_execution_intent(iid)
        self.assertEqual(row["status"], "simulated")

        # Transition simulated -> eligible (prohibited - simulated is terminal)
        with self.assertRaises(ValueError):
            self.repo.update_execution_intent_status(iid, "eligible")

    def test_invalid_initial_transitions(self):
        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            draft_id=self.draft_id,
            approval_id=None,
            created_at="2026-08-15T12:00:00Z",
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=True,
            provider="mock",
        )
        iid = self.repo.create_execution_intent(intent)

        # created -> simulated is not allowed directly
        with self.assertRaises(ValueError):
            self.repo.update_execution_intent_status(iid, "simulated")
