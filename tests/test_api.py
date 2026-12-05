from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

try:
    from fastapi.testclient import TestClient
    import naturwell.api as api_module
    from naturwell.config import Settings
    from naturwell.discovery import MockPublicDirectoryAdapter, QualificationEngine
    from naturwell.repository import Repository
    from naturwell.services import OutboundMailer
    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False


@unittest.skipUnless(FASTAPI_AVAILABLE, "FastAPI / TestClient is not installed in the current environment")
class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "api_test.db")
        self.test_repo = Repository(self.db_path)
        self.test_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.test_mailer = OutboundMailer(self.test_repo, self.test_settings)
        self.test_qual_engine = QualificationEngine(self.test_repo)

        # Patch module singletons for isolated testing
        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings

        api_module.repo = self.test_repo
        api_module.mailer = self.test_mailer
        api_module.qualification_engine = self.test_qual_engine
        api_module.settings = self.test_settings

        self.client = TestClient(
            api_module.app,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

    def tearDown(self) -> None:
        api_module.repo = self.orig_repo
        api_module.mailer = self.orig_mailer
        api_module.qualification_engine = self.orig_engine
        api_module.settings = self.orig_settings

        if self.test_repo is not None:
            self.test_repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_01_health_endpoint(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["service"], "naturwell-outreach-agent")
        self.assertTrue(data["test_mode"])
        self.assertTrue(data["require_human_approval"])

    def test_02_lead_lifecycle_api(self) -> None:
        uid = uuid4().hex[:8]
        lead_payload = {
            "company_name": f"API Test Partner {uid} GmbH",
            "website_url": f"https://api-partner-{uid}.de",
            "market": "DE",
            "sector": "Healthcare Consulting",
            "contact_email": f"kontakt@api-partner-{uid}.de",
            "contact_name": "Dr. Sarah Weber",
            "website_languages": ["de", "en"],
            "evidence": [
                {
                    "source_url": f"https://api-partner-{uid}.de/about",
                    "excerpt": "specialized in healthcare travel arrangements",
                    "field": "service",
                }
            ],
        }
        res = self.client.post("/leads", json=lead_payload)
        self.assertEqual(res.status_code, 201)
        lead_id = res.json()["id"]

        # Duplicate lead check via API
        dup_res = self.client.post("/leads", json=lead_payload)
        self.assertEqual(dup_res.status_code, 409)

        # Get lead
        get_res = self.client.get(f"/leads/{lead_id}")
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()["company_name"], f"API Test Partner {uid} GmbH")

        # Create Campaign
        camp_res = self.client.post("/campaigns", json={"name": "API Test Campaign", "market": "DE"})
        self.assertEqual(camp_res.status_code, 201)
        campaign_id = camp_res.json()["id"]

        # Create Draft
        draft_res = self.client.post(f"/drafts/{lead_id}?campaign_id={campaign_id}")
        self.assertEqual(draft_res.status_code, 201)
        draft_data = draft_res.json()
        draft_id = draft_data["id"]
        self.assertEqual(draft_data["language"], "de")
        self.assertEqual(len(draft_data["subjects"]), 3)
        self.assertIsNotNone(draft_data["score"])

        # Unapproved send attempt
        send_res = self.client.post(f"/drafts/{draft_id}/send")
        self.assertEqual(send_res.status_code, 200)
        self.assertEqual(send_res.json()["status"], "blocked")
        self.assertEqual(send_res.json()["error_code"], "APPROVAL_REQUIRED")

        # Approve draft
        approve_res = self.client.post(f"/drafts/{draft_id}/approve", json={"actor": "lead_manager@naturwell.com.tr"})
        self.assertEqual(approve_res.status_code, 200)
        self.assertEqual(approve_res.json()["status"], "approved")

        # Approved send attempt in TEST_MODE
        send_res2 = self.client.post(f"/drafts/{draft_id}/send")
        self.assertEqual(send_res2.status_code, 200)
        self.assertEqual(send_res2.json()["status"], "blocked")
        self.assertEqual(send_res2.json()["error_code"], "TEST_MODE_EXTERNAL_SEND_BLOCKED")

    def test_03_suppression_api(self) -> None:
        sup_res = self.client.post("/suppressions", json={"email": "do-not-contact@domain.com", "reason": "gdpr_opt_out"})
        self.assertEqual(sup_res.status_code, 201)

        list_res = self.client.get("/suppressions")
        self.assertEqual(list_res.status_code, 200)
        emails = [item["email"] for item in list_res.json()]
        self.assertIn("do-not-contact@domain.com", emails)

        del_res = self.client.delete("/suppressions/do-not-contact@domain.com")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["status"], "removed")

    def test_04_logs_endpoints(self) -> None:
        audit_res = self.client.get("/audit-logs")
        self.assertEqual(audit_res.status_code, 200)
        self.assertIsInstance(audit_res.json(), list)

        send_res = self.client.get("/send-logs")
        self.assertEqual(send_res.status_code, 200)
        self.assertIsInstance(send_res.json(), list)

    def test_05_discovery_api_lifecycle(self) -> None:
        run_res = self.client.post("/discovery/run", json={"query": "coordination", "market": "DE", "limit": 3, "auto_qualify": True})
        self.assertEqual(run_res.status_code, 200)
        run_data = run_res.json()
        self.assertEqual(run_data["status"], "completed")
        self.assertGreater(run_data["candidates_discovered"], 0)

        # List candidates
        cand_list_res = self.client.get("/discovery/candidates")
        self.assertEqual(cand_list_res.status_code, 200)
        candidates = cand_list_res.json()
        self.assertGreater(len(candidates), 0)

        first_cand = candidates[0]
        cid = first_cand["id"]

        # Qualify single candidate
        qual_res = self.client.post(f"/discovery/candidates/{cid}/qualify")
        self.assertEqual(qual_res.status_code, 200)

        # If qualified, test promote
        if qual_res.json()["status"] == "qualified":
            promote_res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "api_tester@naturwell.com.tr"})
            self.assertEqual(promote_res.status_code, 200)
            self.assertEqual(promote_res.json()["status"], "promoted")


    def test_06_discovery_api_mock_vs_live(self) -> None:
        # Mock adapter run
        mock_run = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "medical",
            "market": "DE",
            "limit": 2,
            "auto_qualify": True,
        })
        self.assertEqual(mock_run.status_code, 200)
        self.assertEqual(mock_run.json()["adapter_type"], "mock")

        # Live adapter run with mock fetcher/search provider
        from naturwell.discovery import LiveWebDiscoveryAdapter, MockWebSearchProvider
        from naturwell.scraper import EvidenceScraper, ImpressumParser, RobotsGuard, SafeHttpFetcher

        mock_search = MockWebSearchProvider({
            "medical": ["https://api-live-partner.de"]
        })
        mock_pages = {
            "https://api-live-partner.de": (
                (
                    "<html><head><title>API Live Partner GmbH</title></head>"
                    "<body><a href='/impressum'>Impressum</a>"
                    "<p>Patientenkoordination und Medical Travel Partnerschaften in turkey.</p></body></html>"
                ).encode("utf-8"),
                200,
                "text/html"
            ),
            "https://api-live-partner.de/impressum": (
                (
                    "<html><body><h1>Impressum</h1><p>API Live Partner GmbH</p>"
                    "<p>Geschäftsführer: Klaus Bauer</p>"
                    "<p>E-Mail: partner@api-live-partner.de</p></body></html>"
                ).encode("utf-8"),
                200,
                "text/html"
            ),
        }
        mock_fetcher = SafeHttpFetcher(
            dns_resolver=lambda h: ["194.25.0.1"],
            transport=lambda u, h, t: mock_pages.get(u.rstrip("/"), (b"404", 404, "text/html")),
        )
        custom_live_adapter = LiveWebDiscoveryAdapter(
            search_provider=mock_search,
            fetcher=mock_fetcher,
            robots_guard=RobotsGuard(),
            impressum_parser=ImpressumParser(),
            evidence_scraper=EvidenceScraper(),
        )

        # Patch factory temporarily
        import naturwell.api as target_api
        orig_factory = target_api.get_discovery_adapter
        target_api.get_discovery_adapter = lambda adapter_type, settings=None, **kwargs: (
            custom_live_adapter if adapter_type == "live" else orig_factory(adapter_type, settings, **kwargs)
        )

        try:
            live_run = self.client.post("/discovery/run", json={
                "adapter_type": "live",
                "query": "medical",
                "market": "DE",
                "limit": 2,
                "search_depth": 1,
                "fetch_impressum": True,
                "auto_qualify": True,
            })
            self.assertEqual(live_run.status_code, 200)
            res_data = live_run.json()
            self.assertEqual(res_data["adapter_type"], "live")
            self.assertEqual(res_data["candidates_discovered"], 1)
            self.assertEqual(res_data["candidates_qualified"], 1)
        finally:
            target_api.get_discovery_adapter = orig_factory

    def test_07_discovery_api_invalid_adapter_type_rejected(self) -> None:
        bad_res = self.client.post("/discovery/run", json={
            "adapter_type": "invalid_engine",
            "query": "medical",
            "market": "DE",
        })
        self.assertEqual(bad_res.status_code, 422)

    def test_08_discovery_api_limit_validation(self) -> None:
        # Limit > 50 must be rejected by Pydantic Field validation
        bad_limit = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "medical",
            "limit": 100,
        })
        self.assertEqual(bad_limit.status_code, 422)

    def test_09_discovery_api_fetch_impressum_flag(self) -> None:
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "wellness",
            "market": "DE",
            "limit": 2,
            "fetch_impressum": False,
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "completed")

    def test_10_discovery_candidates_not_auto_promoted(self) -> None:
        # Initial lead count
        initial_leads = len(self.test_repo.list_leads())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "medical",
            "market": "DE",
            "limit": 5,
            "auto_qualify": True,
        })
        self.assertEqual(res.status_code, 200)
        # Leads count must be completely unchanged
        after_leads = len(self.test_repo.list_leads())
        self.assertEqual(initial_leads, after_leads)


if __name__ == "__main__":
    unittest.main()
