from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from uuid import uuid4

import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.models import Evidence, LeadInput, OutreachCampaign, OutreachReviewQueueItem, CampaignRecipient, EmailDraft
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestReviewQueue(unittest.TestCase):
    """Hermetic unit tests for Human Review Queue."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_review_queue.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        set_repository(self.repo)

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.reviewer_headers = {
            "X-Actor-Role": Role.REVIEWER.value,
            "X-Actor-Id": "reviewer-1",
        }
        self.client = TestClient(app)

    def tearDown(self):
        registry.reset_all_circuits()
        set_repository(self.orig_repo)
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def _setup_lead_campaign_draft(self, validation_status: str = "passed"):
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Review Klinik",
                website_url="https://www.review-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@review-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="reha service", field="service")],
            )
        )
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Review Campaign",
                market="DE",
                language="de",
            )
        )
        rec_id = str(uuid4())
        rec_obj = CampaignRecipient(
            id=rec_id,
            campaign_id=camp_id,
            lead_id=lead_id,
            email="kontakt@review-klinik.de",
            company_name="Review Klinik",
            contact_name=None,
            status="queued"
        )
        self.repo.add_campaign_recipient(rec_obj)
        dr_id = str(uuid4())
        draft_obj = EmailDraft(
            id=dr_id,
            campaign_id=camp_id,
            recipient_id=rec_id,
            lead_id=lead_id,
            subject="Outreach Inquiry",
            body_text="Email body text",
            language="de",
            status="generated",
            validation_status="passed",
        )
        self.repo.create_email_draft(draft_obj)
        draft_id = dr_id
        if validation_status != "passed":
            conn = self.repo._connection
            cursor = conn.cursor()
            cursor.execute("UPDATE email_drafts SET validation_status = ? WHERE id = ?", (validation_status, draft_id))
            conn.commit()

        q_item = OutreachReviewQueueItem(
            id="item-1",
            draft_id=draft_id,
            campaign_id=camp_id,
            recipient_id=rec_id,
            lead_id=lead_id,
            priority_score=85,
            priority_band="A",
            status="pending_review" if validation_status == "passed" else "validation_failed",
            validation_status=validation_status,
        )
        self.repo.create_review_queue_item(q_item)
        return lead_id, camp_id, rec_id, draft_id, "item-1"

    def test_approve_review_queue_item_advances_state_without_sending(self):
        lead_id, camp_id, rec_id, draft_id, item_id = self._setup_lead_campaign_draft("passed")

        resp = self.client.post(
            f"/outreach/review-queue/{item_id}/approve",
            json={"reason": "Verified perfect German phrasing"},
            headers=self.reviewer_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "approved")

        # Verify draft is approved in DB
        draft = dict(self.repo.get_email_draft(draft_id))
        self.assertEqual(draft["status"], "approved")

        # Verify SMTP send was ZERO
        logs = self.repo.list_send_logs()
        self.assertEqual(len(logs), 0)

    def test_approve_blocked_if_hallucination_validation_failed(self):
        lead_id, camp_id, rec_id, draft_id, item_id = self._setup_lead_campaign_draft("failed")

        resp = self.client.post(
            f"/outreach/review-queue/{item_id}/approve",
            json={"reason": "Trying to bypass"},
            headers=self.reviewer_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("CANNOT_APPROVE_UNVALIDATED_DRAFT", resp.json()["detail"])

    def test_reject_review_queue_item(self):
        lead_id, camp_id, rec_id, draft_id, item_id = self._setup_lead_campaign_draft("passed")

        resp = self.client.post(
            f"/outreach/review-queue/{item_id}/reject",
            json={"reason": "Unsuitable tone for enterprise partner"},
            headers=self.reviewer_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "rejected")

        draft = dict(self.repo.get_email_draft(draft_id))
        self.assertEqual(draft["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
