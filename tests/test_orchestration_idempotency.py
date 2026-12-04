from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.outreach_orchestrator import OutreachOrchestrator
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestOrchestrationIdempotency(unittest.TestCase):
    """Hermetic unit tests for Orchestrator Idempotency and Deduplication."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_idempotency.db")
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

    def test_running_orchestration_twice_does_not_duplicate_recipients_or_queue_items(self):
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Klinik Idempotent",
                website_url="https://www.idempotent-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@idempotent-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="reha service", field="service")],
            )
        )
        self.repo.update_lead_score(lead_id, 80, ["Test score"])
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Idempotent Campaign",
                market="DE",
                language="de",
            )
        )

        # Run 1
        run1 = self.orchestrator.orchestrate(
            campaign_id=camp_id,
            lead_ids=[lead_id],
            is_dry_run=False,
            generate_ai_drafts=True,
        )
        self.assertIn(run1.status, {"completed", "partial"})

        # Run 2 with same inputs
        run2 = self.orchestrator.orchestrate(
            campaign_id=camp_id,
            lead_ids=[lead_id],
            is_dry_run=False,
            generate_ai_drafts=True,
        )
        self.assertIn(run2.status, {"completed", "partial"})

        # Confirm exactly 1 campaign recipient
        recipients = self.repo.list_campaign_recipients(camp_id)
        self.assertEqual(len(recipients), 1)

        # Confirm exactly 1 review queue item
        review_items = self.repo.list_review_queue_items(campaign_id=camp_id)
        self.assertEqual(len(review_items), 1)

    def test_rerun_completes_cleanly_and_increments_duplicate_recipients_counter(self):
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Klinik Duplicate Counter",
                website_url="https://www.dup-counter-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@dup-counter-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="reha service", field="service")],
            )
        )
        self.repo.update_lead_score(lead_id, 85, ["Test score"])
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Duplicate Counter Campaign",
                market="DE",
                language="de",
            )
        )

        run1 = self.orchestrator.orchestrate(campaign_id=camp_id, lead_ids=[lead_id], is_dry_run=False)
        self.assertEqual(run1.status, "completed")
        self.assertEqual(run1.metrics["recipients_created"], 1)

        run2 = self.orchestrator.orchestrate(campaign_id=camp_id, lead_ids=[lead_id], is_dry_run=False)
        self.assertEqual(run2.status, "completed")
        self.assertEqual(run2.metrics["duplicate_recipients"], 1)
        self.assertEqual(run2.metrics["recipients_created"], 0)


if __name__ == "__main__":
    unittest.main()
