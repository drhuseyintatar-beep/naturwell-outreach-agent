"""Dry-run discovery with auto-qualify must not crash; control-center assets must not be cached stale."""
from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.discovery import QualificationEngine
from naturwell.repository import Repository


class DryRunAndCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = Repository(str(Path(self.temp.name) / "dry.db"))
        self._orig = (api_module.repo, api_module.qualification_engine)
        api_module.repo = self.repo
        api_module.qualification_engine = QualificationEngine(self.repo)
        self.client = TestClient(api_module.app, headers={"X-Test-Actor": "a", "X-Test-Role": "admin"})

    def tearDown(self) -> None:
        api_module.repo, api_module.qualification_engine = self._orig
        if hasattr(self.repo, "close"):
            self.repo.close()
        gc.collect()
        self.temp.cleanup()

    def test_mock_dry_run_with_auto_qualify_completes_without_saving(self) -> None:
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock", "search_provider": "mock", "query": "Patientenvermittlung Deutschland",
            "market": "DE", "limit": 10, "search_depth": 1, "fetch_impressum": True,
            "auto_qualify": True, "dry_run": True,
        })
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["status"], "completed", body)
        self.assertGreater(body["candidates_qualified"], 0)
        self.assertEqual(self.repo._connection.execute("SELECT COUNT(*) FROM discovery_candidates").fetchone()[0], 0)

    def test_live_run_without_search_key_reports_reason(self) -> None:
        res = self.client.post("/discovery/run", json={
            "adapter_type": "live", "search_provider": "live", "query": "Patientenvermittlung Deutschland",
            "market": "DE", "limit": 5, "search_depth": 1, "fetch_impressum": False,
            "auto_qualify": False, "dry_run": True,
        })
        self.assertEqual(res.status_code, 200, res.text)
        run = self.repo._connection.execute(
            "SELECT error_summary FROM discovery_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()[0]
        self.assertIn("SEARCH_API_KEY_REQUIRED", run)

    def test_control_center_assets_revalidate(self) -> None:
        for path in ("/control-center", "/static/app.js", "/static/styles.css"):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertEqual(res.headers.get("cache-control"), "no-cache", path)


if __name__ == "__main__":
    unittest.main()
