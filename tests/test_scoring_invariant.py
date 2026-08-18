import unittest
from dataclasses import replace
from naturwell.models import DiscoveryCandidate, Evidence
from naturwell.services import score_lead

class TestScoringInvariant(unittest.TestCase):
    def setUp(self):
        # Base candidate mock that would score high
        self.base_candidate = DiscoveryCandidate(
            id="test-1",
            company_name="Test Company",
            website_url="https://test.com",
            market="UK",
            sector="Medical Travel",
            website_languages=["en"],
            evidence=[],
            discovery_source="test",
            status="pending",
            created_at="2026-08-17T00:00:00Z"
        )
    
    def test_travelmed_without_turkey_capped_at_75(self) -> None:
        cand = replace(self.base_candidate,
            company_name="TravelMed UK",
            contact_email="hello@travelmed.co.uk",
            evidence=[Evidence(source_url="test", excerpt="partner clinics in europe", field="service")]
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

    def test_inaya_without_turkey_capped_at_75(self) -> None:
        cand = replace(self.base_candidate,
            company_name="Inaya Healthcare",
            contact_email="info@inaya.nl",
            market="Netherlands",
            evidence=[Evidence(source_url="test", excerpt="doorverwijzing naar europa", field="service")]
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

    def test_pegasus_without_turkey_capped_at_75(self) -> None:
        cand = replace(self.base_candidate,
            company_name="Pegasus Health Travel Dubai",
            contact_email="contact@pegasus.ae",
            market="UAE",
            evidence=[Evidence(source_url="test", excerpt="hospital networks in the world", field="service")]
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

    def test_any_lead_no_turkey_capped(self) -> None:
        # Give them points that would exceed 75 without Turkey
        cand = replace(self.base_candidate,
            market="Germany",
            contact_email="public@test.de",
            evidence=[Evidence(source_url="test", excerpt="health service", field="service")]
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

    def test_legacy_scoring_cannot_override_cap(self) -> None:
        # Even with B2B, if no turkey, must be <= 75
        cand = replace(self.base_candidate,
            market="Germany",
            contact_email="public@test.de",
            evidence=[Evidence(source_url="test", excerpt="B2B partnership and referral", field="service")]
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

    def test_rescoring_applies_invariant(self) -> None:
        cand = replace(self.base_candidate,
            market="Germany",
            contact_email="public@test.de",
            evidence=[Evidence(source_url="test", excerpt="health service", field="service")],
            score=95,
            status="qualified"
        )
        score, rationale = score_lead(cand)
        self.assertLessEqual(score, 75)

if __name__ == "__main__":
    unittest.main()
