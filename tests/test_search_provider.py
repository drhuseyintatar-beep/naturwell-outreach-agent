from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from naturwell.config import Settings
from naturwell.discovery import (
    DiscoveryQueryStrategy,
    LiveWebSearchProvider,
    MockWebSearchProvider,
    SearchResult,
    get_search_provider,
)
from naturwell.scraper import normalize_url, validate_target_url


class SearchProviderTests(unittest.TestCase):
    """Offline unit tests for Search Provider abstraction, Mock & Live implementations, Factory and Validation."""

    def setUp(self) -> None:
        self.settings = Settings(
            search_provider="mock",
            search_api_key="test-dummy-api-key-12345",
            live_discovery_pilot=True,
        )

    # 1. Mock search provider returns SearchResults
    def test_01_mock_search_provider_returns_search_results(self) -> None:
        provider = MockWebSearchProvider()
        results = provider.search(query="medical tourism", market="DE", limit=5)
        self.assertIsInstance(results, list)
        self.assertGreater(len(results), 0)
        for r in results:
            self.assertIsInstance(r, SearchResult)
            self.assertTrue(r.url.startswith("https://"))
            self.assertEqual(r.market, "DE")
            self.assertEqual(r.query, "medical tourism")
            self.assertEqual(r.source, "mock_search")

    # 2. Mock search provider query filtering
    def test_02_mock_search_provider_query_filtering(self) -> None:
        custom_index = {
            "reha": ["https://special-reha-klinik.de"],
            "concierge": ["https://luxury-medical-concierge.de"],
        }
        provider = MockWebSearchProvider(search_index=custom_index)
        res_reha = provider.search("Reha Klinik", market="DE", limit=5)
        self.assertEqual(len(res_reha), 1)
        self.assertEqual(res_reha[0].url, "https://special-reha-klinik.de")

        res_concierge = provider.search("patient concierge", market="DE", limit=5)
        self.assertEqual(len(res_concierge), 1)
        self.assertEqual(res_concierge[0].url, "https://luxury-medical-concierge.de")

    # 3. Mock search provider limit
    def test_03_mock_search_provider_limit(self) -> None:
        provider = MockWebSearchProvider()
        res = provider.search("medical", market="DE", limit=2)
        self.assertLessEqual(len(res), 2)

    # 4. Live provider missing API key fails closed
    def test_04_live_provider_missing_api_key_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            LiveWebSearchProvider(api_key="", pilot_enabled=True)
        self.assertIn("SEARCH_API_KEY_REQUIRED", str(ctx.exception))

    # 5. Live provider disabled pilot fails closed
    def test_05_live_provider_disabled_pilot_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            LiveWebSearchProvider(api_key="valid-key", pilot_enabled=False)
        self.assertIn("LIVE_PILOT_DISABLED", str(ctx.exception))

    # 6. Live provider configured validly
    def test_06_live_provider_configured_validly(self) -> None:
        provider = LiveWebSearchProvider(
            api_key="valid-secret-key",
            search_url="https://api.search.example/v1",
            timeout=8.0,
            pilot_enabled=True,
        )
        self.assertEqual(provider.search_url, "https://api.search.example/v1")
        self.assertEqual(provider.timeout, 8.0)
        self.assertTrue(provider.pilot_enabled)

    # 7. Factory creates mock provider
    def test_07_factory_creates_mock_provider(self) -> None:
        prov = get_search_provider("mock")
        self.assertIsInstance(prov, MockWebSearchProvider)

        prov_default = get_search_provider(None)  # type: ignore
        self.assertIsInstance(prov_default, MockWebSearchProvider)

    # 8. Factory creates live provider
    def test_08_factory_creates_live_provider(self) -> None:
        prov = get_search_provider(
            "live",
            settings=self.settings,
        )
        self.assertIsInstance(prov, LiveWebSearchProvider)

    # 9. Factory unknown provider fails closed
    def test_09_factory_unknown_provider_fails_closed(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            get_search_provider("unsupported_search_engine_xyz")
        self.assertIn("UNKNOWN_SEARCH_PROVIDER", str(ctx.exception))

    # 10. Search result URL normalization
    def test_10_search_result_url_normalization(self) -> None:
        raw = "http://www.Example-Clinic.DE/path/?utm_source=google&fbclid=123#fragment"
        norm = normalize_url(raw)
        self.assertEqual(norm, "http://example-clinic.de/path")

    # 11. Search result SSRF validation blocks localhost and private IPs
    def test_11_search_result_ssrf_validation_blocks_localhost_and_private(self) -> None:
        for bad_url in [
            "http://127.0.0.1/admin",
            "http://localhost:8080",
            "http://169.254.169.254/latest/meta-data",
            "http://192.168.1.1/router",
            "http://10.0.0.5/internal",
        ]:
            with self.assertRaises(ValueError):
                validate_target_url(bad_url)

    # 12. Live provider HTTP 429 rate limit transient error
    @patch("urllib.request.urlopen")
    def test_12_live_provider_http_429_rate_limit_transient_error(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://api.search",
            code=429,
            msg="Too Many Requests",
            hdrs=None,  # type: ignore
            fp=None,  # type: ignore
        )
        provider = LiveWebSearchProvider(api_key="dummy-key", pilot_enabled=True)
        with self.assertRaises(RuntimeError) as ctx:
            provider.search("medical travel")
        self.assertIn("429", str(ctx.exception))

    # 13. Live provider HTTP 5xx server error transient error
    @patch("urllib.request.urlopen")
    def test_13_live_provider_http_5xx_server_error_transient_error(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://api.search",
            code=503,
            msg="Service Unavailable",
            hdrs=None,  # type: ignore
            fp=None,  # type: ignore
        )
        provider = LiveWebSearchProvider(api_key="dummy-key", pilot_enabled=True)
        with self.assertRaises(TimeoutError) as ctx:
            provider.search("medical travel")
        self.assertIn("503", str(ctx.exception))

    # 14. Live provider HTTP 401 auth failure
    @patch("urllib.request.urlopen")
    def test_14_live_provider_http_401_auth_failure(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://api.search",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore
            fp=None,  # type: ignore
        )
        provider = LiveWebSearchProvider(api_key="invalid-key", pilot_enabled=True)
        with self.assertRaises(ValueError) as ctx:
            provider.search("medical travel")
        self.assertIn("SEARCH_PROVIDER_AUTH_FAILED", str(ctx.exception))

    # 15. Live provider timeout handling
    @patch("urllib.request.urlopen")
    def test_15_live_provider_timeout_handling(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = TimeoutError("Request timed out")
        provider = LiveWebSearchProvider(api_key="dummy-key", pilot_enabled=True)
        with self.assertRaises(TimeoutError) as ctx:
            provider.search("medical travel")
        self.assertIn("TIMEOUT", str(ctx.exception))

    # 16. Live provider sanitizes API key in errors
    @patch("urllib.request.urlopen")
    def test_16_live_provider_sanitizes_api_key_in_errors(self, mock_urlopen: MagicMock) -> None:
        secret_key = "super-secret-api-key-999"
        mock_urlopen.side_effect = RuntimeError("Fatal connection error")
        provider = LiveWebSearchProvider(api_key=secret_key, pilot_enabled=True)
        try:
            provider.search("query")
        except Exception as exc:
            self.assertNotIn(secret_key, str(exc))

    # 17. Query strategy German queries
    def test_17_query_strategy_german_queries(self) -> None:
        queries = DiscoveryQueryStrategy.get_queries(market="DE", limit=5)
        self.assertEqual(len(queries), 5)
        for q in queries:
            self.assertIsInstance(q, str)
            self.assertGreater(len(q), 5)

    # 18. Query strategy query validation
    def test_18_query_strategy_query_validation(self) -> None:
        validated = DiscoveryQueryStrategy.validate_query("  Medizintourismus  ")
        self.assertEqual(validated, "Medizintourismus")

        empty_validated = DiscoveryQueryStrategy.validate_query("")
        self.assertGreater(len(empty_validated), 5)

    # 19. Search result preserves title snippet source
    @patch("urllib.request.urlopen")
    def test_19_search_result_preserves_title_snippet_source(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.getcode.return_value = 200
        mock_resp.read.return_value = json.dumps({
            "organic": [
                {
                    "title": "Munich Health Tourism Clinic",
                    "link": "https://munich-health-clinic.de",
                    "snippet": "Specialized coordination for international patients in Germany.",
                }
            ]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        provider = LiveWebSearchProvider(api_key="valid-key", pilot_enabled=True)
        results = provider.search("international patients Germany")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Munich Health Tourism Clinic")
        self.assertEqual(results[0].url, "https://munich-health-clinic.de")
        self.assertEqual(results[0].snippet, "Specialized coordination for international patients in Germany.")
        self.assertEqual(results[0].source, "live_search_api")

    # 20. Search provider never generates evidence or HTML
    def test_20_search_provider_never_generates_evidence_or_html(self) -> None:
        provider = MockWebSearchProvider()
        results = provider.search("rehabilitation Germany")
        for r in results:
            self.assertNotIsInstance(r, str)
            self.assertFalse(hasattr(r, "html"))
            self.assertFalse(hasattr(r, "evidence"))


if __name__ == "__main__":
    unittest.main()
