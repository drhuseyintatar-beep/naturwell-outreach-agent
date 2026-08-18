from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.auth import Role
from naturwell.config import Settings
from naturwell.provider_gateway import CircuitBreakerState, registry
from naturwell.repository import Repository


class TestProviderHealthAndOps(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_provider_health.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        set_repository(self.repo)
        self.client = TestClient(app)

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.reviewer_headers = {
            "X-Actor-Role": Role.REVIEWER.value,
            "X-Actor-Id": "reviewer-1",
        }

    def tearDown(self):
        set_repository(self.orig_repo)
        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_get_health_providers_endpoint(self):
        resp = self.client.get("/health/providers")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("providers", data)
        self.assertIn("timestamp", data)

        providers = data["providers"]
        mock_ai = next((p for p in providers if p["provider"] == "mock" and p["category"] == "ai"), None)
        self.assertIsNotNone(mock_ai)
        self.assertEqual(mock_ai["state"], "healthy")
        self.assertEqual(mock_ai["circuit_state"], "CLOSED")

    def test_get_ops_providers_requires_admin(self):
        # Reviewer should be rejected
        resp = self.client.get("/ops/providers", headers=self.reviewer_headers)
        self.assertEqual(resp.status_code, 403)

        # Admin should succeed
        resp = self.client.get("/ops/providers", headers=self.admin_headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("providers", data)
        self.assertIn("health", data)
        self.assertIn("recent_events", data)

    def test_ops_reset_circuit_endpoint(self):
        # Trip circuit breaker for mock
        cb = registry.get_circuit_breaker("ai", "mock")
        cb.record_failure("ERR")
        cb.record_failure("ERR")
        cb.record_failure("ERR")

        # Admin reset endpoint
        resp = self.client.post("/ops/providers/mock/reset-circuit?category=ai", headers=self.admin_headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["reset"])
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)

    def test_ops_cli_provider_check(self):
        result = subprocess.run(
            [sys.executable, "-m", "naturwell.ops", "provider-check"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertIn("providers", report)
        self.assertIn("external_provider_mode", report)


if __name__ == "__main__":
    unittest.main()
