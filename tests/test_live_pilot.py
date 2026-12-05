from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import (
    DiscoveryMetrics,
    DiscoveryQueryStrategy,
    LiveWebDiscoveryAdapter,
    MockWebSearchProvider,
    QualificationEngine,
    SearchResult,
    get_discovery_adapter,
    get_search_provider,
)
from naturwell.models import DiscoveryCandidate, DiscoveryJob, DiscoveryRun, Evidence
from naturwell.repository import Repository
from naturwell.scraper import (
    EvidenceScraper,
    ImpressumParser,
    RobotsGuard,
    SafeHttpFetcher,
)
from naturwell.services import OutboundMailer


def mock_dns_resolver(host: str) -> list[str]:
    if host in {"127.0.0.1", "localhost", "169.254.169.254"}:
        return [host]
    return ["194.25.0.1"]


class MockTransportFetcher(SafeHttpFetcher):
    """Offline, deterministic HTTP fetcher simulating safe public web responses."""

    def __init__(self, pages: dict[str, tuple[str, int, str]] | None = None):
        self.pages = pages or {}
        self.fetch_calls: list[str] = []

        def mock_transport(url: str, headers: dict[str, str], timeout: float) -> tuple[bytes, int, str]:
            self.fetch_calls.append(url)
            clean_url = url.rstrip("/")
            if url in self.pages:
                body, code, ctype = self.pages[url]
                return body.encode("utf-8"), code, ctype
            if clean_url in self.pages:
                body, code, ctype = self.pages[clean_url]
                return body.encode("utf-8"), code, ctype
            return b"Not Found", 404, "text/html"

        super().__init__(
            dns_resolver=mock_dns_resolver,
            transport=mock_transport,
        )


class LivePilotTests(unittest.TestCase):
    """Offline comprehensive test suite for Phase 3.5 Controlled Live Discovery Pilot."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "live_pilot_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            search_provider="mock",
            live_discovery_pilot=True,
            discovery_max_pages_per_site=3,
            discovery_rate_limit_delay=0.0,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        # Mock HTML responses
        self.mock_pages: dict[str, tuple[str, int, str]] = {
            "https://bavaria-medical-travel.de": (
                """
                <!DOCTYPE html>
                <html>
                <head><title>Bavaria Medical Travel GmbH</title></head>
                <body>
                    <a href="/impressum">Impressum</a>
                    <a href="/services">Services</a>
                    <h1>Patientenvermittlung & Medical Travel</h1>
                    <p>Spezialisierte Vermittlung für internationale Patienten und Kurkliniken in Bayern.</p>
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
                    <p>Bavaria Medical Travel GmbH<br>Kaufingerstraße 10, 80331 München</p>
                    <p>Geschäftsführer: Klaus Lindner</p>
                    <p>E-Mail: info@bavaria-medical-travel.de</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
            "https://bavaria-medical-travel.de/services": (
                """
                <!DOCTYPE html>
                <html>
                <body>
                    <h2>Internationale Patientenbetreuung</h2>
                    <p>Koordination von Rehabilitationsaufenthalten und Vorsorgeprogrammen.</p>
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
                <head><title>Hanseatic Health Bridge</title></head>
                <body>
                    <p>Internationale Patientenbetreuung und Fachbehandlung.</p>
                    <p>Kontakt: partner@hanseatic-health-bridge.de</p>
                </body>
                </html>
                """,
                200,
                "text/html",
            ),
        }

        self.mock_fetcher = MockTransportFetcher(self.mock_pages)

        # Patch singletons in api_module
        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings
        self.orig_adapter = api_module.discovery_adapter

        api_module.repo = self.repo
        api_module.mailer = self.mailer
        api_module.qualification_engine = self.qual_engine
        api_module.settings = self.settings
        api_module.discovery_adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            max_pages_per_site=3,
            rate_limit_delay=0.0,
        )

        self.client = TestClient(
            api_module.app,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

    def tearDown(self) -> None:
        api_module.repo = self.orig_repo
        api_module.mailer = self.orig_mailer
        api_module.qualification_engine = self.orig_engine
        api_module.settings = self.orig_settings
        api_module.discovery_adapter = self.orig_adapter

        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. Search result snippet does not become evidence
    def test_01_search_result_does_not_become_evidence(self) -> None:
        search_index = {
            "default": [
                SearchResult(
                    url="https://bavaria-medical-travel.de",
                    title="Bavaria Medical Travel",
                    snippet="ARTIFICIAL_SEARCH_SNIPPET_TEXT_THAT_SHOULD_NOT_BE_EVIDENCE",
                    source="live_search_api",
                )
            ]
        }
        search_provider = MockWebSearchProvider(search_index=search_index)  # type: ignore
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )

        candidates = adapter.discover(query="medical travel", market="DE", limit=1)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]

        # Ensure snippet is NOT in any evidence excerpt
        for ev in candidate.evidence:
            self.assertNotIn("ARTIFICIAL_SEARCH_SNIPPET", ev.excerpt)

    # 2. Fetched HTML becomes evidence
    def test_02_fetched_html_becomes_evidence(self) -> None:
        search_provider = MockWebSearchProvider({
            "default": [SearchResult(url="https://bavaria-medical-travel.de", title="Bavaria")]
        })
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )

        candidates = adapter.discover(query="medical travel", market="DE", limit=1)
        self.assertEqual(len(candidates), 1)
        cand = candidates[0]

        self.assertGreater(len(cand.evidence), 0)
        excerpts = " ".join(e.excerpt for e in cand.evidence)
        self.assertTrue(
            "Patientenvermittlung" in excerpts
            or "internationale Patienten" in excerpts
            or "Rehabilitation" in excerpts
        )

    # 3. Domain deduplication
    def test_03_domain_deduplication(self) -> None:
        duplicate_results = {
            "default": [
                SearchResult(url="https://bavaria-medical-travel.de", title="Bavaria 1"),
                SearchResult(url="https://www.bavaria-medical-travel.de/about?utm=google", title="Bavaria 2"),
                SearchResult(url="https://bavaria-medical-travel.de/contact", title="Bavaria 3"),
                SearchResult(url="https://hanseatic-health-bridge.de", title="Hanseatic"),
            ]
        }
        search_provider = MockWebSearchProvider(search_index=duplicate_results)
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        metrics = DiscoveryMetrics()
        candidates = adapter.discover(query="patient coordination", market="DE", limit=10, metrics=metrics)

        # 4 search results -> 2 unique domains -> 2 candidates
        self.assertEqual(len(candidates), 2)
        self.assertEqual(metrics.search_results_received, 4)
        self.assertEqual(metrics.unique_urls, 2)
        self.assertEqual(metrics.duplicate_count, 2)

    # 4. Robots blocked result
    def test_04_robots_blocked_result(self) -> None:
        class BlockingRobotsGuard(RobotsGuard):
            def is_allowed(self, url: str, user_agent: str = "NaturwellOutreachBot/2.0", default_allow: bool = True) -> bool:
                return "bavaria" not in url

        search_provider = MockWebSearchProvider({
            "default": [
                SearchResult(url="https://bavaria-medical-travel.de"),
                SearchResult(url="https://hanseatic-health-bridge.de"),
            ]
        })
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            robots_guard=BlockingRobotsGuard(),
            rate_limit_delay=0.0,
        )
        metrics = DiscoveryMetrics()
        candidates = adapter.discover(query="medical", market="DE", limit=5, metrics=metrics)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].website_url.rstrip("/"), "https://hanseatic-health-bridge.de")
        self.assertEqual(metrics.robots_blocked_count, 1)

    # 5. SSRF blocked result
    def test_05_ssrf_blocked_result(self) -> None:
        search_provider = MockWebSearchProvider({
            "default": [
                SearchResult(url="http://127.0.0.1/private"),
                SearchResult(url="http://169.254.169.254/latest/meta-data"),
                SearchResult(url="https://hanseatic-health-bridge.de"),
            ]
        })
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        metrics = DiscoveryMetrics()
        candidates = adapter.discover(query="medical", market="DE", limit=5, metrics=metrics)

        self.assertEqual(len(candidates), 1)
        self.assertEqual(metrics.ssrf_blocked_count, 2)

    # 6. Rate limiting and max pages per site
    def test_06_rate_limiting_delay(self) -> None:
        fetcher = MockTransportFetcher(self.mock_pages)
        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=fetcher,
            max_pages_per_site=2,
            rate_limit_delay=0.001,
        )
        adapter.discover(query="medical", market="DE", limit=1, search_depth=3)

        # For single domain bavaria-medical-travel.de, max 2 pages fetched
        bavaria_fetches = [u for u in fetcher.fetch_calls if "bavaria" in u]
        self.assertLessEqual(len(bavaria_fetches), 2)

    # 7. HTTP 429 transient error handling
    def test_07_http_429_transient(self) -> None:
        class RateLimitedFetcher(SafeHttpFetcher):
            def __init__(self) -> None:
                super().__init__(
                    dns_resolver=mock_dns_resolver,
                    transport=lambda u, h, t: (b"", 429, "text/html"),
                )

        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=RateLimitedFetcher(),
            rate_limit_delay=0.0,
        )
        metrics = DiscoveryMetrics()
        candidates = adapter.discover(query="medical", market="DE", limit=2, metrics=metrics)
        self.assertEqual(len(candidates), 0)
        self.assertGreater(metrics.fetch_error_count, 0)
        self.assertIn("RATE_LIMITED", metrics.error_summary)

    # 8. HTTP 5xx transient error handling
    def test_08_http_5xx_transient(self) -> None:
        class ServerErrorFetcher(SafeHttpFetcher):
            def __init__(self) -> None:
                super().__init__(
                    dns_resolver=mock_dns_resolver,
                    transport=lambda u, h, t: (b"", 503, "text/html"),
                )

        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=ServerErrorFetcher(),
            rate_limit_delay=0.0,
        )
        metrics = DiscoveryMetrics()
        candidates = adapter.discover(query="medical", market="DE", limit=2, metrics=metrics)
        self.assertEqual(len(candidates), 0)
        self.assertGreater(metrics.fetch_error_count, 0)

    # 9. Dry run mode execution
    @patch("naturwell.api.get_discovery_adapter")
    def test_09_dry_run_mode(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        initial_candidates = len(self.repo.list_candidates())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live",
            "query": "Patientenvermittlung Deutschland",
            "market": "DE",
            "limit": 2,
            "dry_run": True,
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["candidates_saved"], 0)

        # Check DB candidate count is untouched
        after_candidates = len(self.repo.list_candidates())
        self.assertEqual(initial_candidates, after_candidates)

    # 10. No auto promotion
    @patch("naturwell.api.get_discovery_adapter")
    def test_10_no_auto_promotion(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        initial_leads = len(self.repo.list_leads())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live",
            "query": "medical travel",
            "market": "DE",
            "limit": 2,
            "dry_run": False,
        })
        self.assertEqual(res.status_code, 200)
        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 11. No SMTP outbound send
    @patch("naturwell.api.get_discovery_adapter")
    def test_11_no_smtp(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        initial_sends = len(self.repo.list_send_logs())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live",
            "query": "medical travel",
            "market": "DE",
            "limit": 2,
        })
        self.assertEqual(res.status_code, 200)
        after_sends = len(self.repo.list_send_logs())
        self.assertEqual(initial_sends, 0)
        self.assertEqual(after_sends, 0)

    # 12. No secret leakage
    @patch("naturwell.api.get_discovery_adapter")
    def test_12_no_secret_leakage(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live",
            "query": "international patients",
            "market": "DE",
            "limit": 2,
        })
        self.assertEqual(res.status_code, 200)
        res_str = json.dumps(res.json()).lower()
        for forbidden in ["password", "secret", "token", "private_key", "traceback"]:
            self.assertNotIn(forbidden, res_str)

    # 13. Query strategy integration
    @patch("naturwell.api.get_discovery_adapter")
    def test_13_query_strategy_integration(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        queries = DiscoveryQueryStrategy.get_queries(market="DE", limit=3)
        self.assertEqual(len(queries), 3)
        for q in queries:
            cand = self.client.post("/discovery/run", json={
                "adapter_type": "live",
                "query": q,
                "market": "DE",
                "limit": 1,
                "dry_run": True,
            })
            self.assertEqual(cand.status_code, 200)

    # 14. Max pages per site boundary
    def test_14_max_pages_per_site_boundary(self) -> None:
        fetcher = MockTransportFetcher(self.mock_pages)
        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=fetcher,
            max_pages_per_site=1,  # strictly homepage only
            rate_limit_delay=0.0,
        )
        adapter.discover("medical", market="DE", limit=1, search_depth=3)
        bavaria_fetches = [u for u in fetcher.fetch_calls if "bavaria" in u]
        self.assertEqual(len(bavaria_fetches), 1)

    # 15. Impressum multi-source metadata
    def test_15_impressum_multi_source_metadata(self) -> None:
        search_provider = MockWebSearchProvider({
            "default": [SearchResult(url="https://bavaria-medical-travel.de")]
        })
        adapter = LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=self.mock_fetcher,
            max_pages_per_site=3,
            rate_limit_delay=0.0,
        )
        candidates = adapter.discover("medical", market="DE", limit=1, search_depth=2)
        self.assertEqual(len(candidates), 1)
        cand = candidates[0]
        self.assertEqual(cand.contact_email, "info@bavaria-medical-travel.de")
        self.assertIn("Bavaria Medical Travel", cand.company_name)

    # 16. Offline execution zero network
    def test_16_offline_execution_zero_network(self) -> None:
        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        candidates = adapter.discover("medical tourism", market="DE", limit=2)
        self.assertGreater(len(candidates), 0)

    # 17. Metrics counter accuracy
    def test_17_metrics_counter_accuracy(self) -> None:
        metrics = DiscoveryMetrics()
        adapter = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        adapter.discover("medical", market="DE", limit=2, metrics=metrics)

        self.assertEqual(metrics.queries_executed, 1)
        self.assertEqual(metrics.search_results_received, 2)
        self.assertGreaterEqual(metrics.fetched_count, 2)
        self.assertGreaterEqual(metrics.candidate_count, 2)

    # 18. API run with custom search provider
    @patch("naturwell.api.get_discovery_adapter")
    def test_18_api_run_with_custom_search_provider(self, mock_get_adapter: MagicMock) -> None:
        mock_get_adapter.return_value = LiveWebDiscoveryAdapter(
            search_provider=MockWebSearchProvider(),
            fetcher=self.mock_fetcher,
            rate_limit_delay=0.0,
        )
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live",
            "search_provider": "mock",
            "query": "Auslandsbehandlung Patienten Deutschland",
            "market": "DE",
            "limit": 2,
            "dry_run": True,
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["adapter_type"], "live")

    # 19. Qualification engine evaluation
    def test_19_qualification_engine_evaluation(self) -> None:
        cand_valid = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Valid Travel GmbH",
            website_url="https://valid-clinic.de",
            market="DE",
            sector="Medical Tourism",
            contact_email="info@valid-clinic.de",
            contact_name="Dr. Valid",
            evidence=[Evidence(source_url="https://valid-clinic.de", excerpt="Gesundheitstourismus Türkiye partner", field="service")],
            discovered_at="2026-08-14T00:00:00Z",
            created_at="2026-08-14T00:00:00Z",
        )
        status_res, score, _, reason = self.qual_engine.qualify_candidate(cand_valid)
        self.assertEqual(status_res, "qualified")
        self.assertGreaterEqual(score, 50)

        cand_no_evidence = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="No Evidence Clinic",
            website_url="https://no-evidence.de",
            market="DE",
            sector="Medical Tourism",
            evidence=[],
            discovered_at="2026-08-14T00:00:00Z",
            created_at="2026-08-14T00:00:00Z",
        )
        status_rej, score_rej, _, reason_rej = self.qual_engine.qualify_candidate(cand_no_evidence)
        self.assertEqual(status_rej, "rejected")
        self.assertEqual(reason_rej, "MISSING_EVIDENCE")

    # 20. Regression safety invariants
    def test_20_regression_safety_invariants(self) -> None:
        health_res = self.client.get("/health")
        self.assertEqual(health_res.status_code, 200)
        self.assertTrue(health_res.json()["test_mode"])
        self.assertTrue(health_res.json()["require_human_approval"])


if __name__ == "__main__":
    unittest.main()
