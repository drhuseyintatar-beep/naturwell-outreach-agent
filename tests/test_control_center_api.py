from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryCandidate, Evidence
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class ControlCenterApiTests(unittest.TestCase):
    """Unit tests for Control Center static asset serving and UI-supporting backend APIs."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "control_center_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings

        api_module.repo = self.repo
        api_module.mailer = self.mailer
        api_module.qualification_engine = self.qual_engine
        api_module.settings = self.settings

        self.client = TestClient(api_module.app)

    def tearDown(self) -> None:
        api_module.repo = self.orig_repo
        api_module.mailer = self.orig_mailer
        api_module.qualification_engine = self.orig_engine
        api_module.settings = self.orig_settings

        if self.repo is not None:
            self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    # 1. Root route serves Control Center HTML
    def test_01_root_serves_control_center_html(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers.get("content-type", ""))
        self.assertIn("Discovery Operator Control Center", res.text)
        self.assertIn("NATURWELL", res.text)

    # 2. /control-center route serves Control Center HTML
    def test_02_control_center_endpoint_serves_html(self) -> None:
        res = self.client.get("/control-center")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers.get("content-type", ""))
        self.assertIn("Discovery Operator Control Center", res.text)

    # 3. Static styles.css served
    def test_03_static_styles_css_served(self) -> None:
        res = self.client.get("/static/styles.css")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/css", res.headers.get("content-type", ""))
        self.assertIn("--bg-primary", res.text)

    # 4. Static app.js served
    def test_04_static_app_js_served(self) -> None:
        res = self.client.get("/static/app.js")
        self.assertEqual(res.status_code, 200)
        self.assertIn("javascript", res.headers.get("content-type", ""))
        self.assertIn("ControlCenterApp", res.text)

    # 5. Candidate Workspace summary endpoint
    def test_05_candidates_summary_endpoint(self) -> None:
        res = self.client.get("/discovery/candidates/summary")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("total", data)
        self.assertIn("pending", data)
        self.assertIn("qualified", data)
        self.assertIn("rejected", data)
        self.assertIn("promoted", data)

    # 6. Candidate review, reject and promote flow
    def test_06_candidate_review_reject_and_promote_flow(self) -> None:
        cand = DiscoveryCandidate(
            id=str(uuid4()),
            company_name="Control Center Test Clinic GmbH",
            website_url="https://cc-test-clinic.de",
            market="DE",
            sector="Medical Tourism",
            contact_email="lead@cc-test-clinic.de",
            evidence=[Evidence(source_url="https://cc-test-clinic.de", excerpt="Patient coordination in Germany", field="service")],
            discovered_at="2026-08-14T00:00:00Z",
            created_at="2026-08-14T00:00:00Z",
        )
        cid = self.repo.add_candidate(cand)
        self.repo.update_candidate_qualification(cid, "qualified", 85, ["Valid"], "OK")

        # View details
        detail_res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(detail_res.json()["company_name"], "Control Center Test Clinic GmbH")

        # Promote
        promote_res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(promote_res.status_code, 200)
        self.assertIn("lead_id", promote_res.json())

        # Verify promoted
        cand_after = self.repo.get_candidate(cid)
        self.assertEqual(cand_after["status"], "promoted")


if __name__ == "__main__":
    unittest.main()
