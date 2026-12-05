from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryCandidate, Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class OutreachCampaignTests(unittest.TestCase):
    """Unit tests for Outreach Campaigns, Recipients, and State Machine Transitions."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "outreach_campaigns_test.db")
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

        # Helper to create a valid Lead
        self.lead_id1 = self.repo.add_lead(LeadInput(
            company_name="Bavaria Medical Care GmbH",
            website_url="https://bavaria-medical-care.de",
            market="DE",
            sector="International Patient Coordination",
            contact_email="info@bavaria-medical-care.de",
            contact_name="Dr. Hans Müller",
            evidence=[Evidence(source_url="https://bavaria-medical-care.de", excerpt="Patientenbetreuung Deutschland", field="service")],
        ))

        self.lead_id2 = self.repo.add_lead(LeadInput(
            company_name="Berlin Health Travel AG",
            website_url="https://berlin-health-travel.de",
            market="DE",
            sector="Medical Tourism",
            contact_email="contact@berlin-health-travel.de",
            contact_name="Frau Anna Schmidt",
            evidence=[Evidence(source_url="https://berlin-health-travel.de", excerpt="Medizinische Reiseberatung", field="service")],
        ))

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

    # 1. Create campaign with valid leads
    def test_01_create_campaign_success(self) -> None:
        res = self.client.post("/outreach/campaigns", json={
            "name": "Q3 German Clinics Outreach",
            "description": "Targeting patient coordinators in Germany",
            "market": "DE",
            "language": "de",
            "lead_ids": [self.lead_id1, self.lead_id2],
        })
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual(data["name"], "Q3 German Clinics Outreach")
        self.assertEqual(data["status"], "draft")
        self.assertEqual(data["market"], "DE")

        # Verify recipients were created
        recipients = self.repo.list_campaign_recipients(data["id"])
        self.assertEqual(len(recipients), 2)
        self.assertEqual(recipients[0]["status"], "queued")

    # 2. List campaigns
    def test_02_list_campaigns(self) -> None:
        self.client.post("/outreach/campaigns", json={
            "name": "Campaign Alpha",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        self.client.post("/outreach/campaigns", json={
            "name": "Campaign Beta",
            "market": "DE",
            "lead_ids": [self.lead_id2],
        })
        res = self.client.get("/outreach/campaigns")
        self.assertEqual(res.status_code, 200)
        camps = res.json()
        self.assertEqual(len(camps), 2)

    # 3. Get campaign by ID
    def test_03_get_campaign_by_id(self) -> None:
        create_res = self.client.post("/outreach/campaigns", json={
            "name": "Single Campaign",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        cid = create_res.json()["id"]
        res = self.client.get(f"/outreach/campaigns/{cid}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["name"], "Single Campaign")

    # 4. Update campaign metadata
    def test_04_update_campaign_metadata(self) -> None:
        create_res = self.client.post("/outreach/campaigns", json={
            "name": "Old Name",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        cid = create_res.json()["id"]
        patch_res = self.client.patch(f"/outreach/campaigns/{cid}", json={
            "name": "New Updated Name",
            "description": "Updated description",
        })
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["name"], "New Updated Name")
        self.assertEqual(patch_res.json()["description"], "Updated description")

    # 5. Campaign state machine transitions
    def test_05_campaign_state_machine_valid_transitions(self) -> None:
        create_res = self.client.post("/outreach/campaigns", json={
            "name": "Workflow Campaign",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        cid = create_res.json()["id"]

        # draft -> review
        r1 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "review"})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["status"], "review")

        # review -> approved
        r2 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "approved", "actor": "director"}, headers={"X-Test-Actor": "director", "X-Test-Role": "admin"})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "approved")
        self.assertEqual(r2.json()["approved_by"], "director")

        # approved -> running
        r3 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "running"})
        self.assertEqual(r3.status_code, 200)

        # running -> paused
        r4 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "paused"})
        self.assertEqual(r4.status_code, 200)

        # paused -> running
        r5 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "running"})
        self.assertEqual(r5.status_code, 200)

        # running -> completed
        r6 = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "completed"})
        self.assertEqual(r6.status_code, 200)

    # 6. Invalid transition rejected
    def test_06_invalid_campaign_transition_rejected(self) -> None:
        create_res = self.client.post("/outreach/campaigns", json={
            "name": "Invalid Transition Camp",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        cid = create_res.json()["id"]

        # draft -> completed is invalid
        r = self.client.post(f"/outreach/campaigns/{cid}/status", json={"status": "completed"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("INVALID_CAMPAIGN_STATUS_TRANSITION", r.json()["detail"])

    # 7. Campaign summary aggregations
    def test_07_campaign_summary(self) -> None:
        create_res = self.client.post("/outreach/campaigns", json={
            "name": "Summary Camp",
            "market": "DE",
            "lead_ids": [self.lead_id1, self.lead_id2],
        })
        cid = create_res.json()["id"]
        res = self.client.get(f"/outreach/campaigns/{cid}/summary")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total_recipients"], 2)
        self.assertEqual(data["queued"], 2)

    # 8. Duplicate lead in same campaign request rejected
    def test_08_duplicate_lead_in_campaign_rejected(self) -> None:
        res = self.client.post("/outreach/campaigns", json={
            "name": "Duplicate Lead Camp",
            "market": "DE",
            "lead_ids": [self.lead_id1, self.lead_id1],
        })
        self.assertEqual(res.status_code, 409)

    # 9. Non-existent lead rejected
    def test_09_non_existent_lead_rejected(self) -> None:
        res = self.client.post("/outreach/campaigns", json={
            "name": "Missing Lead Camp",
            "market": "DE",
            "lead_ids": ["non-existent-lead-999"],
        })
        self.assertEqual(res.status_code, 404)

    # 10. Direct candidate ID rejected
    def test_10_direct_candidate_id_rejected(self) -> None:
        cand_id = self.repo.add_candidate(DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Raw Candidate GmbH",
            website_url="https://raw-candidate.de",
            market="DE",
            sector="Healthcare",
            discovered_at="2026-08-14T00:00:00Z",
            created_at="2026-08-14T00:00:00Z",
        ))
        res = self.client.post("/outreach/campaigns", json={
            "name": "Raw Candidate Camp",
            "market": "DE",
            "lead_ids": [cand_id],
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT", res.json()["detail"])

    # 11. Suppressed lead in campaign rejected
    def test_11_suppressed_lead_rejected(self) -> None:
        self.repo.add_suppression("info@bavaria-medical-care.de", "opt_out")
        res = self.client.post("/outreach/campaigns", json={
            "name": "Suppressed Camp",
            "market": "DE",
            "lead_ids": [self.lead_id1],
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("RECIPIENT_SUPPRESSED", res.json()["detail"])


if __name__ == "__main__":
    unittest.main()
