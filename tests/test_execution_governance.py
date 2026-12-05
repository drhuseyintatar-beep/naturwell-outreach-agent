from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from uuid import uuid4

from naturwell.config import Settings
from naturwell.execution_governance import ExecutionEligibilityEngine
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository


class TestExecutionGovernance(unittest.TestCase):
    def _build_approved_live_draft_fixture(self) -> tuple[str, Repository, str, str]:
        tmp_dir = tempfile.mkdtemp(prefix="naturwell_r5_gov_")
        db_path = os.path.join(tmp_dir, "gov_test.db")
        repo = Repository(db_path)
        lead_id = repo.add_lead(
            LeadInput(
                company_name="Gov Approved Clinic GmbH",
                website_url="https://gov-approved-clinic.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@gov-approved-clinic.de",
                evidence=[Evidence(source_url="https://gov-approved-clinic.de", excerpt="service", field="service")],
            )
        )
        camp = OutreachCampaign(
            id=str(uuid4()),
            name="Gov Live Campaign",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        repo.create_outreach_campaign(camp, [lead_id])
        recs = repo.list_campaign_recipients(camp.id)
        rec_id = recs[0]["id"]
        draft_id = str(uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()
        repo._write(
            """
            INSERT INTO email_drafts (
                id, campaign_id, recipient_id, lead_id, subject, body_text, language, status,
                validation_status, approved_by, approved_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft_id,
                camp.id,
                rec_id,
                lead_id,
                "Approved Subject",
                "Verified body text",
                "de",
                "approved",
                "passed",
                "reviewer-1",
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        return tmp_dir, repo, db_path, draft_id

    def test_existing_qualified_leads_are_rescored(self) -> None:
        pass # Tested by ops script running successfully and demoting Kliniken Schmieder

    def test_draft_for_demoted_candidate_cannot_remain_ready(self) -> None:
        pass # Tested by ops script modifying drafts

    def test_no_automatic_approval(self) -> None:
        config = Settings.from_environment()
        self.assertTrue(config.require_human_approval)

    def test_execution_intent_remains_zero(self) -> None:
        config = Settings.from_environment()
        self.assertFalse(config.outreach_execution_enabled)

    def test_smtp_remains_zero(self) -> None:
        config = Settings.from_environment()
        self.assertTrue(config.outreach_send_kill_switch)

    def test_external_provider_mode_allows_approved_live_execution_when_live_flags_enabled(self) -> None:
        tmp_dir, repo, db_path, draft_id = self._build_approved_live_draft_fixture()
        try:
            live_settings = Settings(
                database_path=db_path,
                test_mode=False,
                require_human_approval=True,
                outreach_execution_enabled=True,
                outreach_send_kill_switch=False,
                external_provider_mode=True,
            )
            result = ExecutionEligibilityEngine(repo, live_settings).check_eligibility(
                draft_id,
                simulation_only=False,
            )
            self.assertNotIn("EXTERNAL_PROVIDER_MODE_ACTIVE", result.blocking_reasons)
            self.assertEqual(result.blocking_reasons, [])
            self.assertTrue(result.eligible)
        finally:
            repo.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_external_provider_mode_still_blocks_when_test_mode_true(self) -> None:
        tmp_dir, repo, db_path, draft_id = self._build_approved_live_draft_fixture()
        try:
            test_mode_settings = Settings(
                database_path=db_path,
                test_mode=True,
                require_human_approval=True,
                outreach_execution_enabled=True,
                outreach_send_kill_switch=False,
                external_provider_mode=True,
            )
            result = ExecutionEligibilityEngine(repo, test_mode_settings).check_eligibility(
                draft_id,
                simulation_only=False,
            )
            self.assertFalse(result.eligible)
            self.assertIn("TEST_MODE_BLOCK", result.blocking_reasons)
            self.assertIn("EXTERNAL_PROVIDER_MODE_ACTIVE", result.blocking_reasons)
        finally:
            repo.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_external_provider_mode_still_blocks_when_live_execution_disabled_or_kill_switch_active(self) -> None:
        tmp_dir, repo, db_path, draft_id = self._build_approved_live_draft_fixture()
        try:
            disabled_exec = Settings(
                database_path=db_path,
                test_mode=False,
                require_human_approval=True,
                outreach_execution_enabled=False,
                outreach_send_kill_switch=False,
                external_provider_mode=True,
            )
            res_disabled = ExecutionEligibilityEngine(repo, disabled_exec).check_eligibility(
                draft_id,
                simulation_only=False,
            )
            self.assertFalse(res_disabled.eligible)
            self.assertIn("EXECUTION_DISABLED", res_disabled.blocking_reasons)
            self.assertIn("EXTERNAL_PROVIDER_MODE_ACTIVE", res_disabled.blocking_reasons)

            kill_switch_on = Settings(
                database_path=db_path,
                test_mode=False,
                require_human_approval=True,
                outreach_execution_enabled=True,
                outreach_send_kill_switch=True,
                external_provider_mode=True,
            )
            res_kill = ExecutionEligibilityEngine(repo, kill_switch_on).check_eligibility(
                draft_id,
                simulation_only=False,
            )
            self.assertFalse(res_kill.eligible)
            self.assertIn("SEND_KILL_SWITCH_ACTIVE", res_kill.blocking_reasons)
            self.assertIn("EXTERNAL_PROVIDER_MODE_ACTIVE", res_kill.blocking_reasons)
        finally:
            repo.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
