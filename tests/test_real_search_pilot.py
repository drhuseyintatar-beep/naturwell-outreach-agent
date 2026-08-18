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


if __name__ == "__main__":
    unittest.main()
