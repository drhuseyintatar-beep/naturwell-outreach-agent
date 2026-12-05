from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import (
    DiscoveryMetrics,
    LiveWebDiscoveryAdapter,
    MockPublicDirectoryAdapter,
    MockWebSearchProvider,
    QualificationEngine,
)
from naturwell.models import DiscoveryRun, EmailDraft, Evidence, ExecutionIntent, LeadInput, OutreachCampaign
from naturwell.repository import Repository, now
from naturwell.scraper import (
    EvidenceScraper,
    ImpressumParser,
    RobotsGuard,
    SafeHttpFetcher,
)
from naturwell.services import OutboundMailer


class DiscoveryRunsTests(unittest.TestCase):
    """Deterministic, offline test suite for Discovery Runs & Control Plane operations."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "discovery_runs_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        # Patch module singletons for isolated testing
        self.orig_repo = api_module.repo
        self.orig_mailer = api_module.mailer
        self.orig_engine = api_module.qualification_engine
        self.orig_settings = api_module.settings

        api_module.repo = self.repo
        api_module.mailer = self.mailer
        api_module.qualification_engine = self.qual_engine
        api_module.settings = self.settings

        self.client = TestClient(
            api_module.app,
            headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
        )

        # Mock HTML pages for live discovery tests
        self.pages = {
            "https://munich-medical-care.de": (
                (
                    "<html><head><title>Munich Medical Care GmbH</title></head>"
                    "<body><a href='/impressum'>Impressum</a>"
                    "<p>Spezialisierte Patientenvermittlung und Auslandskur.</p></body></html>"
                ).encode("utf-8"),
                200,
                "text/html",
            ),
            "https://munich-medical-care.de/impressum": (
                (
                    "<html><body><h1>Impressum</h1><p>Munich Medical Care GmbH</p>"
                    "<p>Geschäftsführer: Thomas Müller</p>"
                    "<p>Kontakt: info@munich-medical-care.de</p></body></html>"
                ).encode("utf-8"),
                200,
                "text/html",
            ),
            "https://failed-target.de": (
                b"",
                500,
                "text/html",
            ),
            "https://timeout-target.de": (
                b"",
                408,
                "text/html",
            ),
        }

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

    # 1. Create discovery run
    def test_01_create_discovery_run(self) -> None:
        run = DiscoveryRun(
            id=str(uuid4()),
            started_at="2026-08-14T10:00:00Z",
            status="running",
            adapter_type="mock",
            query="medical",
            market="DE",
            requested_limit=10,
        )
        run_id = self.repo.create_discovery_run(run)
        self.assertEqual(run_id, run.id)

        fetched = self.repo.get_discovery_run(run_id)
        self.assertEqual(fetched["status"], "running")
        self.assertEqual(fetched["query"], "medical")

    # 2. Run completion state
    def test_02_run_completion_state(self) -> None:
        run = DiscoveryRun(
            id=str(uuid4()),
            started_at="2026-08-14T10:00:00Z",
            status="running",
            adapter_type="mock",
            query="health",
        )
        run_id = self.repo.create_discovery_run(run)

        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:00:05Z",
            duration_ms=5000,
            discovered_count=5,
            candidate_count=5,
            qualified_count=4,
            rejected_count=1,
        )

        updated = self.repo.get_discovery_run(run_id)
        self.assertEqual(updated["status"], "completed")
        self.assertEqual(updated["duration_ms"], 5000)
        self.assertEqual(updated["qualified_count"], 4)

    # 3. Partial run when one target fails / robots blocked / timeout
    def test_03_partial_run_on_mixed_results(self) -> None:
        mock_search = MockWebSearchProvider({
            "mixed": [
                "https://munich-medical-care.de",
                "https://failed-target.de",
                "https://timeout-target.de",
            ]
        })
        mock_fetcher = SafeHttpFetcher(
            dns_resolver=lambda h: ["194.25.0.1"],
            transport=lambda u, h, t: self.pages.get(u.rstrip("/"), (b"404", 404, "text/html")),
        )
        live_adapter = LiveWebDiscoveryAdapter(
            search_provider=mock_search,
            fetcher=mock_fetcher,
            robots_guard=RobotsGuard(),
            impressum_parser=ImpressumParser(),
            evidence_scraper=EvidenceScraper(),
        )

        orig_factory = api_module.get_discovery_adapter
        api_module.get_discovery_adapter = lambda adapter_type="mock", settings=None, **kw: (
            live_adapter if adapter_type == "live" else orig_factory(adapter_type, settings)
        )

        try:
            res = self.client.post("/discovery/run", json={
                "adapter_type": "live",
                "query": "mixed",
                "market": "DE",
                "limit": 5,
            })
            self.assertEqual(res.status_code, 200)
            data = res.json()
            # Partial status because some failed / timed out, but some succeeded
            self.assertEqual(data["status"], "partial")
            self.assertEqual(data["summary"]["discovered"], 3)
            self.assertEqual(data["summary"]["candidates"], 1)
            self.assertGreater(data["summary"]["fetch_errors"], 0)
            self.assertGreater(data["summary"]["timeouts"], 0)
        finally:
            api_module.get_discovery_adapter = orig_factory

    # 4. Failed run on systemic failure
    def test_04_failed_run_on_systemic_failure(self) -> None:
        orig_factory = api_module.get_discovery_adapter
        def crash_adapter(adapter_type="mock", settings=None, **kw):
            raise RuntimeError("ADAPTER_CRASH")
        api_module.get_discovery_adapter = crash_adapter

        try:
            res = self.client.post("/discovery/run", json={
                "adapter_type": "mock",
                "query": "crash_test",
            })
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["status"], "failed")
            run_row = self.repo.get_discovery_run(data["run_id"])
            error_dict = json.loads(run_row["error_summary"])
            self.assertTrue(any("SYSTEMIC_FAILURE" in k for k in error_dict.keys()))
        finally:
            api_module.get_discovery_adapter = orig_factory

    # 5. Metrics counters
    def test_05_metrics_counters(self) -> None:
        metrics = DiscoveryMetrics()
        metrics.discovered_count = 10
        metrics.fetched_count = 8
        metrics.candidate_count = 6
        metrics.qualified_count = 4
        metrics.add_rejection("MISSING_EVIDENCE", count=2)
        metrics.add_error("FETCH_ERROR", count=2)

        self.assertEqual(metrics.rejected_count, 2)
        self.assertEqual(metrics.rejection_summary["MISSING_EVIDENCE"], 2)
        self.assertEqual(metrics.error_summary["FETCH_ERROR"], 2)

    # 6. Rejection reason aggregation
    def test_06_rejection_reason_aggregation(self) -> None:
        # Pre-seed existing lead and suppression
        self.repo.add_lead(LeadInput(
            company_name="Pre Existing",
            website_url="https://pre-existing.de",
            market="DE",
            sector="Health",
            contact_email="existing@pre-existing.de",
            evidence=[Evidence("https://pre-existing.de", "care", "service")],
        ))
        self.repo.add_suppression("blocked@domain.de", "opt_out")

        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "medical",
            "market": "DE",
            "limit": 5,
            "auto_qualify": True,
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("rejection_summary", data)

    # 7. Discovery run persistence & update
    def test_07_discovery_run_persistence_and_update(self) -> None:
        run = DiscoveryRun(
            id=str(uuid4()),
            started_at="2026-08-14T11:00:00Z",
            status="running",
            adapter_type="live",
            query="consulting",
        )
        run_id = self.repo.create_discovery_run(run)
        self.repo.update_discovery_run(
            run_id,
            status="completed",
            discovered_count=12,
            rejection_summary={"MISSING_EVIDENCE": 3},
        )
        row = self.repo.get_discovery_run(run_id)
        self.assertEqual(row["discovered_count"], 12)
        self.assertEqual(row["status"], "completed")

    # 8. List discovery runs
    def test_08_list_discovery_runs(self) -> None:
        for i in range(3):
            self.repo.create_discovery_run(DiscoveryRun(
                id=str(uuid4()),
                started_at="2026-08-14T11:00:00Z",
                status="completed" if i < 2 else "failed",
                adapter_type="mock",
                query=f"query_{i}",
            ))

        list_res = self.client.get("/discovery/runs?limit=10")
        self.assertEqual(list_res.status_code, 200)
        runs = list_res.json()
        self.assertGreaterEqual(len(runs), 3)

        # Status filter
        completed_res = self.client.get("/discovery/runs?status=completed")
        self.assertEqual(completed_res.status_code, 200)
        for r in completed_res.json():
            self.assertEqual(r["status"], "completed")

    # 9. Get discovery run
    def test_09_get_discovery_run(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T11:00:00Z",
            status="completed",
            adapter_type="mock",
            query="test_query",
        ))
        res = self.client.get(f"/discovery/runs/{run_id}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["id"], run_id)
        self.assertEqual(res.json()["query"], "test_query")

        # 404 for missing
        missing_res = self.client.get("/discovery/runs/nonexistent-id")
        self.assertEqual(missing_res.status_code, 404)

    # 10. Summary endpoint
    def test_10_summary_endpoint(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T11:00:00Z",
            status="completed",
            adapter_type="mock",
            query="summary_test",
            discovered_count=10,
            qualified_count=7,
            rejected_count=3,
        ))
        res = self.client.get(f"/discovery/runs/{run_id}/summary")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["run_id"], run_id)
        self.assertEqual(data["summary"]["discovered"], 10)
        self.assertEqual(data["summary"]["qualified"], 7)
        self.assertEqual(data["summary"]["rejected"], 3)

    # 11. POST /discovery/run returns run_id & summary
    def test_11_post_discovery_run_returns_run_id(self) -> None:
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "coordination",
            "limit": 3,
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("run_id", data)
        self.assertIn("status", data)
        self.assertIn("summary", data)
        self.assertIn("duration_ms", data)

        # Verify queryable by run_id
        get_res = self.client.get(f"/discovery/runs/{data['run_id']}")
        self.assertEqual(get_res.status_code, 200)

    # 12. No auto-promotion
    def test_12_no_auto_promotion(self) -> None:
        initial_leads = len(self.repo.list_leads())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "medical",
            "limit": 5,
            "auto_qualify": True,
        })
        self.assertEqual(res.status_code, 200)
        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 13. SMTP safety remains unchanged
    def test_13_smtp_safety_unchanged(self) -> None:
        # Run discovery and promote
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 1})
        cand_id = res.json()["saved_candidate_ids"][0]
        self.repo.update_candidate_qualification(cand_id, "qualified", 90, ["fit"], "Passed")
        lead_id = self.repo.promote_candidate_to_lead(cand_id, actor="operator")

        lead = self.repo.get_lead(lead_id)
        camp = OutreachCampaign(
            id=str(uuid4()),
            name="Safety Check",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        camp_id = self.repo.create_outreach_campaign(camp, [lead_id])
        recs = self.repo.list_campaign_recipients(camp_id)
        recipient_id = recs[0]["id"]
        draft_id = str(uuid4())
        draft = EmailDraft(
            id=draft_id,
            campaign_id=camp_id,
            recipient_id=recipient_id,
            lead_id=lead_id,
            subject="Sub 1",
            subject_variants=["Sub 1"],
            selected_subject="Sub 1",
            body_text="Body",
            language="de",
            personalization_context={},
            status="generated",
            version=1,
        )
        self.repo.create_email_draft(draft)

        intent = ExecutionIntent(
            id=str(uuid4()),
            campaign_id=camp_id,
            recipient_id=recipient_id,
            draft_id=draft_id,
            approval_id=None,
            created_at=now(),
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=False,
            provider="mock",
            idempotency_key=None,
            error_code=None,
            requested_by="test",
            executed_at=None,
        )
        self.repo.create_execution_intent(intent)

        # Send attempt without approval is strictly blocked
        safe_settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )
        mailer = OutboundMailer(self.repo, safe_settings)
        send_res = mailer.execute_intent(intent.id)
        self.assertEqual(send_res["status"], "blocked")
        self.assertIn(send_res["error_code"], ("DRAFT_NOT_APPROVED", "APPROVAL_REQUIRED"))

    # 14. Secrets are never exposed in responses or summaries
    def test_14_no_secrets_in_discovery_responses(self) -> None:
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 2})
        data = res.json()
        run_id = data["run_id"]

        run_details = self.client.get(f"/discovery/runs/{run_id}").json()
        run_summary = self.client.get(f"/discovery/runs/{run_id}/summary").json()

        for payload in [data, run_details, run_summary]:
            raw_str = str(payload)
            self.assertNotIn("password", raw_str.lower())
            self.assertNotIn("secret", raw_str.lower())
            self.assertNotIn("token", raw_str.lower())


if __name__ == "__main__":
    unittest.main()
