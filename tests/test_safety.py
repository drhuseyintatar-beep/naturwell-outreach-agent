from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from naturwell.config import Settings
from naturwell.models import EmailDraft, Evidence, ExecutionIntent, LeadInput, OutreachCampaign
from naturwell.repository import Repository, now
from naturwell.services import OutboundMailer, build_outreach_draft_content, detect_language, score_lead


class SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            hostinger_email="info@naturwell.com.tr",
            email_from_name="Naturwell Healthcare",
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Example Partner GmbH",
                website_url="https://www.example.org/",
                market="DE",
                sector="Medical Tourism & Coordination",
                contact_email="max@example.org",
                contact_name="Max Mustermann",
                website_languages=["de"],
                audience_language=None,
                evidence=[Evidence("https://example.org/services", "international patient coordination", "service")],
            )
        )
        self.campaign = OutreachCampaign(
            id=str(uuid4()),
            name="Germany Pilot 2026",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        self.campaign_id = self.repo.create_outreach_campaign(self.campaign, [self.lead_id])
        recs = self.repo.list_campaign_recipients(self.campaign_id)
        self.recipient_id = recs[0]["id"]

        lead = self.repo.get_lead(self.lead_id)
        lang, subjects, body, context = build_outreach_draft_content(lead, "de")
        self.draft_id = str(uuid4())
        self.draft = EmailDraft(
            id=self.draft_id,
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            lead_id=self.lead_id,
            subject=subjects[0],
            subject_variants=subjects,
            selected_subject=subjects[0],
            body_text=body,
            language=lang,
            personalization_context=context,
            status="generated",
            version=1,
            validation_status="passed",
        )
        self.repo.create_email_draft(self.draft)

    def tearDown(self) -> None:
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def _make_intent(self, simulation_only: bool = False) -> str:
        intent_id = str(uuid4())
        intent = ExecutionIntent(
            id=intent_id,
            campaign_id=self.campaign_id,
            recipient_id=self.recipient_id,
            draft_id=self.draft_id,
            approval_id=None,
            created_at=now(),
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=simulation_only,
            provider="mock",
            idempotency_key=None,
            error_code=None,
            requested_by="test",
            executed_at=None,
        )
        self.repo.create_execution_intent(intent)
        return intent_id

    # 1. Germany defaults to German
    def test_01_germany_defaults_to_german(self) -> None:
        self.assertEqual(detect_language([], None, "DE"), "de")
        self.assertEqual(detect_language(["tr"], None, "DE"), "tr")
        self.assertEqual(detect_language([], "de", "US"), "de")
        self.assertEqual(detect_language([], None, "FR"), "en")

    # 2. Duplicate website rejected
    def test_02_duplicate_website_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "DUPLICATE_LEAD"):
            self.repo.add_lead(
                LeadInput(
                    company_name="Another Name",
                    website_url="http://example.org/about",  # Resolves to same website_key 'example.org'
                    market="DE",
                    sector="Healthcare",
                )
            )

    # 3. Duplicate email rejected
    def test_03_duplicate_email_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "DUPLICATE_LEAD"):
            self.repo.add_lead(
                LeadInput(
                    company_name="Different Company",
                    website_url="https://different-site.com",
                    market="DE",
                    sector="Healthcare",
                    contact_email="MAX@example.org",  # Same email with different case
                )
            )

    # 4. Suppressed recipient rejected
    def test_04_suppressed_recipient_rejected(self) -> None:
        self.repo.add_suppression("blocked@test.com", "opt_out")
        with self.assertRaisesRegex(ValueError, "SUPPRESSED_RECIPIENT"):
            self.repo.add_lead(
                LeadInput(
                    company_name="Suppressed Corp",
                    website_url="https://suppressed-corp.org",
                    market="DE",
                    sector="Healthcare",
                    contact_email="BLOCKED@test.com",
                )
            )

        # Also verify approving and sending to suppressed draft is blocked
        self.repo.add_suppression("max@example.org", "opt_out")
        with self.assertRaisesRegex(ValueError, "RECIPIENT_SUPPRESSED"):
            self.repo.approve_email_draft(self.draft_id, "compliance@naturwell.com.tr")
        intent_id = self._make_intent(simulation_only=False)
        result = OutboundMailer(self.repo, self.settings).execute_intent(intent_id)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["error_code"], ("SUPPRESSION_ACTIVE", "SUPPRESSED", "DRAFT_NOT_APPROVED"))

    # 5. Unapproved draft rejected
    def test_05_unapproved_send_is_rejected(self) -> None:
        mailer = OutboundMailer(self.repo, self.settings)
        intent_id = self._make_intent(simulation_only=False)
        result = mailer.execute_intent(intent_id)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["error_code"], ("DRAFT_NOT_APPROVED", "APPROVAL_REQUIRED"))

    # 6. Approved draft blocked by TEST_MODE
    def test_06_approved_send_is_blocked_in_test_mode(self) -> None:
        self.repo.approve_email_draft(self.draft_id, "operator@naturwell.com.tr")
        mailer = OutboundMailer(self.repo, self.settings)
        intent_id = self._make_intent(simulation_only=False)
        result = mailer.execute_intent(intent_id)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["error_code"], ("TEST_MODE_EXTERNAL_SEND_BLOCKED", "TEST_MODE_BLOCK"))

    # 7. External test recipient rejected
    def test_07_external_test_recipient_rejected(self) -> None:
        unsafe_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            hostinger_email="info@naturwell.com.tr",
            test_recipient="external-prospect@gmail.com",
            hostinger_email_password="dummy",
        )
        mailer = OutboundMailer(self.repo, unsafe_settings)
        result = mailer.send_internal_test()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["error_code"], "VALID_INTERNAL_TEST_RECIPIENT_REQUIRED")

    # 8. Naturwell internal test recipient accepted by validation
    def test_08_internal_test_recipient_validation(self) -> None:
        valid_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            hostinger_email="info@naturwell.com.tr",
            test_recipient="qa@naturwell.com.tr",
            hostinger_email_password="",  # Password missing -> will be blocked at password step, passing recipient validation
        )
        mailer = OutboundMailer(self.repo, valid_settings)
        result = mailer.send_internal_test()
        # It should pass recipient domain check and fail on missing password
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["error_code"], "SMTP_PASSWORD_MISSING")

    # 9. Evidence preserved
    def test_09_evidence_preserved(self) -> None:
        draft = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(draft["language"], "de")
        self.assertIn("international patient coordination", draft["body_text"])
        context = json.loads(draft["personalization_context"])
        self.assertIn("international patient coordination", context["facts"])

    # 10. Three subjects generated
    def test_10_three_subjects_generated(self) -> None:
        draft = self.repo.get_email_draft(self.draft_id)
        subjects = json.loads(draft["subject_variants"])
        self.assertEqual(len(subjects), 3)
        self.assertTrue(all(isinstance(s, str) and len(s) > 5 for s in subjects))

    # 11. Audit events created for all actions
    def test_11_audit_events_created(self) -> None:
        self.repo.approve_email_draft(self.draft_id, "reviewer@naturwell.com.tr")
        audit_logs = self.repo.list_audit_logs()
        actions = [log["action"] for log in audit_logs]
        self.assertIn("lead_created", actions)
        self.assertIn("campaign_created", actions)
        self.assertTrue("draft_generated" in actions or "draft_created" in actions)
        self.assertIn("draft_approved", actions)

    # 12. No secret appears in logs/responses
    def test_12_no_secret_in_logs(self) -> None:
        audit_logs = self.repo.list_audit_logs()
        send_logs = self.repo.list_send_logs()
        for row in audit_logs:
            details_str = row["details"]
            self.assertNotIn("password", details_str.lower())
            self.assertNotIn("secret", details_str.lower())
        for row in send_logs:
            self.assertNotIn("password", str(dict(row)).lower())

    # 13. Repository closes cleanly
    def test_13_repository_closes_cleanly(self) -> None:
        clean_db_path = str(Path(self.temp.name) / "clean.db")
        with Repository(clean_db_path) as temp_repo:
            self.assertIsNotNone(temp_repo.db)
            temp_repo.add_suppression("clean@test.com", "test")
        self.assertIsNone(temp_repo.db)

    # 14. Repeated test runs do not create SQLite lock
    def test_14_no_sqlite_locks_on_rapid_operations(self) -> None:
        for i in range(20):
            self.repo.add_suppression(f"test{i}@naturwell.com.tr", "bulk_test")
        suppressions = self.repo.list_suppressions(limit=50)
        self.assertGreaterEqual(len(suppressions), 20)

    # 15. TEST_MODE cannot accidentally send to external lead
    def test_15_test_mode_hard_blocks_any_outbound(self) -> None:
        self.repo.approve_email_draft(self.draft_id, "admin@naturwell.com.tr")
        strict_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=False,  # Even with human approval disabled
            hostinger_email_password="real-or-fake-password",
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        mailer = OutboundMailer(self.repo, strict_settings)
        intent_id = self._make_intent(simulation_only=False)
        result = mailer.execute_intent(intent_id)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["error_code"], ("TEST_MODE_EXTERNAL_SEND_BLOCKED", "TEST_MODE_BLOCK"))

    # 16. Draft rejection workflow
    def test_16_draft_rejection_workflow(self) -> None:
        self.repo.reject_email_draft(self.draft_id, "compliance@naturwell.com.tr", "Not suitable sector fit")
        draft = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(draft["status"], "rejected")
        self.assertEqual(draft["rejection_reason"], "Not suitable sector fit")

        # Rejected draft cannot be sent
        mailer = OutboundMailer(self.repo, self.settings)
        intent_id = self._make_intent(simulation_only=False)
        result = mailer.execute_intent(intent_id)
        self.assertEqual(result["status"], "blocked")
        self.assertIn(result["error_code"], ("DRAFT_NOT_APPROVED", "APPROVAL_REQUIRED"))

    # 17. Draft update & subject selection
    def test_17_draft_update_and_selection(self) -> None:
        custom_subject = "Individuelles Gesprächsangebot für Naturwell & Partner"
        self.repo.update_email_draft(
            self.draft_id,
            selected_subject=custom_subject,
            body_text="Aktualisierter Textinhalt.",
        )
        draft = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(draft["selected_subject"], custom_subject)
        self.assertEqual(draft["body_text"], "Aktualisierter Textinhalt.")

    # 18. Lead scoring persistence and calculation
    def test_18_score_calculation_and_persistence(self) -> None:
        lead = self.repo.get_lead(self.lead_id)
        score, rationale = score_lead(lead)
        self.assertGreater(score, 50)
        self.assertIn("Single verified evidence source (+3)", rationale)
        self.repo.update_lead_score(self.lead_id, score, rationale)

        updated = self.repo.get_lead(self.lead_id)
        self.assertEqual(updated["score"], score)
        self.assertIn("Single verified evidence source (+3)", json.loads(updated["score_rationale"]))


if __name__ == "__main__":
    unittest.main()
