from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from naturwell.api import app, set_repository
from naturwell.models import LeadInput, OutreachCampaign
from naturwell.repository import Repository


class IdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_idemp_test_")
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.repo = Repository(self.db_path)
        set_repository(self.repo)
        self.client = TestClient(
            app,
            raise_server_exceptions=False,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

        # Sample data
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Idempotency Test Clinic",
                website_url="https://idemp-clinic.de",
                contact_email="contact@idemp-clinic.de",
                market="DE",
                sector="clinic",
            )
        )
        res_camp = self.client.post("/outreach/campaigns", json={
            "name": "Idemp Campaign",
            "market": "DE",
            "language": "de",
            "lead_ids": [self.lead_id],
        })
        self.assertEqual(res_camp.status_code, 201)
        self.campaign_id = res_camp.json()["id"]
        res_rec = self.client.get(f"/outreach/campaigns/{self.campaign_id}/recipients")
        self.recipient_id = res_rec.json()[0]["id"]
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        res_drafts = self.client.get(f"/outreach/campaigns/{self.campaign_id}/drafts")
        self.draft_id = res_drafts.json()[0]["id"]

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # 1. Idempotent Discovery Run Request
    def test_01_idempotent_discovery_run(self) -> None:
        idemp_key = f"idemp-disc-{uuid4()}"
        headers = {"Idempotency-Key": idemp_key}
        payload = {"adapter_type": "mock", "limit": 2, "query": "idempotency_test"}

        # First request creates run
        res1 = self.client.post("/discovery/run", json=payload, headers=headers)
        self.assertEqual(res1.status_code, 200)
        run_id_1 = res1.json()["run_id"]
        self.assertNotIn("X-Idempotent-Replay", res1.headers)

        # Second request replays identical response with replay header
        res2 = self.client.post("/discovery/run", json=payload, headers=headers)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(res2.json()["run_id"], run_id_1)

    # 2. Idempotent Draft Approval
    def test_02_idempotent_draft_approval(self) -> None:
        idemp_key = f"idemp-appr-{uuid4()}"
        headers = {"Idempotency-Key": idemp_key, "X-User-Role": "reviewer"}

        # First call approves
        res1 = self.client.post(f"/outreach/drafts/{self.draft_id}/approve", headers=headers)
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.json()["status"], "approved")

        # Second call returns cached response
        res2 = self.client.post(f"/outreach/drafts/{self.draft_id}/approve", headers=headers)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(res2.json()["id"], self.draft_id)

    # 3. Idempotent Simulation Send
    def test_03_idempotent_simulation_send(self) -> None:
        # First approve draft
        self.repo.approve_email_draft(self.draft_id, actor="reviewer_1")

        idemp_key = f"idemp-sim-{uuid4()}"
        headers = {"Idempotency-Key": idemp_key, "X-User-Role": "reviewer"}

        res1 = self.client.post(f"/outreach/drafts/{self.draft_id}/simulate-send", headers=headers)
        self.assertEqual(res1.status_code, 200)
        self.assertTrue(res1.json()["simulation"])

        res2 = self.client.post(f"/outreach/drafts/{self.draft_id}/simulate-send", headers=headers)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(res2.json()["message_id"], res1.json()["message_id"])


if __name__ == "__main__":
    unittest.main()
