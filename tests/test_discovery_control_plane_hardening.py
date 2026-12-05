from __future__ import annotations

import gc
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryRun
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class DiscoveryControlPlaneHardeningOperationalTests(unittest.TestCase):
    """Operational readiness test suite for Phase 3.2 Discovery Control Plane Hardening."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "control_plane_hardening_op.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        # Patch singletons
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

    # A. State Machine & Metrics Validation
    def test_01_state_machine_valid_and_terminal_immutability(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="state_machine_test",
        ))

        # Transition to terminal 'completed'
        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:01:00Z",
            duration_ms=60000,
        )
        row = self.repo.get_discovery_run(run_id)
        self.assertEqual(row["status"], "completed")

        # Terminal state cannot transition to 'running' or 'failed'
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, status="running")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, status="failed")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

    def test_02_state_machine_unknown_status_and_negative_metrics(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="metrics_test",
        ))

        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, status="in_progress")
        self.assertIn("INVALID_STATUS", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, discovered_count=-5)
        self.assertIn("NEGATIVE_METRIC_NOT_ALLOWED", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, duration_ms=-100)
        self.assertIn("NEGATIVE_METRIC_NOT_ALLOWED", str(ctx.exception))

    # B. Stale Run Recovery
    def test_03_stale_run_recovery_behavior(self) -> None:
        past_time = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        recent_time = datetime.now(timezone.utc).isoformat()

        stale_run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=stale_run_id,
            started_at=past_time,
            status="running",
            query="stale_run",
        ))

        active_run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=active_run_id,
            started_at=recent_time,
            status="running",
            query="active_run",
        ))

        # Recover runs older than 1 hour (3600 seconds)
        recovered = self.repo.recover_stale_discovery_runs(max_age_seconds=3600)
        self.assertIn(stale_run_id, recovered)
        self.assertNotIn(active_run_id, recovered)

        stale_row = self.repo.get_discovery_run(stale_run_id)
        self.assertEqual(stale_row["status"], "failed")
        self.assertIsNotNone(stale_row["finished_at"])
        self.assertGreater(stale_row["duration_ms"], 0)
        err_summary = json.loads(stale_row["error_summary"])
        self.assertIn("STALE_RUN_RECOVERED", err_summary)

        active_row = self.repo.get_discovery_run(active_run_id)
        self.assertEqual(active_row["status"], "running")

    def test_04_stale_run_recovery_idempotency(self) -> None:
        past_time = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at=past_time,
            status="running",
            query="idempotency_recovery",
        ))

        # First recovery
        rec1 = self.repo.recover_stale_discovery_runs(max_age_seconds=3600)
        self.assertEqual(rec1, [run_id])
        row_after_rec1 = self.repo.get_discovery_run(run_id)

        # Second recovery call
        rec2 = self.repo.recover_stale_discovery_runs(max_age_seconds=3600)
        self.assertEqual(rec2, [])
        row_after_rec2 = self.repo.get_discovery_run(run_id)

        # Verifications
        self.assertEqual(row_after_rec1["status"], row_after_rec2["status"])
        self.assertEqual(row_after_rec1["finished_at"], row_after_rec2["finished_at"])
        self.assertEqual(row_after_rec1["duration_ms"], row_after_rec2["duration_ms"])
        self.assertEqual(row_after_rec1["error_summary"], row_after_rec2["error_summary"])

    # C. Idempotency on Double Finalization
    def test_05_idempotent_double_finalization(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="double_finalization",
        ))

        # First finalization
        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:05:00Z",
            duration_ms=300000,
            discovered_count=10,
        )
        row1 = self.repo.get_discovery_run(run_id)

        # Re-finalization with exact same terminal status
        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:10:00Z",
            duration_ms=600000,
            discovered_count=999,
        )
        row2 = self.repo.get_discovery_run(run_id)

        self.assertEqual(row1["status"], row2["status"])
        self.assertEqual(row1["finished_at"], row2["finished_at"])
        self.assertEqual(row1["duration_ms"], row2["duration_ms"])
        self.assertEqual(row1["discovered_count"], row2["discovered_count"])

    # D. Pagination & Query Safety
    def test_06_pagination_and_deterministic_ordering(self) -> None:
        run_ids = []
        for i in range(5):
            rid = f"run-{i:02d}-{uuid4().hex[:4]}"
            self.repo.create_discovery_run(DiscoveryRun(
                id=rid,
                started_at=f"2026-08-14T10:{i:02d}:00Z",
                status="completed",
                query=f"query-{i}",
            ))
            run_ids.append(rid)

        # List runs through API
        res = self.client.get("/discovery/runs?limit=3&offset=0")
        self.assertEqual(res.status_code, 200)
        page1 = res.json()
        self.assertEqual(len(page1), 3)

        res2 = self.client.get("/discovery/runs?limit=3&offset=3")
        self.assertEqual(res2.status_code, 200)
        page2 = res2.json()
        self.assertEqual(len(page2), 2)

        # Verify deterministic descending order
        all_res = self.client.get("/discovery/runs?limit=100")
        returned_ids = [r["id"] for r in all_res.json()]
        self.assertEqual(returned_ids, sorted(returned_ids, reverse=True))

    def test_07_pagination_validation_and_status_filter(self) -> None:
        # Invalid status filter returns 400
        res_invalid_status = self.client.get("/discovery/runs?status=invalid_status")
        self.assertEqual(res_invalid_status.status_code, 400)

        # Negative limit or offset returns 422
        res_neg_limit = self.client.get("/discovery/runs?limit=0")
        self.assertEqual(res_neg_limit.status_code, 422)

        res_excess_limit = self.client.get("/discovery/runs?limit=500")
        self.assertEqual(res_excess_limit.status_code, 422)

        res_neg_offset = self.client.get("/discovery/runs?offset=-1")
        self.assertEqual(res_neg_offset.status_code, 422)

    # E. API Validation
    def test_08_api_run_endpoints_validation(self) -> None:
        # Non-existent run_id
        res_not_found = self.client.get("/discovery/runs/non-existent-run-id-12345")
        self.assertEqual(res_not_found.status_code, 404)
        self.assertIn("DISCOVERY_RUN_NOT_FOUND", res_not_found.json()["detail"])

        # Non-existent run summary
        res_summary_not_found = self.client.get("/discovery/runs/non-existent-run-id-12345/summary")
        self.assertEqual(res_summary_not_found.status_code, 404)

        # Running run details
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="running_check",
        ))
        res_running = self.client.get(f"/discovery/runs/{run_id}")
        self.assertEqual(res_running.status_code, 200)
        self.assertEqual(res_running.json()["status"], "running")

    # F. Secret Sanitization
    def test_09_secret_sanitization_in_discovery_responses(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="completed",
            query="sanitization_check",
        ))

        endpoints = [
            "/discovery/runs",
            f"/discovery/runs/{run_id}",
            f"/discovery/runs/{run_id}/summary",
            f"/discovery/runs/{run_id}/candidates",
        ]

        forbidden_tokens = ["password", "secret", "bearer", "authorization", "traceback", "smtp_pass"]

        for ep in endpoints:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            raw = res.text.lower()
            for tok in forbidden_tokens:
                self.assertNotIn(tok, raw)

    # G. Audit Trail Integrity
    def test_10_audit_trail_integrity(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="audit_integrity_check",
        ))

        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:01:00Z",
            duration_ms=60000,
        )

        logs = self.repo.list_audit_logs()
        run_logs = [l for l in logs if l["entity_id"] == run_id]
        actions = [l["action"] for l in run_logs]

        self.assertIn("discovery_run_created", actions)
        self.assertIn("discovery_run_completed", actions)

    # H. Concurrency (SQLite WAL)
    def test_11_concurrency_case_a_two_workers_same_target_state(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="concurrency_a",
        ))

        results = []
        errors = []

        def worker() -> None:
            local_repo = Repository(self.db_path)
            try:
                local_repo.update_discovery_run(
                    run_id,
                    status="completed",
                    finished_at="2026-08-14T10:01:00Z",
                    duration_ms=60000,
                )
                results.append("SUCCESS")
            except Exception as e:
                errors.append(str(e))
            finally:
                local_repo.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Both either succeed or safely complete due to idempotency
        self.assertEqual(len(results), 2)
        row = self.repo.get_discovery_run(run_id)
        self.assertEqual(row["status"], "completed")

    def test_12_concurrency_case_b_two_workers_conflicting_terminal_states(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="concurrency_b",
        ))

        results = []
        conflicts = []

        def worker_complete() -> None:
            local_repo = Repository(self.db_path)
            try:
                local_repo.update_discovery_run(
                    run_id,
                    status="completed",
                    finished_at="2026-08-14T10:01:00Z",
                    duration_ms=60000,
                )
                results.append("completed")
            except ValueError as e:
                if "INVALID_STATE_TRANSITION" in str(e):
                    conflicts.append("completed_rejected")
            finally:
                local_repo.close()

        def worker_fail() -> None:
            local_repo = Repository(self.db_path)
            try:
                local_repo.update_discovery_run(
                    run_id,
                    status="failed",
                    finished_at="2026-08-14T10:01:00Z",
                    duration_ms=60000,
                )
                results.append("failed")
            except ValueError as e:
                if "INVALID_STATE_TRANSITION" in str(e):
                    conflicts.append("failed_rejected")
            finally:
                local_repo.close()

        t1 = threading.Thread(target=worker_complete)
        t2 = threading.Thread(target=worker_fail)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Exactly one terminal state won, and the other was safely rejected
        self.assertEqual(len(results), 1)
        self.assertEqual(len(conflicts), 1)
        final_row = self.repo.get_discovery_run(run_id)
        self.assertIn(final_row["status"], ["completed", "failed"])

    # I. Failure Semantics
    def test_13_failure_semantics_completed_partial_failed(self) -> None:
        for st in ["completed", "partial", "failed"]:
            rid = str(uuid4())
            self.repo.create_discovery_run(DiscoveryRun(
                id=rid,
                started_at="2026-08-14T10:00:00Z",
                status="running",
                query=f"semantics_{st}",
            ))
            self.repo.update_discovery_run(rid, status=st, finished_at="2026-08-14T10:01:00Z", duration_ms=60000)
            row = self.repo.get_discovery_run(rid)
            self.assertEqual(row["status"], st)

    # J. No Auto Promotion Invariant
    def test_14_no_auto_promotion_during_run(self) -> None:
        initial_lead_count = len(self.repo.list_leads())
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 2, "auto_qualify": True})
        self.assertEqual(res.status_code, 200)

        # Invariant: leads table remains completely untouched
        after_lead_count = len(self.repo.list_leads())
        self.assertEqual(initial_lead_count, after_lead_count)

    # K. SMTP Safety
    def test_15_smtp_safety_invariants(self) -> None:
        self.assertTrue(self.settings.test_mode)
        self.assertTrue(self.settings.require_human_approval)
        send_logs = self.repo.list_send_logs()
        self.assertEqual(len(send_logs), 0)


if __name__ == "__main__":
    unittest.main()
