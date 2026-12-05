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
from naturwell.provider_gateway import CircuitBreakerState, ProviderException, ProviderHealth, registry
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

    def test_ops_provider_probe_delegates_to_health_and_surfaces_unhealthy_or_error(self):
        class UnhealthyAIProvider:
            def health(self) -> ProviderHealth:
                return ProviderHealth(
                    provider="probe_unhealthy_ai",
                    category="ai",
                    enabled=True,
                    configured=False,
                    available=False,
                    state="failed",
                    circuit_state="CLOSED",
                    last_error_code="API_KEY_MISSING",
                )

        class ErroringSearchProvider:
            def health(self) -> ProviderHealth:
                raise RuntimeError("upstream unreachable")

        class HealthyAIProvider:
            def health(self) -> ProviderHealth:
                return ProviderHealth(
                    provider="probe_healthy_ai",
                    category="ai",
                    enabled=True,
                    configured=True,
                    available=True,
                    state="healthy",
                    circuit_state="CLOSED",
                )

        class ProbeRaisingAIProvider:
            def probe(self) -> ProviderHealth:
                raise ProviderException("PROBE_TIMEOUT", "timeout", status_code=504, retryable=True)

            def health(self) -> ProviderHealth:
                raise AssertionError("Should prefer probe() when available")

        registry.register_ai_provider("probe_unhealthy_ai", UnhealthyAIProvider())
        registry.register_search_provider("probe_err_search", ErroringSearchProvider())
        registry.register_ai_provider("probe_healthy_ai", HealthyAIProvider())
        registry.register_ai_provider("probe_explicit_ai", ProbeRaisingAIProvider())

        try:
            # 1. Provider implementing only .health() returning failed/unavailable must NOT return fake 'ok'
            r_unhealthy = self.client.post(
                "/ops/providers/probe_unhealthy_ai/probe",
                json={"category": "ai"},
                headers=self.admin_headers,
            )
            self.assertEqual(r_unhealthy.status_code, 200)
            self.assertEqual(r_unhealthy.json()["status"], "unhealthy")
            self.assertEqual(r_unhealthy.json()["error_code"], "API_KEY_MISSING")

            # 2. Provider whose .health() raises an error returns status='error', error_code='PROBE_FAILED'
            r_err = self.client.post(
                "/ops/providers/probe_err_search/probe",
                json={"category": "search"},
                headers=self.admin_headers,
            )
            self.assertEqual(r_err.status_code, 200)
            self.assertEqual(r_err.json()["status"], "error")
            self.assertEqual(r_err.json()["error_code"], "PROBE_FAILED")

            # 3. Healthy provider implementing .health() returns status='ok'
            r_ok = self.client.post(
                "/ops/providers/probe_healthy_ai/probe",
                json={"category": "ai"},
                headers=self.admin_headers,
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["status"], "ok")
            self.assertIsNone(r_ok.json()["error_code"])

            # 4. Provider implementing .probe() uses .probe() and surfaces ProviderException
            r_probe = self.client.post(
                "/ops/providers/probe_explicit_ai/probe",
                json={"category": "ai"},
                headers=self.admin_headers,
            )
            self.assertEqual(r_probe.status_code, 200)
            self.assertEqual(r_probe.json()["status"], "error")
            self.assertEqual(r_probe.json()["error_code"], "PROBE_TIMEOUT")
        finally:
            registry._ai_providers.pop("probe_unhealthy_ai", None)
            registry._search_providers.pop("probe_err_search", None)
            registry._ai_providers.pop("probe_healthy_ai", None)
            registry._ai_providers.pop("probe_explicit_ai", None)
            registry._circuit_breakers.pop("ai:probe_unhealthy_ai", None)
            registry._circuit_breakers.pop("search:probe_err_search", None)
            registry._circuit_breakers.pop("ai:probe_healthy_ai", None)
            registry._circuit_breakers.pop("ai:probe_explicit_ai", None)


if __name__ == "__main__":
    unittest.main()
