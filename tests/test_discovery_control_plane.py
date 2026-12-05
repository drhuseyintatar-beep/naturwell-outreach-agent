from __future__ import annotations

import gc
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
import threading

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryRun
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class DiscoveryControlPlaneHardeningTests(unittest.TestCase):
    """Deterministic, offline test suite for Phase 3.1 Discovery Control Plane Hardening & Production-Readiness."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "control_plane_hardening.db")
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

    # 1. Valid state transitions
    def test_01_valid_state_transitions(self) -> None:
        for target_status in ["completed", "partial", "failed"]:
            run_id = str(uuid4())
            self.repo.create_discovery_run(DiscoveryRun(
                id=run_id,
                started_at="2026-08-14T10:00:00Z",
                status="running",
                query="valid_transition_test",
            ))

            self.repo.update_discovery_run(
                run_id,
                status=target_status,
                finished_at="2026-08-14T10:01:00Z",
                duration_ms=60000,
            )
            row = self.repo.get_discovery_run(run_id)
            self.assertEqual(row["status"], target_status)

    # 2. Invalid state transitions
    def test_02_invalid_state_transitions(self) -> None:
        # Completed -> any other state is forbidden
        run_1 = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_1,
            started_at="2026-08-14T10:00:00Z",
            status="completed",
            query="test",
        ))
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_1, status="running")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_1, status="failed")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        # Partial -> completed is forbidden
        run_2 = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_2,
            started_at="2026-08-14T10:00:00Z",
            status="partial",
            query="test",
        ))
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_2, status="completed")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        # Failed -> running is forbidden
        run_3 = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_3,
            started_at="2026-08-14T10:00:00Z",
            status="failed",
            query="test",
        ))
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_3, status="running")
        self.assertIn("INVALID_STATE_TRANSITION", str(ctx.exception))

        # Invalid status string
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_1, status="unknown_status")
        self.assertIn("INVALID_STATUS", str(ctx.exception))

    # 3. Terminal state immutability
    def test_03_terminal_state_immutability(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            finished_at="2026-08-14T10:05:00Z",
            duration_ms=300000,
            status="completed",
            query="immutable_test",
        ))

        # Attempting to overwrite finished_at and duration on a finalized run
        self.repo.update_discovery_run(
            run_id,
            finished_at="2026-08-14T12:00:00Z",
            duration_ms=999999,
        )
        row = self.repo.get_discovery_run(run_id)
        self.assertEqual(row["finished_at"], "2026-08-14T10:05:00Z")
        self.assertEqual(row["duration_ms"], 300000)

    # 4. Double finalization idempotency
    def test_04_double_finalization_idempotency(self) -> None:
        for term_status in ["completed", "partial", "failed"]:
            run_id = str(uuid4())
            self.repo.create_discovery_run(DiscoveryRun(
                id=run_id,
                started_at="2026-08-14T10:00:00Z",
                status="running",
                query="double_final_test",
            ))

            # First finalization
            self.repo.update_discovery_run(
                run_id,
                status=term_status,
                finished_at="2026-08-14T10:01:00Z",
                duration_ms=60000,
                discovered_count=10,
            )

            # Second finalization with identical terminal status
            self.repo.update_discovery_run(
                run_id,
                status=term_status,
                finished_at="2026-08-14T10:02:00Z",
                duration_ms=120000,
                discovered_count=99,
            )

            row = self.repo.get_discovery_run(run_id)
            self.assertEqual(row["status"], term_status)
            self.assertEqual(row["finished_at"], "2026-08-14T10:01:00Z")
            self.assertEqual(row["duration_ms"], 60000)
            self.assertEqual(row["discovered_count"], 10)

    # 5. Stale running run recovery
    def test_05_stale_running_run_recovery(self) -> None:
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        recent_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()

        stale_run = str(uuid4())
        recent_run = str(uuid4())

        self.repo.create_discovery_run(DiscoveryRun(
            id=stale_run,
            started_at=stale_time,
            status="running",
            query="stale",
        ))
        self.repo.create_discovery_run(DiscoveryRun(
            id=recent_run,
            started_at=recent_time,
            status="running",
            query="recent",
        ))

        # Recover runs older than 1 hour (3600 seconds)
        recovered = self.repo.recover_stale_discovery_runs(max_age_seconds=3600, actor="cron_watchdog")
        self.assertIn(stale_run, recovered)
        self.assertNotIn(recent_run, recovered)

        stale_row = self.repo.get_discovery_run(stale_run)
        self.assertEqual(stale_row["status"], "failed")
        self.assertIsNotNone(stale_row["finished_at"])
        self.assertGreater(stale_row["duration_ms"], 0)
        err_sum = json.loads(stale_row["error_summary"])
        self.assertIn("STALE_RUN_RECOVERED", err_sum)

        recent_row = self.repo.get_discovery_run(recent_run)
        self.assertEqual(recent_row["status"], "running")

    # 6. Recovery idempotency
    def test_06_recovery_idempotency(self) -> None:
        stale_time = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        stale_run = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=stale_run,
            started_at=stale_time,
            status="running",
            query="stale_idempotent",
        ))

        rec_1 = self.repo.recover_stale_discovery_runs(max_age_seconds=3600)
        self.assertEqual(len(rec_1), 1)

        # Calling recovery again should find 0 running stale runs
        rec_2 = self.repo.recover_stale_discovery_runs(max_age_seconds=3600)
        self.assertEqual(len(rec_2), 0)

    # 7. Concurrent finalization
    def test_07_concurrent_finalization(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="concurrency_test",
        ))

        results: list[str] = []
        errors: list[Exception] = []

        def worker(target_status: str) -> None:
            try:
                self.repo.update_discovery_run(
                    run_id,
                    status=target_status,
                    finished_at="2026-08-14T10:01:00Z",
                    duration_ms=60000,
                )
                results.append(target_status)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker, args=("completed",))
        t2 = threading.Thread(target=worker, args=("completed",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Both workers trying to write "completed" succeed idempotently
        row = self.repo.get_discovery_run(run_id)
        self.assertEqual(row["status"], "completed")

    # 8. Negative metric rejection
    def test_08_negative_metric_rejection(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.repo.create_discovery_run(DiscoveryRun(
                id=str(uuid4()),
                started_at="2026-08-14T10:00:00Z",
                discovered_count=-5,
            ))
        self.assertIn("NEGATIVE_METRIC_NOT_ALLOWED", str(ctx.exception))

        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
        ))
        with self.assertRaises(ValueError) as ctx:
            self.repo.update_discovery_run(run_id, duration_ms=-100)
        self.assertIn("NEGATIVE_METRIC_NOT_ALLOWED", str(ctx.exception))

    # 9. Metric consistency
    def test_09_metric_consistency(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            discovered_count=10,
            fetched_count=10,
            candidate_count=8,
            qualified_count=5,
            rejected_count=3,
            promoted_count=0,
            duration_ms=1500,
        ))
        summary = self.repo.summarize_discovery_run(run_id)
        self.assertGreaterEqual(summary["summary"]["candidates"], summary["summary"]["qualified"])
        self.assertGreaterEqual(summary["summary"]["candidates"], summary["summary"]["rejected"])
        self.assertGreaterEqual(summary["summary"]["discovered"], 0)
        self.assertGreaterEqual(summary["duration_ms"], 0)

    # 10. Malformed error summary handling
    def test_10_malformed_error_summary_handling(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
        ))

        # String summary or bad format is safely sanitized
        self.repo.update_discovery_run(
            run_id,
            error_summary={"VALID_ERROR": 3, "BAD_VAL": -1},  # negative value filtered out
            rejection_summary="invalid_json_string",
        )
        row = self.repo.get_discovery_run(run_id)
        err = json.loads(row["error_summary"])
        rej = json.loads(row["rejection_summary"])
        self.assertEqual(err, {"VALID_ERROR": 3})
        self.assertEqual(rej, {})

    # 11. API 404 behavior
    def test_11_api_404_behavior(self) -> None:
        fake_id = "non-existent-run-id"
        res1 = self.client.get(f"/discovery/runs/{fake_id}")
        self.assertEqual(res1.status_code, 404)
        self.assertEqual(res1.json()["detail"], "DISCOVERY_RUN_NOT_FOUND")

        res2 = self.client.get(f"/discovery/runs/{fake_id}/summary")
        self.assertEqual(res2.status_code, 404)
        self.assertEqual(res2.json()["detail"], "DISCOVERY_RUN_NOT_FOUND")

        res3 = self.client.get(f"/discovery/runs/{fake_id}/candidates")
        self.assertEqual(res3.status_code, 404)
        self.assertEqual(res3.json()["detail"], "DISCOVERY_RUN_NOT_FOUND")

    # 12. API validation behavior
    def test_12_api_validation_behavior(self) -> None:
        res1 = self.client.get("/discovery/runs?status=invalid_status_filter")
        self.assertEqual(res1.status_code, 400)
        self.assertEqual(res1.json()["detail"], "INVALID_STATUS_FILTER")

        res2 = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "limit": 0,  # ge=1 violation
        })
        self.assertEqual(res2.status_code, 422)

    # 13. API secret leakage protection
    def test_13_api_secret_leakage_protection(self) -> None:
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 2})
        self.assertEqual(res.status_code, 200)
        run_id = res.json()["run_id"]

        for ep in [
            f"/discovery/runs/{run_id}",
            f"/discovery/runs/{run_id}/summary",
            f"/discovery/runs/{run_id}/candidates",
            "/discovery/runs",
        ]:
            resp = self.client.get(ep)
            self.assertEqual(resp.status_code, 200)
            raw = resp.text.lower()
            self.assertNotIn("password", raw)
            self.assertNotIn("smtp_user", raw)
            self.assertNotIn("token", raw)
            self.assertNotIn("secret", raw)
            self.assertNotIn("c:\\users", raw)
            self.assertNotIn("traceback", raw)

    # 14. Audit event integrity
    def test_14_audit_event_integrity(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="running",
            query="audit_integrity",
        ))
        self.repo.update_discovery_run(
            run_id,
            status="completed",
            finished_at="2026-08-14T10:01:00Z",
            duration_ms=60000,
        )

        logs = self.repo.list_audit_logs()
        run_events = [l for l in logs if l["entity_id"] == run_id]
        actions = [e["action"] for e in run_events]
        self.assertIn("discovery_run_created", actions)
        self.assertIn("discovery_run_completed", actions)

    # 15. No SMTP send during discovery
    def test_15_no_smtp_send(self) -> None:
        initial_sends = len(self.repo.list_send_logs())
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 3})
        self.assertEqual(res.status_code, 200)
        after_sends = len(self.repo.list_send_logs())
        self.assertEqual(initial_sends, after_sends)

    # 16. No auto-promotion
    def test_16_no_auto_promotion(self) -> None:
        initial_leads = len(self.repo.list_leads())
        res = self.client.post("/discovery/run", json={
            "adapter_type": "mock",
            "query": "coordination",
            "limit": 5,
            "auto_qualify": True,
        })
        self.assertEqual(res.status_code, 200)
        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 17. TEST_MODE remains enforced
    def test_17_test_mode_remains_enforced(self) -> None:
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["test_mode"])
        self.assertTrue(data["require_human_approval"])


if __name__ == "__main__":
    unittest.main()
