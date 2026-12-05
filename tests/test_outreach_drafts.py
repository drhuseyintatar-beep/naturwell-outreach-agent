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
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class OutreachDraftTests(unittest.TestCase):
    """Unit tests for Outreach Draft Generation, Versioning, Approval, Rejection, and Simulation."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "outreach_drafts_test.db")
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

        # Setup Lead and Campaign
        self.lead_id = self.repo.add_lead(LeadInput(
            company_name="Hamburg Patient Travel GmbH",
            website_url="https://hamburg-patient-travel.de",
            market="DE",
            sector="International Patient Coordination",
            contact_email="team@hamburg-patient-travel.de",
            contact_name="Dr. Julia Weber",
            evidence=[Evidence(source_url="https://hamburg-patient-travel.de", excerpt="Patientenbegleitung und Koordination", field="service")],
        ))

        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Hamburg Clinics Campaign",
                market="DE",
                language="de",
                status="draft",
            ),
            lead_ids=[self.lead_id],
        )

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

    # 1. Generate drafts for campaign
    def test_01_generate_drafts_for_campaign(self) -> None:
        res = self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["drafts_generated_count"], 1)
        self.assertEqual(data["recipients_processed"], 1)

        # Verify draft was created
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        self.assertEqual(draft["version"], 1)
        self.assertEqual(draft["status"], "generated")

    # 2. 3 Distinct subject variants generated
    def test_02_subject_variants_generated(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        drafts = self.repo.list_email_drafts(self.campaign_id)
        draft = drafts[0]

        variants = self.client.get(f"/outreach/drafts/{draft['id']}").json()["subject_variants"]
        self.assertEqual(len(variants), 3)
        self.assertEqual(len(set(variants)), 3)
        self.assertIn("Hamburg Patient Travel GmbH", variants[0])

    # 3. Personalization context grounded in evidence
    def test_03_personalization_context_grounding(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        drafts = self.repo.list_email_drafts(self.campaign_id)
        draft_dict = self.client.get(f"/outreach/drafts/{drafts[0]['id']}").json()

        ctx = draft_dict["personalization_context"]
        self.assertEqual(ctx["source"], "verified_website_evidence")
        self.assertIn("Patientenbegleitung und Koordination", ctx["facts"])
        self.assertIn("Patientenbegleitung und Koordination", draft_dict["body_text"])

    # 4. Draft editing and version increments
    def test_04_draft_editing_and_version_increment(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        draft_id = draft["id"]

        # Edit draft subject and body
        patch_res = self.client.patch(f"/outreach/drafts/{draft_id}", json={
            "subject": "Customized Subject Line",
            "body_text": "Customized body copy for testing.",
            "change_summary": "Updated subject and body",
            "actor": "operator_1",
        })
        self.assertEqual(patch_res.status_code, 200)
        data = patch_res.json()
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["status"], "edited")
        self.assertEqual(data["subject"], "Customized Subject Line")

        # Check version history
        vers_res = self.client.get(f"/outreach/drafts/{draft_id}/versions")
        self.assertEqual(vers_res.status_code, 200)
        versions = vers_res.json()
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0]["version"], 1)
        self.assertEqual(versions[1]["version"], 2)
        self.assertEqual(versions[1]["change_summary"], "Updated subject and body")

    # 5. Human approval gate
    def test_05_human_approval_gate(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        draft_id = draft["id"]

        approve_res = self.client.post(f"/outreach/drafts/{draft_id}/approve", json={"actor": "dr_approval_officer"}, headers={"X-Test-Actor": "dr_approval_officer", "X-Test-Role": "admin"})
        self.assertEqual(approve_res.status_code, 200)
        data = approve_res.json()
        self.assertEqual(data["status"], "approved")
        self.assertEqual(data["approved_by"], "dr_approval_officer")
        self.assertIsNotNone(data["approved_at"])

        # Recipient status should be approved
        rec = self.repo.get_campaign_recipient(data["recipient_id"])
        self.assertEqual(rec["status"], "approved")

    # 6. Rejection workflow
    def test_06_rejection_workflow(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        draft_id = draft["id"]

        rej_res = self.client.post(f"/outreach/drafts/{draft_id}/reject", json={
            "actor": "reviewer_bob",
            "reason": "POOR_COPY: Requires formal tone",
        }, headers={"X-Test-Actor": "reviewer_bob", "X-Test-Role": "admin"})
        self.assertEqual(rej_res.status_code, 200)
        data = rej_res.json()
        self.assertEqual(data["status"], "rejected")
        self.assertEqual(data["rejected_by"], "reviewer_bob")
        self.assertEqual(data["rejection_reason"], "POOR_COPY: Requires formal tone")

        # Recipient status is rejected
        rec = self.repo.get_campaign_recipient(data["recipient_id"])
        self.assertEqual(rec["status"], "rejected")

    # 7. Test-mode send simulation
    def test_07_simulate_send_workflow(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        draft_id = draft["id"]

        # Simulation BEFORE approval is rejected
        sim_early = self.client.post(f"/outreach/drafts/{draft_id}/simulate-send")
        self.assertEqual(sim_early.status_code, 400)
        self.assertIn("APPROVAL_REQUIRED", sim_early.json()["detail"])

        # Approve first
        self.client.post(f"/outreach/drafts/{draft_id}/approve", json={"actor": "operator"})

        # Simulation AFTER approval succeeds
        sim_res = self.client.post(f"/outreach/drafts/{draft_id}/simulate-send")
        self.assertEqual(sim_res.status_code, 200)
        data = sim_res.json()
        self.assertTrue(data["simulation"])
        self.assertFalse(data["sent"])
        self.assertEqual(data["recipient"], "team@hamburg-patient-travel.de")
        self.assertTrue(data["message_id"].startswith("sim-"))

        # Verify draft and recipient status
        draft_after = self.repo.get_email_draft(draft_id)
        self.assertEqual(draft_after["status"], "simulated")
        rec_after = self.repo.get_campaign_recipient(draft_after["recipient_id"])
        self.assertEqual(rec_after["status"], "sent_simulated")

    # 8. Bulk simulate approved drafts
    def test_08_bulk_simulate_approved_drafts(self) -> None:
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        self.client.post(f"/outreach/drafts/{draft['id']}/approve", json={"actor": "operator"})

        bulk_res = self.client.post(f"/outreach/campaigns/{self.campaign_id}/simulate-approved")
        self.assertEqual(bulk_res.status_code, 200)
        self.assertEqual(bulk_res.json()["simulated_count"], 1)


if __name__ == "__main__":
    unittest.main()
