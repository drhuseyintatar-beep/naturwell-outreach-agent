from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.discovery import (
    LiveWebSearchProvider,
    SearchResult,
    get_search_provider,
)
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestLiveSearchPilot(unittest.TestCase):
    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_live_search.db")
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

    def test_search_pilot_fails_closed_when_flags_disabled(self):
        # 1. External mode false
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=False,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
        )
        resp = self.client.post(
            "/ops/search/pilot",
            json={"query": "Reha Klinik", "market": "DE", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("EXTERNAL_PROVIDER_MODE_DISABLED", resp.json()["detail"])

        # 2. Search provider disabled
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=False,
            live_search_pilot_enabled=True,
        )
        resp = self.client.post(
            "/ops/search/pilot",
            json={"query": "Reha Klinik", "market": "DE", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("SEARCH_PROVIDER_DISABLED", resp.json()["detail"])

        # 3. Live search pilot flag disabled
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=False,
        )
        resp = self.client.post(
            "/ops/search/pilot",
            json={"query": "Reha Klinik", "market": "DE", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("LIVE_SEARCH_PILOT_DISABLED", resp.json()["detail"])

    def test_search_pilot_success_with_bounded_results(self):
        fake_results = {
            "organic": [
                {
                    "title": "Bavaria Reha Klinik",
                    "link": "https://bavaria-reha-klinik.de",
                    "snippet": "Orthopädische Rehabilitation und Kurbehandlung in Bayern.",
                },
                {
                    "title": "Alpen Kurhaus",
                    "link": "https://alpen-kurhaus.de",
                    "snippet": "Thermalbäder und ambulante Rehabilitation.",
                },
            ]
        }

        def mock_search_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
            return 200, json.dumps(fake_results).encode("utf-8")

        search_provider = LiveWebSearchProvider(
            api_key="serper-live-pilot-key",
            transport=mock_search_transport,
        )
        registry.register_search_provider("serper", search_provider)

        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="serper",
            search_api_key="serper-live-pilot-key",
        )

        resp = self.client.post(
            "/ops/search/pilot",
            json={"query": "Orthopedic Reha", "market": "DE", "limit": 10},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["provider"], "serper")
        self.assertEqual(data["result_count"], 2)
        self.assertIn("https://bavaria-reha-klinik.de", data["candidate_urls"])
        self.assertIn("https://alpen-kurhaus.de", data["candidate_urls"])

    def test_discovery_pilot_runs_qualification_pipeline_without_auto_promotion(self):
        api_module.settings = Settings(
            database_path=self.db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="mock",
        )

        resp = self.client.post(
            "/ops/discovery/pilot",
            json={"query": "healthcare", "market": "DE", "limit": 3},
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertGreater(data["discovered_count"], 0)
        self.assertIn("run_id", data)

        # Confirm ZERO leads were auto-promoted in database
        leads = self.repo.list_leads()
        self.assertEqual(len(leads), 0)


if __name__ == "__main__":
    unittest.main()
