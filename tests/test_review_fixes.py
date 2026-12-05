"""Regression tests for the code-review findings fixed on fix/review-critical-findings.

K1  Simulation must not lock an approved draft or its recipient out of the live send.
K2  Draft validation is fail-closed: new drafts start "pending", edits reset it.
K3  Audit identities (approved_by, rejected_by) come from the authenticated caller.
O1  The legacy /drafts/{id}/send path is retired and never reaches SMTP.
O4  SMTP diagnostics are not blocked in production.
O5  Config and metrics endpoints require authentication.
"""
from __future__ import annotations

import gc
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from uuid import uuid4

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.execution_governance import ExecutionEligibilityEngine
from naturwell.models import EmailDraft, Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer, build_outreach_draft_content

ADMIN = {"X-Test-Actor": "test-admin", "X-Test-Role": "admin"}


class ReviewFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "review_fixes.db")
        self.repo = Repository(self.db_path)
        # Live gates open except TEST_MODE, so eligibility shows every other reason.
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            hostinger_email="info@naturwell.com.tr",
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Review Fix Klinik GmbH",
                website_url="https://review-fix-klinik.de",
                market="DE",
                sector="International Patient Coordination",
                contact_email="kontakt@review-fix-klinik.de",
                evidence=[Evidence("https://review-fix-klinik.de", "Patientenkoordination", "service")],
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Review Fix Campaign",
                market="DE",
                language="de",
                status="running",
                execution_enabled=True,
                send_kill_switch=False,
            ),
            [self.lead_id],
        )
        self.recipient_id = self.repo.list_campaign_recipients(self.campaign_id)[0]["id"]

        self._orig = (api_module.repo, api_module.mailer, api_module.settings)
        api_module.repo = self.repo
        api_module.mailer = OutboundMailer(self.repo, self.settings)
        api_module.settings = self.settings
        self.client = TestClient(api_module.app, headers=ADMIN)

    def tearDown(self) -> None:
        api_module.repo, api_module.mailer, api_module.settings = self._orig
        self.repo.close() if hasattr(self.repo, "close") else None
        gc.collect()
        self.temp.cleanup()

    def _make_draft(self, validation_status: str | None = None) -> str:
        lead = self.repo.get_lead(self.lead_id)
        lang, subjects, body, context = build_outreach_draft_content(lead, "de")
        draft = EmailDraft(
            id=str(uuid4()),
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
        )
        if validation_status is not None:
            draft = replace(draft, validation_status=validation_status)
        self.repo.create_email_draft(draft)
        return draft.id

    def _live_blockers(self, draft_id: str) -> list[str]:
        engine = ExecutionEligibilityEngine(self.repo, self.settings)
        return engine.check_eligibility(draft_id, simulation_only=False).blocking_reasons

    # --- K1 -----------------------------------------------------------------
    def test_k1_simulate_send_keeps_draft_sendable(self) -> None:
        draft_id = self._make_draft("passed")
        self.repo.approve_email_draft(draft_id, "reviewer")
        res = self.client.post(f"/outreach/drafts/{draft_id}/simulate-send")
        self.assertEqual(res.status_code, 200, res.text)

        blockers = self._live_blockers(draft_id)
        # Only TEST_MODE should stand between this draft and a live send.
        self.assertEqual(blockers, ["TEST_MODE_BLOCK"])

    def test_k1_simulation_intent_does_not_block_live_recipient(self) -> None:
        draft_id = self._make_draft("passed")
        self.repo.approve_email_draft(draft_id, "reviewer")
        res = self.client.post("/outreach/execution/simulate", json={"draft_id": draft_id})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["status"], "simulated")

        blockers = self._live_blockers(draft_id)
        self.assertNotIn("PRIOR_EXECUTION_EXISTS", blockers)
        self.assertNotIn("RECIPIENT_COOLDOWN_ACTIVE", blockers)
        # A second dry run is still de-duplicated.
        sim_blockers = ExecutionEligibilityEngine(self.repo, self.settings).check_eligibility(
            draft_id, simulation_only=True
        ).blocking_reasons
        self.assertIn("PRIOR_EXECUTION_EXISTS", sim_blockers)

    # --- K2 -----------------------------------------------------------------
    def test_k2_new_draft_is_pending_and_not_sendable(self) -> None:
        draft_id = self._make_draft()
        self.assertEqual(self.repo.get_email_draft(draft_id)["validation_status"], "pending")
        self.repo.approve_email_draft(draft_id, "reviewer")
        self.assertIn("DRAFT_VALIDATION_FAILED", self._live_blockers(draft_id))

    def test_k2_edit_resets_and_reruns_validation(self) -> None:
        draft_id = self._make_draft("passed")
        row = self.repo.update_email_draft(draft_id=draft_id, body_text="Neuer Text", actor="op")
        self.assertEqual(row["validation_status"], "pending")

        res = self.client.patch(
            f"/outreach/drafts/{draft_id}",
            json={"body_text": "Wir sind ISO 9001 zertifiziert und steigern Ihren Umsatz um 45%."},
        )
        self.assertEqual(res.status_code, 200, res.text)
        stored = self.repo.get_email_draft(draft_id)
        # The guard ran on the edited text: unverifiable claims fail it.
        self.assertEqual(stored["validation_status"], "failed")

    def test_k2_generate_drafts_validates_on_creation(self) -> None:
        res = self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        self.assertEqual(res.status_code, 200, res.text)
        draft = self.repo.list_email_drafts(self.campaign_id)[0]
        self.assertIn(draft["validation_status"], ("passed", "failed", "needs_review"))
        self.assertNotEqual(draft["validation_status"], "pending")

    def test_k2_approval_rejects_every_failed_status(self) -> None:
        for status in ("failed", "validation_failed", "error"):
            draft_id = self._make_draft()
            self.repo.update_email_draft_validation(draft_id, status, ["X"])
            with self.assertRaises(ValueError):
                self.repo.approve_email_draft(draft_id, "reviewer")
            # Let the next iteration create a fresh draft for the same recipient.
            self.repo._connection.execute("DELETE FROM email_draft_versions WHERE draft_id = ?", (draft_id,))
            self.repo._connection.execute("DELETE FROM email_drafts WHERE id = ?", (draft_id,))
            self.repo._connection.commit()

    # --- K3 -----------------------------------------------------------------
    def test_k3_body_actor_cannot_impersonate_approver(self) -> None:
        draft_id = self._make_draft("passed")
        res = self.client.post(
            f"/outreach/drafts/{draft_id}/approve",
            json={"actor": "dr-huseyin"},
            headers={"X-Test-Actor": "real-reviewer", "X-Test-Role": "reviewer"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["approved_by"], "real-reviewer")

    # --- O1 -----------------------------------------------------------------
    def test_o1_legacy_send_never_reaches_smtp(self) -> None:
        legacy_campaign = self.repo.add_campaign("Legacy", "DE")
        legacy_draft = self.repo.create_draft(self.lead_id, legacy_campaign, "de", ["Sub"], "Body", [])
        self.repo.approve_draft(legacy_draft, "reviewer")
        live_settings = replace(self.settings, test_mode=False, hostinger_email_password="x")
        with mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            result = OutboundMailer(self.repo, live_settings).send_draft(legacy_draft)
            res = self.client.post(f"/drafts/{legacy_draft}/send")
        smtp.assert_not_called()
        self.assertEqual(result["error_code"], "LEGACY_SEND_RETIRED")
        self.assertEqual(res.status_code, 410)

    # --- O4 -----------------------------------------------------------------
    def test_o4_smtp_verify_not_blocked_in_production(self) -> None:
        live_settings = replace(self.settings, test_mode=False, hostinger_email_password="")
        result = OutboundMailer(self.repo, live_settings).verify_smtp()
        self.assertEqual(result["error_code"], "SMTP_PASSWORD_MISSING")

    # --- O5 -----------------------------------------------------------------
    def test_o5_config_and_metrics_require_auth(self) -> None:
        anon = TestClient(api_module.app)
        self.assertEqual(anon.get("/health/config").status_code, 401)
        self.assertEqual(anon.get("/metrics/summary").status_code, 401)
        viewer = {"X-Test-Actor": "v", "X-Test-Role": "viewer"}
        self.assertEqual(anon.get("/health/config", headers=viewer).status_code, 200)
        self.assertEqual(anon.get("/metrics/summary", headers=viewer).status_code, 200)


if __name__ == "__main__":
    unittest.main()
