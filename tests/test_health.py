from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from fastapi.testclient import TestClient

from naturwell.api import app, set_repository
from naturwell.repository import Repository


class HealthEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_health_test_")
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.repo = Repository(self.db_path)
        set_repository(self.repo)
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_health_root(self) -> None:
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "healthy")
        self.assertEqual(data["service"], "naturwell-outreach-agent")
        self.assertTrue(data["test_mode"])
        self.assertTrue(data["require_human_approval"])

    def test_02_liveness_probe(self) -> None:
        res = self.client.get("/health/liveness")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "alive")
        self.assertEqual(data["service"], "naturwell-outreach-agent")
        self.assertGreaterEqual(data["uptime_seconds"], 0)

    def test_03_readiness_probe(self) -> None:
        res = self.client.get("/health/readiness")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["database"], "connected")
        self.assertEqual(data["reason"], "READY")

    def test_04_config_no_secrets(self) -> None:
        unauth = self.client.get("/health/config")
        self.assertEqual(unauth.status_code, 401)
        res = self.client.get("/health/config", headers={"X-Test-Actor": "viewer", "X-Test-Role": "viewer"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("configuration", data)
        cfg = data["configuration"]
        self.assertIn("hostinger_email", cfg)
        self.assertNotIn("password", str(cfg).lower())
        self.assertNotIn("secret", str(cfg).lower())


if __name__ == "__main__":
    unittest.main()
