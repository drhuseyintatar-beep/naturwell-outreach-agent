import json
import unittest
from uuid import uuid4

from naturwell.ai_validation import validate_generated_draft
from naturwell.discovery import QualificationEngine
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
    score_lead,
)


class TestPersonalizedOutreachDrafts(unittest.TestCase):
    def setUp(self) -> None:
        self.db_path = f"data/test_outreach_drafts_{uuid4().hex[:8]}.db"
        self.repo = Repository(self.db_path)
        self.engine = QualificationEngine(self.repo)
        self.campaign_id = "test-pilot-campaign"
        self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=self.campaign_id,
                name="Test Qualified Outreach Pilot",
                status="draft",
            )
        )

    def tearDown(self) -> None:
        self.repo.close()

    # 1. Qualified partner gets personalized draft
    def test_01_qualified_partner_gets_personalized_draft(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="TravelMed UK",
                website_url="https://travelmed.co.uk",
                market="GB",
                sector="Medical Travel",
                contact_email="enquiries@travelmed.co.uk",
                evidence=[
                    Evidence("https://travelmed.co.uk/network", "Accredited hospital network and patient transfer services in Turkey and Europe", "service")
                ],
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
            evidence=[
                Evidence("https://travelmed.co.uk/network", "Accredited hospital network and patient transfer services in Turkey and Europe", "service")
            ],
        )
        self.repo.add_candidate(cand)

        res = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res["qualified_partners_processed"], 1)
        self.assertEqual(res["drafts_created"], 1)
        self.assertEqual(res["review_queue_items"], 1)

        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 1)
        self.assertIn("TravelMed UK", drafts[0]["subject"])
        self.assertIn("patient transfer services", drafts[0]["body_text"])

    # 2. Rejected candidate gets no draft
    def test_02_rejected_candidate_gets_no_draft(self) -> None:
        cand_rej = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Rejected General Clinic",
            website_url="https://rejected-clinic.de",
            market="DE",
            sector="General Clinic",
            contact_email="info@rejected-clinic.de",
            score=45,
            status="rejected",
            evidence=[Evidence("https://rejected-clinic.de", "General clinic care", "service")],
        )
        self.repo.add_candidate(cand_rej)

        res = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res["qualified_partners_processed"], 0)
        self.assertEqual(res["drafts_created"], 0)
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 0)

    # 3. Potential partner gets no draft
    def test_03_potential_partner_gets_no_draft(self) -> None:
        cand_pot = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Potential Partner Concierge",
            website_url="https://potential-concierge.de",
            market="DE",
            sector="Medical Concierge",
            contact_email="info@potential-concierge.de",
            score=58,
            status="potential_partner",
            evidence=[Evidence("https://potential-concierge.de", "Medical concierge and second opinion", "service")],
        )
        self.repo.add_candidate(cand_pot)

        res = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res["qualified_partners_processed"], 0)
        self.assertEqual(res["drafts_created"], 0)
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 0)

    # 4. Verified email required (blocked if missing)
    def test_04_verified_email_required(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="No Email Facilitator",
                website_url="https://no-email-facilitator.com",
                market="GB",
                sector="Medical Tourism",
                contact_email=None,
                evidence=[Evidence("https://no-email.com", "Patient referral to Turkey", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="No Email Facilitator",
            website_url="https://no-email-facilitator.com",
            market="GB",
            sector="Medical Tourism",
            contact_email=None,
            score=78,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://no-email.com", "Patient referral to Turkey", "service")],
        )
        self.repo.add_candidate(cand)

        res = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res["drafts_blocked"], 1)
        self.assertEqual(res["partner_details"][0]["reason"], "MISSING_VERIFIED_EMAIL")

    # 5. Unsupported claim fails validation
    def test_05_unsupported_claim_fails_validation(self) -> None:
        lead = {
            "company_name": "Verified Partner Ltd",
            "contact_name": "Jane Doe",
            "evidence": [Evidence("https://partner.com", "Cross-border medical referral", "service")],
        }
        val_res = validate_generated_draft(
            subject="Partnership Inquiry",
            body_text="Dear Dr. Unknown Person, We achieve a 99.8% clinical success rate with 50,000 patients and JCI accreditation.",
            verified_evidence=lead["evidence"],
            lead=lead,
        )
        self.assertFalse(val_res.is_valid)
        self.assertTrue(len(val_res.issues) > 0)

    # 5b. Unsupported Naturwell claim fails validation
    def test_05b_unsupported_naturwell_claim_fails_validation(self) -> None:
        lead = {
            "company_name": "Verified Partner Ltd",
            "contact_name": "Jane Doe",
            "evidence": [Evidence("https://partner.com", "Cross-border medical referral", "service")],
        }
        val_res = validate_generated_draft(
            subject="Partnership Inquiry",
            body_text="Naturwell Healthcare coordinates trusted clinical access in Türkiye, supporting international facilitators with hospital networks, pediatric/family healthcare pathways, and dedicated on-ground patient assistance.",
            verified_evidence=lead["evidence"],
            lead=lead,
        )
        self.assertFalse(val_res.is_valid)
        self.assertTrue(any("UNSUPPORTED_NATURWELL_CLAIM" in issue for issue in val_res.issues))


    # 6. Evidence-backed personalization passes
    def test_06_evidence_backed_personalization_passes(self) -> None:
        lead = {
            "company_name": "Pegasus Health Travel Dubai",
            "contact_name": "Pegasus Health Travel Team",
            "evidence": [
                Evidence(
                    "https://pegasushealthtravel.ae",
                    "International patient referral partner for accredited Turkish hospital groups and pediatric care coordination",
                    "service",
                )
            ],
            "market": "AE",
            "sector": "Medical Travel",
        }
        lang, subjects, body_text, p_ctx = build_qualified_partner_draft(lead)
        val_res = validate_generated_draft(
            subject=subjects[0],
            body_text=body_text,
            verified_evidence=lead["evidence"],
            lead=lead,
        )
        self.assertTrue(val_res.is_valid)
        self.assertEqual(len(val_res.issues), 0)

    # 7. Draft enters pending_review
    def test_07_draft_enters_pending_review(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Inaya Healthcare Facilitation",
                website_url="https://inayahealthcare.nl",
                market="NL",
                sector="Medical Tourism",
                contact_email="info@inayahealthcare.nl",
                evidence=[
                    Evidence("https://inayahealthcare.nl", "Zorgbemiddeling en doorverwijzing naar gespecialiseerde ziekenhuizen in Turkije en Europa", "service")
                ],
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
            evidence=[
                Evidence("https://inayahealthcare.nl", "Zorgbemiddeling en doorverwijzing naar gespecialiseerde ziekenhuizen in Turkije en Europa", "service")
            ],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        q_items = self.repo.list_review_queue_items(limit=10)
        self.assertEqual(len(q_items), 1)
        self.assertEqual(q_items[0]["status"], "pending_review")
        self.assertEqual(q_items[0]["validation_status"], "passed")

    # 8. Draft is never auto-approved
    def test_08_draft_is_never_auto_approved(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Auto Approve Test",
                website_url="https://auto-approve-test.com",
                market="GB",
                sector="Healthcare Travel",
                contact_email="info@auto-approve-test.com",
                evidence=[Evidence("https://auto-approve-test.com", "Patient transfer to Turkey hospitals", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Auto Approve Test",
            website_url="https://auto-approve-test.com",
            market="GB",
            sector="Healthcare Travel",
            contact_email="info@auto-approve-test.com",
            score=80,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://auto-approve-test.com", "Patient transfer to Turkey hospitals", "service")],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        q_item = self.repo._fetchone("SELECT status FROM outreach_review_queue WHERE lead_id=?", (lead_id,))
        self.assertNotEqual(q_item["status"], "approved")
        self.assertEqual(q_item["status"], "pending_review")

    # 9. Duplicate draft prevented (idempotency)
    def test_09_duplicate_draft_prevented(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Idempotency Partner",
                website_url="https://idempotency-partner.com",
                market="GB",
                sector="Medical Travel",
                contact_email="info@idempotency-partner.com",
                evidence=[Evidence("https://idempotency-partner.com", "Referrals to Turkey hospitals", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Idempotency Partner",
            website_url="https://idempotency-partner.com",
            market="GB",
            sector="Medical Travel",
            contact_email="info@idempotency-partner.com",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://idempotency-partner.com", "Referrals to Turkey hospitals", "service")],
        )
        self.repo.add_candidate(cand)

        # First execution
        res1 = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res1["drafts_created"], 1)

        # Second execution (idempotent)
        res2 = generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)
        self.assertEqual(res2["drafts_created"], 0)

        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.assertEqual(len(drafts), 1)

    # 10. ExecutionIntent remains zero
    def test_10_execution_intent_remains_zero(self) -> None:
        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Zero Intent Partner",
                website_url="https://zero-intent.com",
                market="GB",
                sector="Medical Travel",
                contact_email="info@zero-intent.com",
                evidence=[Evidence("https://zero-intent.com", "Referrals to Turkey hospitals", "service")],
            )
        )
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Zero Intent Partner",
            website_url="https://zero-intent.com",
            market="GB",
            sector="Medical Travel",
            contact_email="info@zero-intent.com",
            score=83,
            status="qualified",
            promoted_lead_id=lead_id,
            evidence=[Evidence("https://zero-intent.com", "Referrals to Turkey hospitals", "service")],
        )
        self.repo.add_candidate(cand)
        generate_qualified_partner_outreach_drafts(self.repo, campaign_id=self.campaign_id)

        intent_count = self.repo._fetchone("SELECT count(*) as c FROM execution_intents")["c"]
        self.assertEqual(intent_count, 0)

    # 11. SMTP remains zero
    def test_11_smtp_remains_zero(self) -> None:
        send_count = self.repo._fetchone("SELECT count(*) as c FROM send_log")["c"]
        self.assertEqual(send_count, 0)


if __name__ == "__main__":
    unittest.main()
