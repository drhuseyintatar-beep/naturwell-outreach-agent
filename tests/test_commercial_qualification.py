import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import pytest

from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryCandidate, Evidence
from naturwell.repository import Repository
from naturwell.services import score_lead


class TestCommercialQualification(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        base_dir = getattr(self, "_tmp_path", None)
        if base_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="naturwell_commercial_", ignore_cleanup_errors=True)
            base_dir = Path(self._temp_dir.name)
        else:
            self._temp_dir = None
        self.db_path = str(Path(base_dir) / f"test_commercial_{uuid4().hex[:8]}.db")
        self.repo = Repository(self.db_path)
        self.engine = QualificationEngine(self.repo)

    def tearDown(self) -> None:
        self.repo.close()
        if getattr(self, "_temp_dir", None) is not None:
            self._temp_dir.cleanup()

    # 1. Turkey referral evidence increases score (+25)
    def test_01_turkey_referral_evidence_increases_score(self) -> None:
        cand_without_turkey = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Global Health Facilitator",
            website_url="https://global-health-facilitator.com",
            market="GB",
            sector="Medical Tourism & Patient Coordination",
            contact_email="partner@global-health-facilitator.com",
            evidence=[Evidence("https://global-health-facilitator.com", "International patient referral", "service")],
        )
        score_no_tr, rat_no_tr = score_lead(cand_without_turkey)

        cand_with_turkey = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Global Health Facilitator",
            website_url="https://global-health-facilitator.com",
            market="GB",
            sector="Medical Tourism & Patient Coordination",
            contact_email="partner@global-health-facilitator.com",
            evidence=[
                Evidence(
                    "https://global-health-facilitator.com",
                    "International patient referral and direct treatment in Turkey hospital network.",
                    "service",
                )
            ],
        )
        score_tr, rat_tr = score_lead(cand_with_turkey)

        self.assertGreater(score_tr, score_no_tr)
        self.assertEqual(score_tr - score_no_tr, 25)
        self.assertTrue(any("Turkey referral" in r for r in rat_tr))

    # 2. No Turkey evidence caps max score at 75
    def test_02_no_turkey_evidence_max_score_75(self) -> None:
        cand_high_signals_no_turkey = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Elite International Medical Concierge Agency",
            website_url="https://elite-medical-concierge.de",
            market="DE",
            sector="International Medical Travel & B2B Partnership",
            contact_email="info@elite-medical-concierge.de",
            contact_name="Dr. Weber",
            evidence=[
                Evidence("https://elite-medical-concierge.de/1", "Specialized pediatric and family cross-border care.", "service"),
                Evidence("https://elite-medical-concierge.de/2", "B2B referral partnership network for hospital care.", "service"),
                Evidence("https://elite-medical-concierge.de/3", "International patient coordination and travel logistics.", "service"),
            ],
        )
        score, rationale = score_lead(cand_high_signals_no_turkey)
        self.assertLessEqual(score, 75)
        self.assertEqual(score, 75)
        self.assertTrue(any("Score capped at 75" in r for r in rationale))

    # 3. Hospital without referral evidence cannot be QUALIFIED_PARTNER solely because it is a hospital
    def test_03_hospital_without_referral_cannot_be_qualified_partner_solely_as_hospital(self) -> None:
        pure_hospital = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="General Regional Hospital & Clinic",
            website_url="https://general-regional-hospital.de",
            market="DE",
            sector="Hospital Inpatient Care",
            contact_email="info@general-regional-hospital.de",
            evidence=[Evidence("https://general-regional-hospital.de/about", "General local clinic and hospital services.", "service")],
        )
        score, rationale = score_lead(pure_hospital)
        status, _, _, reason = self.engine.qualify_candidate(pure_hospital)

        self.assertLess(score, 50)
        self.assertEqual(status, "rejected")
        self.assertTrue(any("Hospital/clinic without independent B2B referral facilitator model (0)" in r for r in rationale))

    # 3b. Hospital without referral evidence with otherwise high score is capped at 69
    def test_03b_hospital_without_referral_high_score_capped_at_69(self) -> None:
        pure_hospital_high_signals = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="General Regional Hospital & Clinic",
            website_url="https://general-regional-hospital.de",
            market="DE",
            sector="Hospital Inpatient Care",
            contact_email="info@general-regional-hospital.de",
            contact_name="Dr. Weber",
            evidence=[
                Evidence("https://general-regional-hospital.de/about", "General local clinic and hospital services.", "service"),
                Evidence("https://general-regional-hospital.de/pediatric", "Pediatric family care.", "service"),
                Evidence("https://general-regional-hospital.de/intl", "International patient medical travel.", "service"),
                Evidence("https://general-regional-hospital.de/coord", "Aftercare coordination.", "service"),
                Evidence("https://general-regional-hospital.de/tr", "Turkey network connection.", "service"),
            ],
        )
        score, rationale = score_lead(pure_hospital_high_signals)
        self.assertLessEqual(score, 69)
        self.assertTrue(any("Score capped at 69" in r for r in rationale))

    # 3c. Old scoring model rules cannot override commercial scoring
    def test_03c_old_scoring_model_cannot_override_commercial_scoring(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Mystery Facilitator",
            website_url="https://mystery-facilitator.com",
            market="DE",
            sector="Healthcare",
            contact_email="info@mystery-facilitator.com",
            evidence=[Evidence("https://mystery-facilitator.com", "Germany pilot market.", "service")],
        )
        score, rationale = score_lead(cand)
        self.assertFalse(any("Germany pilot market (+30)" in r for r in rationale))

    # 4. Pediatric evidence awards pediatric score (+15)
    def test_04_pediatric_evidence_awards_pediatric_score(self) -> None:
        cand_no_pediatric = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Adult Medical Travel Agency",
            website_url="https://adult-medical-travel.com",
            market="GB",
            sector="Medical Tourism",
            contact_email="info@adult-medical-travel.com",
            evidence=[Evidence("https://adult-medical-travel.com", "General overseas healthcare.", "service")],
        )
        score_no_ped, _ = score_lead(cand_no_pediatric)

        cand_with_pediatric = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Pediatric Health Travel Agency",
            website_url="https://pediatric-health-travel.com",
            market="GB",
            sector="Medical Tourism",
            contact_email="info@pediatric-health-travel.com",
            evidence=[
                Evidence("https://pediatric-health-travel.com", "Specialized pediatric surgery and children family medical travel.", "service")
            ],
        )
        score_ped, rat_ped = score_lead(cand_with_pediatric)

        self.assertGreater(score_ped, score_no_ped)
        self.assertTrue(any("Pediatric / family healthcare relevance" in r for r in rat_ped))

    # 5. B2B partnership evidence awards partnership score (+20)
    def test_05_b2b_partnership_evidence_awards_partnership_score(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Care Connect Agency",
            website_url="https://care-connect.de",
            market="DE",
            sector="International Patient Coordination",
            contact_email="b2b@care-connect.de",
            evidence=[Evidence("https://care-connect.de", "Structured B2B partnership and patient referral network.", "service")],
        )
        score, rationale = score_lead(cand)
        self.assertTrue(any("B2B referral / partnership facilitation model" in r for r in rationale))

    # 6. Generic healthcare text is insufficient for specialized scores
    def test_06_generic_healthcare_text_insufficient(self) -> None:
        cand_generic = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Generic Health Portal",
            website_url="https://generic-health-portal.de",
            market="DE",
            sector="General Information",
            contact_email="contact@generic-health-portal.de",
            evidence=[Evidence("https://generic-health-portal.de", "We provide general health information online.", "service")],
        )
        score, rationale = score_lead(cand_generic)
        self.assertLess(score, 50)
        self.assertFalse(any("Direct Turkey referral" in r for r in rationale))
        self.assertFalse(any("Pediatric" in r for r in rationale))

    # 7. Score >= 70 is QUALIFIED_PARTNER
    def test_07_score_greater_equal_70_is_qualified_partner(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="MediBridge Turkey & Europe Facilitator",
            website_url="https://medibridge-turkey.de",
            market="DE",
            sector="Medical Tourism & International Patient Coordination",
            contact_email="partner@medibridge-turkey.de",
            contact_name="Dr. Can Yilmaz",
            evidence=[
                Evidence(
                    "https://medibridge-turkey.de/turkey",
                    "Direct patient referral partner for leading hospital network in Turkey including pediatric surgery.",
                    "service",
                ),
                Evidence("https://medibridge-turkey.de/b2b", "B2B partnership and medical travel coordination.", "service"),
            ],
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertGreaterEqual(score, 70)
        self.assertEqual(status, "qualified")
        self.assertIn("QUALIFIED_PARTNER", reason)

    # 8. Score 50-69 is POTENTIAL_PARTNER
    def test_08_score_50_to_69_is_potential_partner(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="European Patient Concierge",
            website_url="https://european-patient-concierge.com",
            market="GB",
            sector="Medical Tourism Facilitation",
            contact_email="info@european-patient-concierge.com",
            evidence=[
                Evidence(
                    "https://european-patient-concierge.com",
                    "International patient coordination and overseas travel support.",
                    "service",
                )
            ],
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertGreaterEqual(score, 50)
        self.assertLess(score, 70)
        self.assertEqual(status, "potential_partner")
        self.assertIn("POTENTIAL_PARTNER", reason)

    # 9. Score < 50 is REJECTED
    def test_09_score_below_50_is_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Local Dental Practice",
            website_url="https://local-dental-practice.de",
            market="DE",
            sector="Dental Care",
            contact_email="info@local-dental-practice.de",
            evidence=[Evidence("https://local-dental-practice.de", "Local family teeth cleaning.", "service")],
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertLess(score, 50)
        self.assertEqual(status, "rejected")
        self.assertIn("REJECTED", reason)

    # 10. Missing evidence gives zero to relevant criteria
    def test_10_missing_evidence_gives_zero_to_relevant_criterion(self) -> None:
        cand_empty = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Mystery Facilitator",
            website_url="https://mystery-facilitator.com",
            market="DE",
            sector="Healthcare",
            contact_email="info@mystery-facilitator.com",
            evidence=[],
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand_empty)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "MISSING_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
