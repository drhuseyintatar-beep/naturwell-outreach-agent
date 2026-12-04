from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.outreach_orchestrator import OutreachOrchestrator
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestOutreachOrchestrator(unittest.TestCase):
    """Hermetic unit tests for OutreachOrchestrator."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_orchestrator.db")
        self.repo = Repository(self.db_path)
        self.orchestrator = OutreachOrchestrator(self.repo)

    def tearDown(self):
        registry.reset_all_circuits()
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_dry_run_produces_no_db_mutations_or_external_calls(self):
        # Seed 1 lead
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Klinik DryRun",
                website_url="https://www.dryrun-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@dryrun-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="reha service", field="service")],
            )
        )
        self.repo.update_lead_score(lead_id, 80, ["Test score"])
        # Create campaign
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Test Dry Run Campaign",
                market="DE",
                language="de",
            )
        )

        run = self.orchestrator.orchestrate(
            campaign_id=camp_id,
            lead_ids=[lead_id],
            is_dry_run=True,
            generate_ai_drafts=True,
        )

        self.assertEqual(run.status, "completed")
        self.assertTrue(run.is_dry_run)
        self.assertEqual(run.metrics["recipients_created"], 1)

        # Confirm 0 recipients in DB
        recipients = self.repo.list_campaign_recipients(camp_id)
        self.assertEqual(len(recipients), 0)

        # Confirm 0 review queue items in DB
        review_items = self.repo.list_review_queue_items()
        self.assertEqual(len(review_items), 0)

        # Confirm 0 orchestration runs in DB
        db_runs = self.repo.list_orchestration_runs()
        self.assertEqual(len(db_runs), 0)

    def test_real_orchestration_creates_recipients_drafts_and_review_items(self):
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Klinik Real",
                website_url="https://www.real-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@real-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="reha service", field="service")],
            )
        )
        self.repo.update_lead_score(lead_id, 80, ["Test score"])
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Test Real Campaign",
                market="DE",
                language="de",
            )
        )

        run = self.orchestrator.orchestrate(
            campaign_id=camp_id,
            lead_ids=[lead_id],
            is_dry_run=False,
            generate_ai_drafts=True,
        )

        self.assertIn(run.status, {"completed", "partial"})
        self.assertFalse(run.is_dry_run)

        # Check that recipient was created in DB
        recipients = self.repo.list_campaign_recipients(camp_id)
        self.assertEqual(len(recipients), 1)

        # Check that review queue item was created
        review_items = self.repo.list_review_queue_items(campaign_id=camp_id)
        self.assertEqual(len(review_items), 1)
        self.assertEqual(review_items[0]["lead_id"], lead_id)
        self.assertEqual(review_items[0]["status"], "pending_review")

        # Check orchestration run was saved in DB
        saved_run = self.repo.get_orchestration_run(run.id)
        self.assertIsNotNone(saved_run)

    def test_terminal_state_immutability(self):
        with self.assertRaises(ValueError) as ctx:
            self.orchestrator.validate_transition("completed", "running")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.orchestrator.validate_transition("failed", "completed")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

    def test_save_orchestrated_lead_succeeds_on_fresh_and_legacy_migrated_db(self):
        import sqlite3
        from naturwell.models import CampaignRecipient, EmailDraft, OutreachReviewQueueItem

        # 1. Fresh DB
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Orchestrated Atomic GmbH",
                website_url="https://atomic-partner.de",
                market="DE",
                sector="Patient Coordination",
                contact_email="kontakt@atomic-partner.de",
                contact_name="Herr Lukas Braun",
                evidence=[Evidence("https://atomic-partner.de", "Patientenvermittlung", "service")],
            )
        )
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(id=str(uuid4()), name="Atomic Save Camp", market="DE", language="de")
        )
        rec = CampaignRecipient(
            id=str(uuid4()),
            campaign_id=camp_id,
            lead_id=lead_id,
            email="kontakt@atomic-partner.de",
            company_name="Orchestrated Atomic GmbH",
            contact_name="Herr Lukas Braun",
            status="review",
        )
        draft = EmailDraft(
            id=str(uuid4()),
            campaign_id=camp_id,
            recipient_id=rec.id,
            lead_id=lead_id,
            subject="Kooperationsanfrage",
            subject_variants=["Kooperationsanfrage", "Variante 2"],
            selected_subject="Kooperationsanfrage",
            body_text="Guten Tag Herr Lukas Braun, ...",
            language="de",
            personalization_context={"VERIFIED_FACTS": ["Patientenvermittlung"]},
            status="generated",
            version=1,
        )
        q_item = OutreachReviewQueueItem(
            id=str(uuid4()),
            draft_id=draft.id,
            campaign_id=camp_id,
            recipient_id=rec.id,
            lead_id=lead_id,
            priority_score=88,
            priority_band="A",
            status="pending_review",
            validation_status="passed",
            validation_issues=[],
            assigned_to="reviewer_1",
        )

        self.repo.save_orchestrated_lead(rec, draft, q_item)

        saved_rec = self.repo.get_campaign_recipient(rec.id)
        self.assertEqual(saved_rec["email"], "kontakt@atomic-partner.de")
        saved_draft = self.repo.get_email_draft(draft.id)
        self.assertEqual(saved_draft["version"], 1)
        self.assertEqual(saved_draft["selected_subject"], "Kooperationsanfrage")
        versions = self.repo.list_email_draft_versions(draft.id)
        self.assertEqual(len(versions), 1)
        saved_q = self.repo.get_review_queue_item(q_item.id)
        self.assertEqual(saved_q["priority_score"], 88)
        self.assertEqual(saved_q["assigned_to"], "reviewer_1")

        # 2. Legacy pre-Phase-5.0/6.1 SQLite DB upgraded via _migrate()
        legacy_db_path = str(Path(self.temp.name) / "legacy_pre_v6.db")
        raw_conn = sqlite3.connect(legacy_db_path)
        raw_conn.executescript(
            """
            CREATE TABLE leads (
                id TEXT PRIMARY KEY,
                company_name TEXT NOT NULL,
                website_url TEXT NOT NULL,
                website_key TEXT NOT NULL UNIQUE,
                market TEXT NOT NULL,
                sector TEXT NOT NULL,
                contact_email TEXT,
                contact_name TEXT,
                website_languages TEXT NOT NULL,
                audience_language TEXT,
                evidence TEXT NOT NULL,
                score INTEGER,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE TABLE outreach_campaigns (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT,
                market TEXT NOT NULL DEFAULT 'DE',
                language TEXT NOT NULL DEFAULT 'de',
                status TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT 'operator',
                approved_at TEXT,
                approved_by TEXT
            );
            CREATE TABLE campaign_recipients (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                lead_id TEXT NOT NULL,
                email TEXT NOT NULL,
                company_name TEXT NOT NULL,
                contact_name TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_error TEXT
            );
            CREATE TABLE email_drafts (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                recipient_id TEXT NOT NULL UNIQUE,
                lead_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                subject_variants TEXT NOT NULL DEFAULT '[]',
                selected_subject TEXT,
                body_text TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'de',
                personalization_context TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'generated',
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                approved_at TEXT,
                approved_by TEXT,
                rejected_at TEXT,
                rejected_by TEXT,
                rejection_reason TEXT
            );
            """
        )
        raw_conn.close()

        upgraded_repo = Repository(legacy_db_path)
        try:
            l_id = upgraded_repo.add_lead(
                LeadInput(
                    company_name="Legacy Upgraded GmbH",
                    website_url="https://legacy-upgraded.de",
                    market="DE",
                    sector="Reha",
                    contact_email="info@legacy-upgraded.de",
                    evidence=[Evidence("https://legacy-upgraded.de", "Reha", "service")],
                )
            )
            c_id = upgraded_repo.create_outreach_campaign(
                OutreachCampaign(id=str(uuid4()), name="Legacy Upgraded Camp", market="DE", language="de")
            )
            r2 = CampaignRecipient(
                id=str(uuid4()),
                campaign_id=c_id,
                lead_id=l_id,
                email="info@legacy-upgraded.de",
                company_name="Legacy Upgraded GmbH",
                status="review",
            )
            d2 = EmailDraft(
                id=str(uuid4()),
                campaign_id=c_id,
                recipient_id=r2.id,
                lead_id=l_id,
                subject="Legacy Sub",
                body_text="Legacy Body",
                language="de",
                status="generated",
                version=1,
            )
            q2 = OutreachReviewQueueItem(
                id=str(uuid4()),
                draft_id=d2.id,
                campaign_id=c_id,
                recipient_id=r2.id,
                lead_id=l_id,
                priority_score=75,
                priority_band="B",
                status="pending_review",
                validation_status="passed",
                validation_issues=[],
            )
            upgraded_repo.save_orchestrated_lead(r2, d2, q2)
            self.assertEqual(upgraded_repo.get_email_draft(d2.id)["version"], 1)
            self.assertEqual(upgraded_repo.get_review_queue_item(q2.id)["priority_band"], "B")
        finally:
            upgraded_repo.close()

    def test_orchestrate_without_campaign_id_fails_explicitly_instead_of_silent_skip(self):
        from fastapi.testclient import TestClient
        import naturwell.api as api_module

        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="No Campaign Skip Test GmbH",
                website_url="https://no-camp-skip.de",
                market="DE",
                sector="Rehabilitation",
                contact_email="kontakt@no-camp-skip.de",
                evidence=[Evidence("https://no-camp-skip.de", "Reha", "service")],
            )
        )
        self.repo.update_lead_score(lead_id, 85, ["Qualified"])

        # 1. Direct orchestrator call without campaign_id must raise ValueError (not silently skip)
        with self.assertRaises(ValueError) as ctx:
            self.orchestrator.orchestrate(campaign_id=None, lead_ids=[lead_id], is_dry_run=False)
        self.assertIn("CAMPAIGN_ID_REQUIRED", str(ctx.exception))

        # 2. API endpoints must return 400 CAMPAIGN_ID_REQUIRED when campaign_id is omitted/blank
        orig_repo = api_module.repo
        api_module.set_repository(self.repo)
        client = TestClient(api_module.app)
        headers = {"X-Actor-Role": "operator", "X-Actor-Name": "op_1"}
        try:
            res_real = client.post("/outreach/orchestrate", json={"lead_ids": [lead_id]}, headers=headers)
            self.assertEqual(res_real.status_code, 400)
            self.assertIn("CAMPAIGN_ID_REQUIRED", res_real.json()["detail"])

            res_dry = client.post("/outreach/orchestrate/dry-run", json={"lead_ids": [lead_id]}, headers=headers)
            self.assertEqual(res_dry.status_code, 400)
            self.assertIn("CAMPAIGN_ID_REQUIRED", res_dry.json()["detail"])

            res_missing = client.post(
                "/outreach/orchestrate",
                json={"campaign_id": "missing-campaign-id", "lead_ids": [lead_id]},
                headers=headers,
            )
            self.assertEqual(res_missing.status_code, 404)
            self.assertIn("CAMPAIGN_NOT_FOUND", res_missing.json()["detail"])
        finally:
            api_module.set_repository(orig_repo)


if __name__ == "__main__":
    unittest.main()
