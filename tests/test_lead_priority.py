from __future__ import annotations

import json
import unittest

from naturwell.outreach_orchestrator import LeadPriorityEngine


class TestLeadPriority(unittest.TestCase):
    """Hermetic unit tests for LeadPriorityEngine."""

    def test_priority_calculation_tier_a(self):
        lead = {
            "company_name": "Reha Zentrum Munchen Klinik",
            "sector": "reha healthcare",
            "market": "DE",
            "score": 90,
            "contact_name": "Dr. Hans Mueller",
            "contact_email": "hans@reha-munchen.de",
            "website_url": "https://www.reha-munchen.de",
            "evidence": [
                {"url": "http://1", "snippet": "s1"},
                {"url": "http://2", "snippet": "s2"},
                {"url": "http://3", "snippet": "s3"},
            ],
        }
        res = LeadPriorityEngine.calculate_priority(lead)
        # Score calculation: 90*0.4=36 + 20(evidence>=3) + 15(healthcare) + 10(DE) + 10(contact_name) + 5(website) = 96
        self.assertGreaterEqual(res.score, 80)
        self.assertEqual(res.band, "A")
        self.assertIn("rich_evidence_3plus:20", res.reasons)

    def test_priority_calculation_tier_b(self):
        lead = {
            "company_name": "Gesundheit Partner",
            "sector": "wellness",
            "market": "DE",
            "score": 70,
            "contact_name": "Anna Schmidt",
            "contact_email": "anna@partner.de",
            "website_url": "https://www.partner.de",
            "evidence": [{"url": "http://1", "snippet": "s1"}],
        }
        res = LeadPriorityEngine.calculate_priority(lead)
        # 70*0.4=28 + 10(evidence) + 15(gesundheit) + 10(DE) + 10(contact_name) + 5(website) = 78
        self.assertGreaterEqual(res.score, 60)
        self.assertLess(res.score, 80)
        self.assertEqual(res.band, "B")

    def test_priority_calculation_tier_d(self):
        lead = {
            "company_name": "Generic Logistics",
            "sector": "transport",
            "market": "US",
            "score": 30,
            "contact_name": None,
            "contact_email": "info@logistics.com",
            "website_url": "https://www.logistics.com",
            "evidence": [],
        }
        res = LeadPriorityEngine.calculate_priority(lead)
        # 30*0.4=12 + 0 + 0 + 0 + 0 + 5(website) = 17
        self.assertLess(res.score, 40)
        self.assertEqual(res.band, "D")

    def test_priority_is_deterministic(self):
        lead = {
            "company_name": "Klinik Alpha",
            "sector": "healthcare",
            "market": "DE",
            "score": 80,
            "contact_name": "Dr. Schmidt",
            "website_url": "https://www.alpha.de",
            "evidence": [{"url": "http://1", "snippet": "s1"}],
        }
        res1 = LeadPriorityEngine.calculate_priority(lead)
        res2 = LeadPriorityEngine.calculate_priority(lead)
        self.assertEqual(res1.score, res2.score)
        self.assertEqual(res1.band, res2.band)
        self.assertEqual(res1.reasons, res2.reasons)


if __name__ == "__main__":
    unittest.main()
