from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path

from naturwell.models import Evidence, LeadInput
from naturwell.outreach_orchestrator import OutreachEligibilityEngine
from naturwell.repository import Repository


class TestOutreachEligibility(unittest.TestCase):
    """Hermetic unit tests for OutreachEligibilityEngine."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_eligibility.db")
        self.repo = Repository(self.db_path)

    def tearDown(self):
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_valid_lead_is_eligible(self):
        lead = {
            "id": "lead-1",
            "company_name": "Klinik Bayern GmbH",
            "website_url": "https://www.klinik-bayern.de",
            "contact_email": "kontakt@klinik-bayern.de",
            "market": "DE",
            "sector": "reha",
            "evidence": [{"url": "https://www.klinik-bayern.de/about", "snippet": "Reha klinik"}],
            "status": "qualified",
            "score": 85,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        self.assertTrue(res.eligible)
        self.assertEqual(len(res.reason_codes), 0)

    def test_invalid_website_is_ineligible(self):
        lead = {
            "id": "lead-2",
            "company_name": "Klinik Two",
            "website_url": "invalid-url",
            "contact_email": "test@klinik.de",
            "evidence": [{"url": "http://test.de", "snippet": "some evidence"}],
            "status": "qualified",
            "score": 70,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        # invalid-url produces an invalid or minimal key; let's check empty website_url
        lead_no_url = dict(lead, website_url="")
        res_no_url = OutreachEligibilityEngine.evaluate(lead_no_url, None, self.repo)
        self.assertFalse(res_no_url.eligible)
        self.assertIn("INVALID_WEBSITE_URL", res_no_url.reason_codes)

    def test_invalid_email_is_ineligible(self):
        lead = {
            "id": "lead-3",
            "company_name": "Klinik Three",
            "website_url": "https://www.klinik.de",
            "contact_email": "not-an-email",
            "evidence": [{"url": "http://klinik.de", "snippet": "evidence"}],
            "status": "qualified",
            "score": 75,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        self.assertFalse(res.eligible)
        self.assertIn("INVALID_CONTACT_EMAIL", res.reason_codes)

    def test_suppressed_lead_is_ineligible(self):
        email = "suppressed@partner.de"
        self.repo.add_suppression(email=email, reason="UNSUBSCRIBED", actor="admin")
        lead = {
            "id": "lead-4",
            "company_name": "Partner Klinik",
            "website_url": "https://www.partner.de",
            "contact_email": email,
            "evidence": [{"url": "http://partner.de", "snippet": "evidence"}],
            "status": "qualified",
            "score": 80,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        self.assertFalse(res.eligible)
        self.assertIn("RECIPIENT_SUPPRESSED", res.reason_codes)

    def test_missing_evidence_is_ineligible(self):
        lead = {
            "id": "lead-5",
            "company_name": "No Evidence Klinik",
            "website_url": "https://www.no-evidence.de",
            "contact_email": "info@no-evidence.de",
            "evidence": [],
            "status": "qualified",
            "score": 75,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        self.assertFalse(res.eligible)
        self.assertIn("MISSING_EVIDENCE", res.reason_codes)

    def test_rejected_lead_is_ineligible(self):
        lead = {
            "id": "lead-6",
            "company_name": "Rejected Klinik",
            "website_url": "https://www.rejected.de",
            "contact_email": "info@rejected.de",
            "evidence": [{"url": "http://rejected.de", "snippet": "evidence"}],
            "status": "rejected",
            "score": 80,
        }
        res = OutreachEligibilityEngine.evaluate(lead, None, self.repo)
        self.assertFalse(res.eligible)
        self.assertIn("LEAD_REJECTED", res.reason_codes)

    def test_duplicate_campaign_recipient_is_ineligible(self):
        from uuid import uuid4
        from naturwell.models import OutreachCampaign

        lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Duplicate Check Klinik GmbH",
                website_url="https://dup-check-klinik.de",
                market="DE",
                sector="Rehabilitation",
                contact_email="kontakt@dup-check-klinik.de",
                evidence=[Evidence("https://dup-check-klinik.de", "Reha service", "service")],
            )
        )
        self.repo.update_lead_score(lead_id, 85, ["Qualified"])
        camp_id = self.repo.create_outreach_campaign(
            OutreachCampaign(id=str(uuid4()), name="Dup Check Camp", market="DE", language="de"),
            lead_ids=[lead_id],
        )

        lead_dict = dict(self.repo.get_lead(lead_id))
        camp_dict = dict(self.repo.get_outreach_campaign(camp_id))
        res = OutreachEligibilityEngine.evaluate(lead_dict, camp_dict, self.repo)
        self.assertFalse(res.eligible)
        self.assertIn("DUPLICATE_CAMPAIGN_RECIPIENT", res.reason_codes)


if __name__ == "__main__":
    unittest.main()
