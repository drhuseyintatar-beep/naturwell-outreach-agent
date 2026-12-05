from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.ai_validation import validate_generated_draft
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class AIValidationTests(unittest.TestCase):
    """Deterministic unit tests for AI Hallucination Guard & Fact Verification."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "ai_validation_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(database_path=self.db_path, test_mode=True, require_human_approval=True)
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

        self.lead = LeadInput(
            company_name="Köln Care GmbH",
            website_url="https://koeln-care.de",
            market="DE",
            sector="Patient Coordination",
            contact_email="kontakt@koeln-care.de",
            contact_name="Claudia Schmidt",
            evidence=[Evidence(source_url="https://koeln-care.de", excerpt="Ambulante Nachsorge für internationale Patienten", field="service")],
        )
        self.lead_id = self.repo.add_lead(self.lead)

        self.campaign = OutreachCampaign(
            id=str(uuid4()),
            name="Cologne Medical Partners",
            market="DE",
            language="de",
            status="draft",
        )
        self.campaign_id = self.repo.create_outreach_campaign(self.campaign, lead_ids=[self.lead_id])

        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.draft_id = drafts[0]["id"]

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

    # 1. Valid draft passes validation
    def test_01_valid_grounded_draft_passes(self) -> None:
        valid_body = (
            "Sehr geehrte Frau Claudia Schmidt,\n\n"
            "wir haben mit großem Interesse gesehen, dass Köln Care GmbH 'Ambulante Nachsorge für internationale Patienten' anbietet.\n\n"
            "Naturwell Healthcare unterstützt Sie gerne mit maßgeschneiderten Lösungen.\n\n"
            "Hätten Sie nächste Woche Zeit für ein kurzes, unverbindliches 20-minütiges Kennenlerngespräch?\n\n"
            "Mit freundlichen Grüßen,\nNaturwell Healthcare Team"
        )
        res = validate_generated_draft(
            subject="Partnerschaft Köln Care GmbH",
            body_text=valid_body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertTrue(res.is_valid)
        self.assertEqual(res.validation_status, "passed")
        self.assertEqual(len(res.issues), 0)
        self.assertEqual(res.confidence_score, 1.0)

    # 2. Unsupported person in salutation triggers violation
    def test_02_unsupported_person_in_salutation_detected(self) -> None:
        hallucinated_body = (
            "Sehr geehrter Herr Professor Johannes Müller,\n\n"
            "wir haben von Ihren Leistungen bei Köln Care GmbH gehört."
        )
        res = validate_generated_draft(
            subject="Kooperation",
            body_text=hallucinated_body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertFalse(res.is_valid)
        self.assertEqual(res.validation_status, "failed")
        self.assertTrue(any("UNSUPPORTED_PERSON" in issue for issue in res.issues))

    # 3. Unsupported percentage or numerical metric claim triggers violation
    def test_03_unsupported_numerical_metrics_detected(self) -> None:
        hallucinated_body = (
            "Sehr geehrte Frau Claudia Schmidt,\n\n"
            "wir wissen, dass Sie über 99% Patientenzufriedenheit und 5000 Betten betreuen."
        )
        res = validate_generated_draft(
            subject="Kooperation",
            body_text=hallucinated_body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertFalse(res.is_valid)
        self.assertEqual(res.validation_status, "failed")
        self.assertTrue(any("UNSUPPORTED_METRIC" in issue for issue in res.issues))

    # 4. Standard 20-minute meeting is NOT flagged as unsupported numerical claim
    def test_04_standard_meeting_duration_allowed(self) -> None:
        body = (
            "Sehr geehrte Frau Claudia Schmidt,\n\n"
            "wir möchten Ihnen ein unverbindliches 20-minütiges Kennenlerngespräch vorschlagen."
        )
        res = validate_generated_draft(
            subject="Kennenlernen",
            body_text=body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertTrue(res.is_valid)

    # 5. Unsupported certification / accreditation claim detected
    def test_05_unsupported_credentials_detected(self) -> None:
        hallucinated_body = (
            "Sehr geehrte Frau Claudia Schmidt,\n\n"
            "wir gratulieren Ihnen zur Zertifizierung nach ISO 9001 und dem JCI Gold Standard."
        )
        res = validate_generated_draft(
            subject="Glückwunsch",
            body_text=hallucinated_body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertFalse(res.is_valid)
        self.assertTrue(any("UNSUPPORTED_CREDENTIAL" in issue for issue in res.issues))

    # 6. Unsupported exclusive partnership claim detected
    def test_06_unsupported_partnership_claims_detected(self) -> None:
        hallucinated_body = (
            "Sehr geehrte Frau Claudia Schmidt,\n\n"
            "als exklusiver Partner der Charité Berlin bieten Sie herausragende Services."
        )
        res = validate_generated_draft(
            subject="Partnerschaft",
            body_text=hallucinated_body,
            verified_evidence=self.lead.evidence,
            lead=self.lead,
            campaign=self.campaign,
        )
        self.assertFalse(res.is_valid)
        self.assertTrue(any("UNSUPPORTED_PARTNERSHIP" in issue for issue in res.issues))

    # 7. Endpoint POST /outreach/drafts/{id}/validate updates validation status
    def test_07_validation_endpoint(self) -> None:
        # First inject hallucinated draft text
        self.repo.update_email_draft(
            draft_id=self.draft_id,
            subject="Partnership",
            body_text="Dear Dr. Unknown Stranger, you have 95% market share and ISO 9001 certification.",
            actor="operator",
        )

        res = self.client.post(f"/outreach/drafts/{self.draft_id}/validate")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertFalse(data["is_valid"])
        self.assertEqual(data["validation_status"], "failed")
        self.assertTrue(len(data["issues"]) > 0)

        # Check repository state updated
        draft_in_db = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(draft_in_db["validation_status"], "failed")


if __name__ == "__main__":
    unittest.main()
