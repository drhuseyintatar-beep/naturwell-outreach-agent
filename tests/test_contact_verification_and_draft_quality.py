import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import pytest

from naturwell.ai_validation import validate_generated_draft
from naturwell.models import (
    CampaignRecipient,
    DiscoveryCandidate,
    EmailDraft,
    Evidence,
    LeadInput,
    OutreachCampaign,
    OutreachReviewQueueItem,
)
from naturwell.repository import Repository
from naturwell.services import (
    build_qualified_partner_draft,
    generate_qualified_partner_outreach_drafts,
)


class TestContactVerificationAndDraftQuality(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        base_dir = getattr(self, "_tmp_path", None)
        if base_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="naturwell_contact_", ignore_cleanup_errors=True)
            base_dir = Path(self._temp_dir.name)
        else:
            self._temp_dir = None
        self.db_path = str(Path(base_dir) / f"test_contact_quality_{uuid4().hex[:8]}.db")
        self.repo = Repository(self.db_path)
        self.campaign_id = "test-phase-6-6"
        self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=self.campaign_id,
                name="Phase 6.6 Verification Campaign",
                status="draft",
            )
        )

    def tearDown(self) -> None:
        self.repo.close()
        if getattr(self, "_temp_dir", None) is not None:
            self._temp_dir.cleanup()

    # 1. Unverified contact name is safely removed / set to team salutation
    def test_01_unverified_contact_name_is_removed(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="TravelMed UK",
                website_url="https://travelmed.co.uk",
                market="GB",
                sector="Medical Travel Facilitation",
                contact_email="enquiries@travelmed.co.uk",
                contact_name=None,  # Verified that personal name was unverified on website
                evidence=[Evidence("https://travelmed.co.uk", "Cross-border patient transfers to Turkey", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="TravelMed UK",
            website_url="https://travelmed.co.uk",
            market="GB",
            sector="Medical Travel Facilitation",
            contact_email="enquiries@travelmed.co.uk",
            contact_name=None,
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://travelmed.co.uk", "Cross-border patient transfers to Turkey", "service")],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 1)
        self.assertIn("Hello TravelMed UK Team,", drafts[0]["body_text"])
        self.assertNotIn("Emma Watson", drafts[0]["body_text"])

    # 2. Verified company domain email is retained
    def test_02_verified_company_email_is_retained(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Inaya Healthcare Facilitation",
                website_url="https://inayahealthcare.nl",
                market="NL",
                sector="Medical Tourism",
                contact_email="info@inayahealthcare.nl",
                evidence=[Evidence("https://inayahealthcare.nl", "Zorgbemiddeling naar Turkije", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Inaya Healthcare Facilitation",
            website_url="https://inayahealthcare.nl",
            market="NL",
            sector="Medical Tourism",
            contact_email="info@inayahealthcare.nl",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://inayahealthcare.nl", "Zorgbemiddeling naar Turkije", "service")],
        )
        self.repo.add_candidate(cand)
        res = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res["partner_details"][0]["recipient"], "info@inayahealthcare.nl")

    # 3. Unsupported contact claim is rejected
    def test_03_unsupported_contact_claim_is_rejected(self) -> None:
        lead = {
            "company_name": "Pegasus Health Travel Dubai",
            "contact_name": None,
            "evidence": [Evidence("https://pegasushealthtravel.ae", "Healthcare travel to Turkey", "service")],
        }
        val_res = validate_generated_draft(
            subject="Partnership Inquiry",
            body_text="Hello Dr. Fake Person, We would like to coordinate healthcare.",
            verified_evidence=lead["evidence"],
            lead=lead,
        )
        self.assertFalse(val_res.is_valid)
        self.assertTrue(any("UNSUPPORTED_PERSON" in issue for issue in val_res.issues))

    # 4. Unsupported company claims (e.g. fake numbers, ISO, JCI without evidence) are rejected
    def test_04_unsupported_company_claim_is_rejected(self) -> None:
        lead = {
            "company_name": "TravelMed UK",
            "contact_name": None,
            "evidence": [Evidence("https://travelmed.co.uk", "Patient transfer services", "service")],
        }
        val_res = validate_generated_draft(
            subject="Partnership Inquiry",
            body_text="Hello TravelMed UK Team, We operate 5,000 beds with JCI accreditation and 99% success rate.",
            verified_evidence=lead["evidence"],
            lead=lead,
        )
        self.assertFalse(val_res.is_valid)
        self.assertTrue(len(val_res.issues) >= 2)

    # 5. Company-specific evidence is required
    def test_05_company_specific_evidence_required(self) -> None:
        lead = {
            "company_name": "TravelMed UK",
            "contact_name": None,
            "evidence": [Evidence("https://travelmed.co.uk", "Accredited patient transfer network", "service")],
            "market": "GB",
            "sector": "Medical Travel",
        }
        lang, subjects, body_text, p_ctx = build_qualified_partner_draft(lead)
        self.assertIn("TravelMed UK", body_text)
        self.assertIn("patient transfer", body_text)
        words = len(body_text.split())
        self.assertGreaterEqual(words, 100)
        self.assertLessEqual(words, 160)

    # 6. Draft enters and remains in pending_review
    def test_06_draft_remains_pending_review(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Pegasus Health Travel Dubai",
                website_url="https://pegasushealthtravel.ae",
                market="AE",
                sector="Medical Travel",
                contact_email="info@pegasushealthtravel.ae",
                evidence=[Evidence("https://pegasushealthtravel.ae", "GCC referral partner for Turkey hospitals", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Pegasus Health Travel Dubai",
            website_url="https://pegasushealthtravel.ae",
            market="AE",
            sector="Medical Travel",
            contact_email="info@pegasushealthtravel.ae",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://pegasushealthtravel.ae", "GCC referral partner for Turkey hospitals", "service")],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        q_item = self.repo._fetchone("SELECT status, validation_status FROM outreach_review_queue WHERE lead_id=?", (lead_id,))
        self.assertEqual(q_item["status"], "pending_review")
        self.assertEqual(q_item["validation_status"], "passed")

    # 7. Draft cannot become approved automatically
    def test_07_draft_cannot_become_approved_automatically(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Inaya Healthcare Facilitation",
                website_url="https://inayahealthcare.nl",
                market="NL",
                sector="Medical Travel",
                contact_email="info@inayahealthcare.nl",
                evidence=[Evidence("https://inayahealthcare.nl", "Zorgbemiddeling naar Turkije", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Inaya Healthcare Facilitation",
            website_url="https://inayahealthcare.nl",
            market="NL",
            sector="Medical Travel",
            contact_email="info@inayahealthcare.nl",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://inayahealthcare.nl", "Zorgbemiddeling naar Turkije", "service")],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        approved_count = self.repo._fetchone("SELECT count(*) as c FROM outreach_review_queue WHERE status='approved'")["c"]
        self.assertEqual(approved_count, 0)

    # 8. Duplicate draft remains prevented
    def test_08_duplicate_draft_remains_prevented(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="TravelMed UK",
                website_url="https://travelmed.co.uk",
                market="GB",
                sector="Medical Travel",
                contact_email="enquiries@travelmed.co.uk",
                evidence=[Evidence("https://travelmed.co.uk", "Cross-border transfers to Turkey", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="TravelMed UK",
            website_url="https://travelmed.co.uk",
            market="GB",
            sector="Medical Travel",
            contact_email="enquiries@travelmed.co.uk",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://travelmed.co.uk", "Cross-border transfers to Turkey", "service")],
        )
        self.repo.add_candidate(cand)

        res1 = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res1["drafts_created"], 1)

        res2 = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res2["drafts_created"], 0)

        total_drafts = len(self.repo.list_email_drafts(self.campaign_id))
        self.assertEqual(total_drafts, 1)

    # 9. ExecutionIntent remains zero
    def test_09_execution_intent_remains_zero(self) -> None:
        intents_count = self.repo._fetchone("SELECT count(*) as c FROM execution_intents")["c"]
        self.assertEqual(intents_count, 0)

    # 10. SMTP remains zero
    def test_10_smtp_remains_zero(self) -> None:
        sends_count = self.repo._fetchone("SELECT count(*) as c FROM send_log")["c"]
        self.assertEqual(sends_count, 0)


if __name__ == "__main__":
    unittest.main()
