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


if __name__ == "__main__":
    unittest.main()
