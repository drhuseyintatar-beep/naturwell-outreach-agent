from __future__ import annotations

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.provider_gateway import registry
from naturwell.repository import Repository


class TestPilotActivation(unittest.TestCase):
    """Hermetic verification of Phase 5.3 Activation Guardrails."""

    def setUp(self):
        registry.reset_all_circuits()
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_pilot_activation.db")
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

    def test_default_settings_keep_pilot_disabled(self):
        default_settings = Settings(database_path=self.db_path)
        self.assertFalse(default_settings.external_provider_mode)
        self.assertFalse(default_settings.ai_provider_enabled)
        self.assertFalse(default_settings.search_provider_enabled)
        self.assertFalse(default_settings.live_ai_pilot_enabled)
        self.assertFalse(default_settings.live_search_pilot_enabled)

    def test_health_providers_never_invokes_real_providers(self):
        # Health check should return static status and NEVER invoke network
        resp = self.client.get("/health/providers")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("providers", data)
        self.assertIn("timestamp", data)
        self.assertFalse(any(p.get("enabled", False) and p["provider"] != "mock" for p in data["providers"]))


if __name__ == "__main__":
    unittest.main()
