from __future__ import annotations

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.discovery import DiscoveryCandidate, MockPublicDirectoryAdapter
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestRealSearchPilot(unittest.TestCase):
    """Hermetic verification of Phase 5.3 Controlled Real Search Provider Pilot."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_real_search_pilot.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        self.orig_settings = api_module.settings
        set_repository(self.repo)

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.client = TestClient(app)

    def tearDown(self):
        registry.reset_all_circuits()
        set_repository(self.orig_repo)
        api_module.settings = self.orig_settings
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_real_search_pilot_gating_disabled_fails_closed(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
        )
        resp = self.client.post(
            "/ops/search/pilot/real",
            json={"query": "reha kliniken baden wuerttemberg", "market": "DE", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("PILOT_DISABLED", resp.json()["detail"])

    def test_real_search_pilot_success_and_candidate_isolation(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="mock",
        )

        resp = self.client.post(
            "/ops/search/pilot/real",
            json={"query": "orthopaedie kliniken bayern", "market": "DE", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertGreater(data["result_count"], 0)
        self.assertEqual(data["provider"], "mock")

        # Verify NO leads were created automatically (zero auto-promotion)
        leads = self.repo.list_leads()
        self.assertEqual(len(leads), 0)

        # Verify candidate records exist
        candidates = self.repo.list_candidates()
        self.assertGreater(len(candidates), 0)
        self.assertEqual(data.get("adapter_type"), "mock")

    def test_get_discovery_adapter_rejects_positional_settings_and_builds_live_adapter(self):
        from naturwell.discovery import LiveWebDiscoveryAdapter, get_discovery_adapter

        with self.assertRaises(TypeError):
            get_discovery_adapter(self.orig_settings, self.repo)  # type: ignore[arg-type]

        live_settings = Settings(
            database_path=self.db_path,
            discovery_adapter_default="live",
            search_provider="serper",
            search_api_key="serper-test-key-123",
            live_discovery_pilot=True,
        )
        adapter = get_discovery_adapter(
            adapter_type=live_settings.discovery_adapter_default,
            settings=live_settings,
        )
        self.assertIsInstance(adapter, LiveWebDiscoveryAdapter)

    def test_real_search_pilot_missing_key_for_live_provider_fails_closed_no_mock_fallback(self):
        from naturwell.rate_limiter import rate_limiter

        rate_limiter.reset()
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="serper",
            search_api_key="",
            search_fallback_to_mock=False,
        )
        resp = self.client.post(
            "/ops/search/pilot/real",
            json={"query": "reha kliniken bayern", "market": "DE", "limit": 3},
            headers=self.admin_headers,
        )
        # Must NOT silently fall back to MockPublicDirectoryAdapter (200)
        self.assertIn(resp.status_code, {400, 500, 502})
        self.assertIn("PROVIDER_NOT_CONFIGURED", resp.text)

    def test_real_search_pilot_with_live_config_executes_live_adapter_not_mock_directory(self):
        from unittest.mock import patch
        from naturwell.discovery import LiveWebDiscoveryAdapter, LiveWebSearchProvider, get_search_gateway
        from naturwell.rate_limiter import rate_limiter
        from naturwell.scraper import SafeHttpFetcher

        rate_limiter.reset()

        def fake_serper_transport(url: str, headers: dict, payload: bytes, timeout: float):
            body = json.dumps({
                "organic": [
                    {
                        "link": "https://bayern-patienten-vermittlung.de",
                        "title": "Bayern Patientenvermittlung GmbH",
                        "snippet": "Snippet ignored as evidence",
                    }
                ]
            }).encode("utf-8")
            return 200, body

        html_page = (
            "<html><head><title>Bayern Patientenvermittlung GmbH</title></head>"
            "<body><p>Spezialisierte Patientenvermittlung und Medizintourismus Kooperation für internationale Patienten in Türkiye.</p>"
            "<p>Bayern Patientenvermittlung GmbH, Kontakt: partner@bayern-patienten-vermittlung.de</p></body></html>"
        ).encode("utf-8")

        fake_fetcher = SafeHttpFetcher(
            transport=lambda url, hdrs, timeout: (html_page, 200, "text/html"),
            dns_resolver=lambda host: ["93.184.216.34"],
        )

        live_prov = LiveWebSearchProvider(
            api_key="serper-live-test-key",
            pilot_enabled=True,
            transport=fake_serper_transport,
        )
        registry.register_search_provider("serper", live_prov)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="serper",
            search_api_key="serper-live-test-key",
            discovery_rate_limit_delay=0.0,
        )

        orig_get_adapter = api_module.get_discovery_adapter

        def build_hermetic_adapter(*, adapter_type: str = "mock", settings=None, search_provider=None, fetcher=None):
            return orig_get_adapter(
                adapter_type=adapter_type,
                settings=settings,
                search_provider=search_provider,
                fetcher=fetcher or fake_fetcher,
            )

        with patch.object(api_module, "get_discovery_adapter", side_effect=build_hermetic_adapter):
            resp = self.client.post(
                "/ops/search/pilot/real",
                json={"query": "Patientenvermittlung Bayern", "market": "DE", "limit": 3},
                headers=self.admin_headers,
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["provider"], "serper")
        self.assertEqual(data["adapter_type"], "live")
        self.assertEqual(data["result_count"], 1)

        candidates = self.repo.list_candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["website_url"], "https://bayern-patienten-vermittlung.de/")


if __name__ == "__main__":
    unittest.main()
