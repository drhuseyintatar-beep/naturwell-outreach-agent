from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path

from uuid import uuid4

from naturwell.config import Settings
from naturwell.discovery import MockPublicDirectoryAdapter, QualificationEngine
from naturwell.models import DiscoveryCandidate, EmailDraft, Evidence, ExecutionIntent, LeadInput, OutreachCampaign
from naturwell.repository import Repository, now
from naturwell.services import OutboundMailer, build_outreach_draft_content


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "discovery_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.engine = QualificationEngine(self.repo)
        self.adapter = MockPublicDirectoryAdapter()

    def tearDown(self) -> None:
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. Discovery adapter generates candidates with evidence
    def test_01_discovery_adapter_generates_evidence_backed_candidates(self) -> None:
        candidates = self.adapter.discover(query="medical", market="DE", limit=5)
        self.assertGreater(len(candidates), 0)
        for c in candidates:
            self.assertEqual(c.market, "DE")
            self.assertTrue(len(c.evidence) >= 1)
            self.assertTrue(all(isinstance(e.excerpt, str) and len(e.excerpt) > 5 for e in c.evidence))

    # 2. Duplicate candidate rejected in candidate storage
    def test_02_duplicate_candidate_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-1",
            company_name="Test Partner",
            website_url="https://test-partner.de",
            market="DE",
            sector="Medical Tourism",
            contact_email="test@test-partner.de",
            evidence=[Evidence("https://test-partner.de", "medical support", "service")],
            discovery_source="test",
        )
        cid = self.repo.add_candidate(cand)
        self.assertEqual(cid, "cand-1")

        # Duplicate website URL candidate
        cand_dup = DiscoveryCandidate(
            id="cand-2",
            company_name="Different Name",
            website_url="http://www.test-partner.de/",
            market="DE",
            sector="Medical Tourism",
            evidence=[Evidence("https://test-partner.de", "medical support", "service")],
            discovery_source="test",
        )
        with self.assertRaisesRegex(ValueError, "DUPLICATE_CANDIDATE"):
            self.repo.add_candidate(cand_dup)

    # 3. Duplicate website against existing official leads rejected during qualification
    def test_03_duplicate_website_against_existing_lead_rejected(self) -> None:
        self.repo.add_lead(
            LeadInput(
                company_name="Existing Lead GmbH",
                website_url="https://existing-lead.de",
                market="DE",
                sector="Medical Travel",
                contact_email="info@existing-lead.de",
                evidence=[Evidence("https://existing-lead.de", "rehab travel", "service")],
            )
        )

        cand = DiscoveryCandidate(
            id="cand-dup-lead",
            company_name="Existing Lead Copy",
            website_url="http://www.existing-lead.de/contact",
            market="DE",
            sector="Medical Travel",
            evidence=[Evidence("https://existing-lead.de", "rehab travel", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "DUPLICATE_EXISTING_LEAD")

    # 4. Duplicate email against existing official leads rejected
    def test_04_duplicate_email_against_existing_lead_rejected(self) -> None:
        self.repo.add_lead(
            LeadInput(
                company_name="First Company",
                website_url="https://first-company.de",
                market="DE",
                sector="Healthcare",
                contact_email="shared@domain.de",
                evidence=[Evidence("https://first-company.de", "care", "service")],
            )
        )

        cand = DiscoveryCandidate(
            id="cand-dup-email",
            company_name="Second Company",
            website_url="https://second-company.de",
            market="DE",
            sector="Healthcare",
            contact_email="SHARED@domain.de",
            evidence=[Evidence("https://second-company.de", "care", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "DUPLICATE_EXISTING_LEAD_EMAIL")

    # 5. Suppressed email rejected during qualification
    def test_05_suppressed_email_rejected(self) -> None:
        self.repo.add_suppression("do-not-call@prospect.de", "opt_out")
        cand = DiscoveryCandidate(
            id="cand-suppressed",
            company_name="Suppressed Candidate GmbH",
            website_url="https://suppressed-candidate.de",
            market="DE",
            sector="Health Travel",
            contact_email="DO-NOT-CALL@prospect.de",
            evidence=[Evidence("https://suppressed-candidate.de", "travel", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "SUPPRESSED_RECIPIENT")

    # 6. Missing evidence handled (rejected)
    def test_06_missing_evidence_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-no-evidence",
            company_name="No Evidence GmbH",
            website_url="https://no-evidence.de",
            market="DE",
            sector="Health Travel",
            contact_email="info@no-evidence.de",
            evidence=[],  # No evidence provided
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "MISSING_EVIDENCE")

    # 7. Invalid website URL rejected
    def test_07_invalid_website_url_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-invalid-url",
            company_name="Invalid URL Corp",
            website_url="not-a-valid-url",
            market="DE",
            sector="Health",
            evidence=[Evidence("https://test.de", "test", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "INVALID_WEBSITE_URL")

    # 8. Complex URL normalization (port, query, hash)
    def test_08_complex_url_normalization(self) -> None:
        norm = self.repo.website_key("https://www.example-partner.de:8080/path/to/page?ref=search#contact")
        self.assertEqual(norm, "example-partner.de")

    # 9. Invalid email format handled
    def test_09_invalid_email_format_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-bad-email",
            company_name="Bad Email GmbH",
            website_url="https://bad-email.de",
            market="DE",
            sector="Medical Care",
            contact_email="not-an-email",
            evidence=[Evidence("https://bad-email.de", "medical care", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "INVALID_EMAIL_FORMAT")

    # 10. Low score candidate rejected
    def test_10_low_score_candidate_rejected(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-low-score",
            company_name="Outside Sector Corp",
            website_url="https://outside-sector.com",
            market="US",  # Outside DE market (+0)
            sector="Automotive Logistics",  # Outside healthcare sector (+0)
            contact_email=None,  # No email (+0)
            evidence=[Evidence("https://outside-sector.com", "logistics", "service")],
            discovery_source="test",
        )
        status, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status, "rejected")
        self.assertLess(score, 50)
        self.assertIn("below qualification threshold", reason)

    # 11. Qualified candidate workflow
    def test_11_qualified_candidate_workflow(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-qualified",
            company_name="Bavaria Health Coordination GmbH",
            website_url="https://bavaria-health-coordination.de",
            market="DE",
            sector="Medical Tourism & Patient Care",
            contact_email="partner@bavaria-health-coordination.de",
            contact_name="Dr. Johann Wagner",
            website_languages=["de", "en"],
            evidence=[
                Evidence("https://bavaria-health-coordination.de/about", "international patient care, treatment in turkey partner", "service"),
                Evidence("https://bavaria-health-coordination.de/services", "cross-border treatments", "service"),
            ],
            discovery_source="german_directory",
        )
        cid = self.repo.add_candidate(cand)
        status_res, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.assertEqual(status_res, "qualified")
        self.assertGreaterEqual(score, 50)

        self.repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
        updated = self.repo.get_candidate(cid)
        self.assertEqual(updated["status"], "qualified")
        self.assertEqual(updated["score"], score)

    # 12. Candidate to lead promotion
    def test_12_candidate_to_lead_promotion(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-promote-test",
            company_name="Rheinland Medical Partner",
            website_url="https://rheinland-medical-partner.de",
            market="DE",
            sector="Health Travel & Wellness",
            contact_email="info@rheinland-medical-partner.de",
            contact_name="Erika Muster",
            website_languages=["de"],
            evidence=[
                Evidence("https://rheinland-medical-partner.de/services", "Kur- und Erholungsreisen nach Türkei, medical treatment turkey partner", "service")
            ],
            discovery_source="test",
        )
        cid = self.repo.add_candidate(cand)
        status_res, score, rationale, reason = self.engine.qualify_candidate(cand)
        self.repo.update_candidate_qualification(cid, status_res, score, rationale, reason)

        # Promote to official lead
        lead_id = self.repo.promote_candidate_to_lead(cid, actor="operator@naturwell.com.tr")
        self.assertIsNotNone(lead_id)

        # Verify in leads table
        official_lead = self.repo.get_lead(lead_id)
        self.assertEqual(official_lead["company_name"], "Rheinland Medical Partner")
        self.assertEqual(official_lead["score"], score)

        # Verify candidate marked promoted
        promoted_cand = self.repo.get_candidate(cid)
        self.assertEqual(promoted_cand["status"], "promoted")
        self.assertEqual(promoted_cand["promoted_lead_id"], lead_id)

        # Create draft from promoted lead to ensure pipeline continuity
        camp = OutreachCampaign(
            id=str(uuid4()),
            name="Germany Discovery Pilot",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        camp_id = self.repo.create_outreach_campaign(camp, [lead_id])
        recs = self.repo.list_campaign_recipients(camp_id)
        recipient_id = recs[0]["id"]
        lang, subs, body, context = build_outreach_draft_content(official_lead, "de")
        draft_id = str(uuid4())
        draft = EmailDraft(
            id=draft_id,
            campaign_id=camp_id,
            recipient_id=recipient_id,
            lead_id=lead_id,
            subject=subs[0],
            subject_variants=subs,
            selected_subject=subs[0],
            body_text=body,
            language=lang,
            personalization_context=context,
            status="generated",
            version=1,
        )
        self.repo.create_email_draft(draft)
        self.assertIsNotNone(draft_id)

        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=camp_id,
            recipient_id=recipient_id,
            draft_id=draft_id,
            approval_id=None,
            created_at=now(),
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=False,
            provider="mock",
            idempotency_key=None,
            error_code=None,
            requested_by="test",
            executed_at=None,
        )
        self.repo.create_execution_intent(intent)

        # Ensure draft is blocked without human approval
        safe_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        mailer = OutboundMailer(self.repo, safe_settings)
        send_res = mailer.execute_intent(intent.id)
        self.assertEqual(send_res["status"], "blocked")
        self.assertIn(send_res["error_code"], ("DRAFT_NOT_APPROVED", "APPROVAL_REQUIRED"))

    # 13. Manual operator candidate rejection
    def test_13_manual_operator_rejection(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-reject-me",
            company_name="Manual Reject GmbH",
            website_url="https://manual-reject.de",
            market="DE",
            sector="Health Travel",
            evidence=[Evidence("https://manual-reject.de", "travel", "service")],
            discovery_source="test",
        )
        cid = self.repo.add_candidate(cand)
        self.repo.reject_candidate(cid, actor="senior_reviewer@naturwell.com.tr", reason="Sector overlap issue")

        row = self.repo.get_candidate(cid)
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["qualification_reason"], "Sector overlap issue")

    # 14. Batch promotion of qualified candidates
    def test_14_batch_promotion_of_qualified_candidates(self) -> None:
        for i in range(3):
            cand = DiscoveryCandidate(
                id=f"batch-cand-{i}",
                company_name=f"Batch Partner {i} GmbH",
                website_url=f"https://batch-partner-{i}.de",
                market="DE",
                sector="Medical Tourism & Coordination",
                contact_email=f"partner{i}@batch-partner.de",
                evidence=[Evidence(f"https://batch-partner-{i}.de", "medical care", "service")],
                discovery_source="batch_test",
                status="qualified",
                score=80,
                score_rationale=["High sector fit"],
            )
            self.repo.add_candidate(cand)

        promoted_list = self.repo.promote_all_qualified(actor="batch_runner@naturwell.com.tr")
        self.assertGreaterEqual(len(promoted_list), 3)

        for item in promoted_list:
            lead = self.repo.get_lead(item["lead_id"])
            self.assertIsNotNone(lead)

    # 15. Idempotent promotion test
    def test_15_idempotent_promotion(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-idempotent",
            company_name="Idempotent GmbH",
            website_url="https://idempotent.de",
            market="DE",
            sector="Medical Care",
            contact_email="info@idempotent.de",
            evidence=[Evidence("https://idempotent.de", "care", "service")],
            discovery_source="test",
            status="qualified",
            score=85,
        )
        cid = self.repo.add_candidate(cand)
        lead_id_1 = self.repo.promote_candidate_to_lead(cid, actor="operator")
        lead_id_2 = self.repo.promote_candidate_to_lead(cid, actor="operator")
        self.assertEqual(lead_id_1, lead_id_2)

    # 16. Audit log records discovery and promotion actions
    def test_16_audit_log_records_discovery_events(self) -> None:
        cand = DiscoveryCandidate(
            id="cand-audit-test",
            company_name="Audit Candidate GmbH",
            website_url="https://audit-candidate.de",
            market="DE",
            sector="Medical Tourism",
            contact_email="audit@audit-candidate.de",
            evidence=[Evidence("https://audit-candidate.de", "patient travel", "service")],
            discovery_source="audit_test",
        )
        cid = self.repo.add_candidate(cand)
        self.repo.update_candidate_qualification(cid, "qualified", 85, ["market fit"], "Passed")
        self.repo.promote_candidate_to_lead(cid, actor="auditor@naturwell.com.tr")

        audit_logs = self.repo.list_audit_logs()
        actions = [log["action"] for log in audit_logs]
        self.assertIn("candidate_discovered", actions)
        self.assertIn("candidate_qualified", actions)
        self.assertIn("candidate_promoted", actions)


if __name__ == "__main__":
    unittest.main()
