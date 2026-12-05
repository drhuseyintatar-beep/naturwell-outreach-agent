from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import Evidence, LeadInput, OutreachCampaign
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class AIOutreachTests(unittest.TestCase):
    """Unit tests for Evidence-Grounded AI Outreach Intelligence Engine & Generation."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "ai_outreach_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            max_ai_generations_per_draft=3,
            max_ai_generations_per_campaign=10,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings

        api_module.repo = self.repo
        api_module.mailer = self.mailer
        api_module.qualification_engine = self.qual_engine
        api_module.settings = self.settings

        self.client = TestClient(
            api_module.app,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

        # Setup Lead, Campaign, Recipient & Initial Draft
        self.lead_id = self.repo.add_lead(LeadInput(
            company_name="Frankfurt Health Concierge GmbH",
            website_url="https://frankfurt-health-concierge.de",
            market="DE",
            sector="Patient Coordination",
            contact_email="dialog@frankfurt-health-concierge.de",
            contact_name="Dr. Marcus Weber",
            evidence=[Evidence(source_url="https://frankfurt-health-concierge.de", excerpt="Exzellente Patientenbetreuung und Nachsorge", field="service")],
        ))

        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()),
                name="Frankfurt Medical Campaign",
                market="DE",
                language="de",
                status="draft",
            ),
            lead_ids=[self.lead_id],
        )

        # Generate initial template draft
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        drafts = self.repo.list_email_drafts(self.campaign_id)
        self.draft_id = drafts[0]["id"]

    def tearDown(self) -> None:
        api_module.repo = self.orig_repo
        api_module.mailer = self.orig_mailer
        api_module.qualification_engine = self.orig_engine
        api_module.settings = self.orig_settings

        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. AI Generation produces 3 distinct subject variants
    def test_01_ai_generation_produces_three_subject_variants(self) -> None:
        res = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(len(data["subject_variants"]), 3)
        self.assertEqual(len(set(data["subject_variants"])), 3)
        self.assertIn("Frankfurt Health Concierge GmbH", data["subject_variants"][0])

    # 2. Evidence references and grounding preserved
    def test_02_evidence_references_and_grounding_preserved(self) -> None:
        res = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertIn("https://frankfurt-health-concierge.de", data["evidence_references"])
        context = data["personalization_context"]
        self.assertIn("Exzellente Patientenbetreuung und Nachsorge", context["VERIFIED_FACTS"])
        self.assertIn("Exzellente Patientenbetreuung und Nachsorge", data["body_text"])
        self.assertIn("Dr. Marcus Weber", data["body_text"])

    # 3. Multilingual AI generation (Turkish / English)
    def test_03_multilingual_ai_generation(self) -> None:
        res_tr = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai", json={"preferred_language": "tr"})
        self.assertEqual(res_tr.status_code, 200)
        data_tr = res_tr.json()
        self.assertIn("İş Birliği Fırsatı", data_tr["subject_variants"][0])
        self.assertIn("Merhaba Dr. Marcus Weber", data_tr["body_text"])

    # 4. Version increments on AI generation
    def test_04_version_increments_on_ai_generation(self) -> None:
        initial_draft = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(initial_draft["version"], 1)

        self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        draft_after_ai = self.repo.get_email_draft(self.draft_id)
        self.assertEqual(draft_after_ai["version"], 2)

        # Version history contains both versions
        versions = self.repo.list_email_draft_versions(self.draft_id)
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0]["version"], 1)
        self.assertEqual(versions[1]["version"], 2)
        self.assertIn("AI Generation", versions[1]["change_summary"])

    # 5. Prompt version & provider metadata persisted
    def test_05_prompt_version_and_provider_persisted(self) -> None:
        res = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["provider"], "mock")
        self.assertEqual(data["model"], "naturwell-outreach-v1")
        self.assertEqual(data["prompt_version"], "v1")
        self.assertEqual(data["validation_status"], "passed")
        self.assertEqual(data["confidence_score"], 1.0)

        # Get latest generation endpoint
        get_res = self.client.get(f"/outreach/drafts/{self.draft_id}/generation")
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()["id"], data["id"])

    # 6. Draft AI generation rate limiting
    def test_06_draft_generation_rate_limit(self) -> None:
        # Limit is set to 3 in setUp
        for _ in range(3):
            r = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
            self.assertEqual(r.status_code, 200)

        # 4th call exceeds limit
        r_over = self.client.post(f"/outreach/drafts/{self.draft_id}/generate-ai")
        self.assertEqual(r_over.status_code, 429)
        self.assertIn("AI_GENERATION_LIMIT_EXCEEDED", r_over.json()["detail"])

    # 7. Campaign batch AI generation
    def test_07_campaign_batch_ai_generation(self) -> None:
        batch_res = self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-ai")
        self.assertEqual(batch_res.status_code, 200)
        data = batch_res.json()

        self.assertEqual(data["campaign_id"], self.campaign_id)
        self.assertEqual(data["generated_count"], 1)
        self.assertEqual(data["validated_passed_count"], 1)
        self.assertEqual(data["validated_issues_count"], 0)


if __name__ == "__main__":
    unittest.main()
