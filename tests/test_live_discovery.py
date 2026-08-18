from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path

from uuid import uuid4

from naturwell.config import Settings
from naturwell.discovery import (
    LiveWebDiscoveryAdapter,
    MockWebSearchProvider,
    QualificationEngine,
)
from naturwell.models import EmailDraft, Evidence, ExecutionIntent, LeadInput, OutreachCampaign
from naturwell.repository import Repository, now
from naturwell.scraper import (
    EvidenceScraper,
    ImpressumParser,
    RobotsGuard,
    SafeHttpFetcher,
)
from naturwell.services import OutboundMailer, build_outreach_draft_content


class LiveDiscoveryTests(unittest.TestCase):
    """Offline, deterministic test suite for LiveWebDiscoveryAdapter using mock transport and simulated HTML responses."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "live_discovery_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.engine = QualificationEngine(self.repo)

        # Mock HTML responses mapped by URL
        self.pages: dict[str, tuple[str, int, str]] = {
            "https://bavaria-medical-travel.de": (
                """
                <!DOCTYPE html>
                <html>
                <head><title>Bavaria Medical Travel - Partner Portal</title></head>
                <body>
                    <header><a href="/impressum">Impressum</a> | <a href="/leistungen">Leistungen</a></header>
                    <h1>Internationale Patientenvermittlung & Medical Travel</h1>
                    <p>Wir koordinieren Patienten und Partner für spezialisierte Rehabilitation und Kuraufenthalte in Türkiye partner.</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
            "https://bavaria-medical-travel.de/impressum": (
                """
                <!DOCTYPE html>
                <html>
                <body>
                    <h1>Impressum</h1>
                    <p>Bavaria Medical Travel GmbH<br>Kaufingerstraße 15, 80331 München</p>
                    <p>Geschäftsführer: Dr. Markus Lindner</p>
                    <p>Kontakt: info@bavaria-medical-travel.de</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
            "https://bavaria-medical-travel.de/leistungen": (
                """
                <!DOCTYPE html>
                <html>
                <body>
                    <h2>Unsere Leistungen</h2>
                    <p>Strukturierte Kooperation mit internationalen Kliniken und Vorsorge Zentren.</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
            "https://hanseatic-health-bridge.de": (
                """
                <!DOCTYPE html>
                <html>
                <head><title>Hanseatic Health Bridge AG</title></head>
                <body>
                    <p>Hanseatic Health Bridge AG</p>
                    <p>Vorstand: Janina Voss</p>
                    <p>E-Mail: partner [at] hanseatic-health-bridge.de</p>
                    <p>Patientenkoordination für anspruchsvolle Auslandsbehandlung und Klinikaufenthalte.</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
            "https://inaccessible-clinic.de": (
                "",
                500,
                "text/html",
            ),
            "https://no-evidence-corp.de": (
                """
                <html>
                <body>
                    <h1>Logistics Corp GmbH</h1>
                    <p>Geschäftsführer: Hans Schmidt</p>
                    <p>E-Mail: info@logistics-corp.de</p>
                    <p>Wir transportieren Fracht und Container weltweit.</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
        }

        # Mock transport returning pre-defined pages
        def mock_transport(url: str, headers: dict[str, str], timeout: float) -> tuple[bytes, int, str]:
            cleaned = url.rstrip("/")
            if url in self.pages:
                body, code, ctype = self.pages[url]
                return body.encode("utf-8"), code, ctype
            if cleaned in self.pages:
                body, code, ctype = self.pages[cleaned]
                return body.encode("utf-8"), code, ctype
            return b"Not Found", 404, "text/html"

        # Mock DNS resolver allowing simulated public domains
        def mock_dns(host: str) -> list[str]:
            return ["194.25.0.1"]

        self.fetcher = SafeHttpFetcher(
            dns_resolver=mock_dns,
            transport=mock_transport,
        )
        self.robots = RobotsGuard()
        self.search_provider = MockWebSearchProvider({
            "medical": [
                "https://bavaria-medical-travel.de",
                "https://hanseatic-health-bridge.de",
            ],
            "inaccessible": [
                "https://inaccessible-clinic.de",
            ],
            "no_evidence": [
                "https://no-evidence-corp.de",
            ],
        })
        self.adapter = LiveWebDiscoveryAdapter(
            search_provider=self.search_provider,
            fetcher=self.fetcher,
            robots_guard=self.robots,
            impressum_parser=ImpressumParser(),
            evidence_scraper=EvidenceScraper(),
        )

    def tearDown(self) -> None:
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. Search Result -> Candidate with Impressum and Evidence
    def test_01_search_result_to_candidate(self) -> None:
        candidates = self.adapter.discover(query="medical", market="DE", limit=5)
        self.assertEqual(len(candidates), 2)

        # Candidate 1: Bavaria Medical Travel GmbH
        c1 = candidates[0]
        self.assertEqual(c1.company_name, "Bavaria Medical Travel GmbH")
        self.assertEqual(c1.contact_name, "Dr. Markus Lindner")
        self.assertEqual(c1.contact_email, "info@bavaria-medical-travel.de")
        self.assertEqual(c1.website_url.rstrip("/"), "https://bavaria-medical-travel.de")
        self.assertGreaterEqual(len(c1.evidence), 1)

        # Candidate 2: Hanseatic Health Bridge AG (single-page Impressum & deobfuscated email)
        c2 = candidates[1]
        self.assertEqual(c2.company_name, "Hanseatic Health Bridge AG")
        self.assertEqual(c2.contact_name, "Janina Voss")
        self.assertEqual(c2.contact_email, "partner@hanseatic-health-bridge.de")
        self.assertGreaterEqual(len(c2.evidence), 1)

    # 2. Robots.txt Disallow Prevents Crawling
    def test_02_robots_disallow_skips_candidate(self) -> None:
        # Explicitly disallow bavaria-medical-travel.de in robots.txt
        self.robots.set_robots_content(
            "https://bavaria-medical-travel.de",
            "User-agent: *\nDisallow: /\n",
        )
        candidates = self.adapter.discover(query="medical", market="DE", limit=5)
        # Should skip bavaria and only return hanseatic
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].company_name, "Hanseatic Health Bridge AG")

    # 3. Inaccessible Website Gracefully Handled
    def test_03_inaccessible_website_handled_gracefully(self) -> None:
        candidates = self.adapter.discover(query="inaccessible", market="DE", limit=5)
        self.assertEqual(len(candidates), 0)

    # 4. Live Candidate Enters Qualification Engine & Qualifies
    def test_04_live_candidate_qualification_and_promotion(self) -> None:
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        c = candidates[0]

        # Save to candidate repository
        cid = self.repo.add_candidate(c)
        status, score, rationale, reason = self.engine.qualify_candidate(c)

        self.assertEqual(status, "qualified")
        self.assertGreaterEqual(score, 50)
        self.repo.update_candidate_qualification(cid, status, score, rationale, reason)

        # Promote to official Lead
        lead_id = self.repo.promote_candidate_to_lead(cid, actor="live_pipeline")
        self.assertIsNotNone(lead_id)

        # Verify lead created and evidence preserved
        lead = self.repo.get_lead(lead_id)
        self.assertEqual(lead["company_name"], "Bavaria Medical Travel GmbH")
        self.assertEqual(lead["score"], score)

    # 5. Missing Evidence Candidate Rejected by Qualification Engine
    def test_05_missing_evidence_candidate_rejected(self) -> None:
        candidates = self.adapter.discover(query="no_evidence", market="DE", limit=5)
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(len(c.evidence), 0)

        status, score, rationale, reason = self.engine.qualify_candidate(c)
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "MISSING_EVIDENCE")

    # 6. Duplicate Website Against Existing Lead Rejected
    def test_06_duplicate_website_against_existing_lead_rejected(self) -> None:
        # Pre-insert existing lead
        self.repo.add_lead(
            LeadInput(
                company_name="Bavaria Medical Travel Existing",
                website_url="https://bavaria-medical-travel.de",
                market="DE",
                sector="Healthcare",
                contact_email="prior@bavaria-medical.de",
                evidence=[Evidence("https://bavaria-medical-travel.de", "care", "service")],
            )
        )
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        status, score, rationale, reason = self.engine.qualify_candidate(candidates[0])
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "DUPLICATE_EXISTING_LEAD")

    # 7. Duplicate Email Against Existing Lead Rejected
    def test_07_duplicate_email_against_existing_lead_rejected(self) -> None:
        self.repo.add_lead(
            LeadInput(
                company_name="Different Company",
                website_url="https://different-company.de",
                market="DE",
                sector="Healthcare",
                contact_email="info@bavaria-medical-travel.de",
                evidence=[Evidence("https://different-company.de", "care", "service")],
            )
        )
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        status, score, rationale, reason = self.engine.qualify_candidate(candidates[0])
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "DUPLICATE_EXISTING_LEAD_EMAIL")

    # 8. Suppressed Recipient Rejected
    def test_08_suppressed_recipient_rejected(self) -> None:
        self.repo.add_suppression("info@bavaria-medical-travel.de", "gdpr_opt_out")
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        status, score, rationale, reason = self.engine.qualify_candidate(candidates[0])
        self.assertEqual(status, "rejected")
        self.assertEqual(reason, "SUPPRESSED_RECIPIENT")

    # 9. No Fabricated Evidence Verification
    def test_09_no_fabricated_evidence(self) -> None:
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        for c in candidates:
            for ev in c.evidence:
                source = self.pages.get(ev.source_url) or self.pages.get(ev.source_url.rstrip("/"))
                self.assertIsNotNone(source)
                self.assertTrue(ev.excerpt in " ".join(source[0].split()))

    # 10. No SMTP Send Invocation on Promoted Live Leads
    def test_10_no_smtp_send_on_promoted_live_lead(self) -> None:
        candidates = self.adapter.discover(query="medical", market="DE", limit=1)
        cid = self.repo.add_candidate(candidates[0])
        self.repo.update_candidate_qualification(cid, "qualified", 85, ["fit"], "Passed")
        lead_id = self.repo.promote_candidate_to_lead(cid, actor="operator")

        lead = self.repo.get_lead(lead_id)
        camp = OutreachCampaign(
            id=str(uuid4()),
            name="Live Discovery Pilot",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        camp_id = self.repo.create_outreach_campaign(camp, [lead_id])
        recs = self.repo.list_campaign_recipients(camp_id)
        recipient_id = recs[0]["id"]
        lang, subs, body, context = build_outreach_draft_content(lead, "de")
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

        # Send attempt without approval is strictly blocked
        safe_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        mailer = OutboundMailer(self.repo, safe_settings)
        res = mailer.execute_intent(intent.id)
        self.assertEqual(res["status"], "blocked")
        self.assertIn(res["error_code"], ("DRAFT_NOT_APPROVED", "APPROVAL_REQUIRED"))


if __name__ == "__main__":
    unittest.main()
