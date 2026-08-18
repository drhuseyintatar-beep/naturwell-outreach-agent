import gc
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import uuid4

from naturwell.models import Evidence, LeadInput, OutreachCampaign, CampaignRecipient, EmailDraft, ExecutionIntent
from naturwell.repository import Repository
from naturwell.config import Settings
from naturwell.execution_governance import ExecutionEligibilityEngine


class TestExecutionRateLimit(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_exec_rate.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        self.engine = ExecutionEligibilityEngine(self.repo, self.settings)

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
            "INSERT INTO outreach_campaigns (id, name, status, execution_enabled, send_kill_switch, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.campaign_id, "Test Camp", "running", 1, 0, "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )
        self.repo._write(
            "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.recipient_id, self.campaign_id, self.lead_id, "test@test.com", "Test Co", "queued", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )
        self.repo._write(
            """
            INSERT INTO email_drafts (
                id, campaign_id, recipient_id, lead_id, subject, body_text, language, status,
                validation_status, approved_by, approved_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.draft_id, self.campaign_id, self.recipient_id, self.lead_id, "Hello", "Body", "de", "approved", "passed", "operator", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )

    def tearDown(self):
        self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_recipient_cooldown(self):
        # Insert a simulated intent for the same recipient
        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            draft_id=self.draft_id,
            approval_id=None,
            created_at=datetime.now(timezone.utc).isoformat(),
            status="simulated",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=True,
            provider="mock",
        )
        self.repo.create_execution_intent(intent)

        # Check eligibility - must be blocked by RECIPIENT_COOLDOWN_ACTIVE
        res = self.engine.check_eligibility(self.draft_id)
        self.assertFalse(res.eligible)
        self.assertIn("RECIPIENT_COOLDOWN_ACTIVE", res.blocking_reasons)

    def test_campaign_rate_limit(self):
        # Mock 10 execution intents in last 60 seconds for this campaign
        now_ts = datetime.now(timezone.utc).isoformat()
        for i in range(10):
            # Insert separate lead and recipient each to avoid constraints
            lead_id = f"lead-rate-{i}"
            self.repo._write(
                "INSERT INTO leads (id, company_name, website_url, website_key, market, sector, contact_email, website_languages, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (lead_id, f"Company {i}", f"https://co{i}.com", f"key-{i}", "DE", "reha", f"rate{i}@test.com", "de", "[]", now_ts)
            )
            rec_id = f"recipient-rate-{i}"
            self.repo._write(
                "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rec_id, self.campaign_id, lead_id, f"rate{i}@test.com", f"Company {i}", "queued", now_ts, now_ts)
            )
            intent = ExecutionIntent(
                id=str(uuid4()),
                campaign_id=self.campaign_id,
                recipient_id=rec_id,
                draft_id=self.draft_id,
                approval_id=None,
                created_at=now_ts,
                status="simulated",
                policy_version="v1",
                eligibility_snapshot={},
                simulation_only=True,
                provider="mock",
            )
            self.repo.create_execution_intent(intent)

        res = self.engine.check_eligibility(self.draft_id)
        self.assertFalse(res.eligible)
        self.assertIn("CAMPAIGN_RATE_LIMIT_EXCEEDED", res.blocking_reasons)

    def test_global_rate_limit(self):
        # Mock 100 execution intents in last 60 seconds globally (using different campaigns and recipients)
        now_ts = datetime.now(timezone.utc).isoformat()
        for i in range(100):
            camp_id = f"campaign-rate-{i}"
            rec_id = f"recipient-rate-{i}"
            self.repo._write(
                "INSERT INTO outreach_campaigns (id, name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (camp_id, f"Camp {i}", "running", now_ts, now_ts)
            )
            self.repo._write(
                "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rec_id, camp_id, self.lead_id, f"rate{i}@test.com", "Test Co", "queued", now_ts, now_ts)
            )
            intent = ExecutionIntent(
                id=str(uuid4()),
                campaign_id=camp_id,
                recipient_id=rec_id,
                draft_id=self.draft_id,
                approval_id=None,
                created_at=now_ts,
                status="simulated",
                policy_version="v1",
                eligibility_snapshot={},
                simulation_only=True,
                provider="mock",
            )
            self.repo.create_execution_intent(intent)

        res = self.engine.check_eligibility(self.draft_id)
        self.assertFalse(res.eligible)
        self.assertIn("GLOBAL_RATE_LIMIT_EXCEEDED", res.blocking_reasons)
