from __future__ import annotations

import gc
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.discovery import (
    DiscoveryAdapter,
    DiscoveryMetrics,
    MockPublicDirectoryAdapter,
    QualificationEngine,
)
from naturwell.discovery_jobs import (
    DiscoveryJobWorker,
    compute_retry_delay,
    execute_discovery_job,
    is_transient_error,
    run_due_jobs,
)
from naturwell.models import DiscoveryCandidate, DiscoveryJob, DiscoveryRun, Evidence
from naturwell.repository import Repository, compute_next_run, now
from naturwell.services import OutboundMailer


class TransientFailingAdapter(DiscoveryAdapter):
    """Adapter that raises transient network/timeout errors."""

    def discover(self, query: str, market: str = "DE", limit: int = 10, metrics: DiscoveryMetrics | None = None, **kwargs: Any) -> list[DiscoveryCandidate]:
        raise TimeoutError("Connection timed out to provider: 504 Gateway Timeout")


class PermanentFailingAdapter(DiscoveryAdapter):
    """Adapter that raises permanent configuration errors."""

    def discover(self, query: str, market: str = "DE", limit: int = 10, metrics: DiscoveryMetrics | None = None, **kwargs: Any) -> list[DiscoveryCandidate]:
        raise ValueError("INVALID_MARKET_CONFIGURATION: Market not supported")


class PartialFailingAdapter(DiscoveryAdapter):
    """Adapter that records non-fatal fetch errors."""

    def discover(self, query: str, market: str = "DE", limit: int = 10, metrics: DiscoveryMetrics | None = None, **kwargs: Any) -> list[DiscoveryCandidate]:
        if metrics is not None:
            metrics.discovered_count = 1
            metrics.robots_blocked_count = 1
        return []


class DiscoveryWorkerHardeningTests(unittest.TestCase):
    """Comprehensive test suite for Phase 3.4 Discovery Job Worker & Execution Engine Hardening."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "discovery_worker_test.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
        )
        self.mailer = OutboundMailer(self.repo, self.settings)
        self.qual_engine = QualificationEngine(self.repo)

        # Patch singletons in api_module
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

    # 1. Test claim due job
    def test_01_claim_due_job(self) -> None:
        past_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Claimable Due Job",
            state="active",
            next_run_at=past_ts,
        ))

        worker_id = "worker-alpha"
        claimed = self.repo.claim_discovery_job(job_id, worker_id=worker_id, lease_seconds=60)
        self.assertTrue(claimed)

        job = self.repo.get_discovery_job(job_id)
        self.assertEqual(job["locked_by"], worker_id)
        self.assertIsNotNone(job["lease_until"])

    # 2. Test second worker cannot claim active job
    def test_02_second_worker_cannot_claim_active_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Contested Job",
            state="active",
        ))

        # Worker 1 claims
        claimed1 = self.repo.claim_discovery_job(job_id, worker_id="worker-1", lease_seconds=300)
        self.assertTrue(claimed1)

        # Worker 2 tries to claim
        claimed2 = self.repo.claim_discovery_job(job_id, worker_id="worker-2", lease_seconds=300)
        self.assertFalse(claimed2)

        # Confirm worker 1 still holds lease
        job = self.repo.get_discovery_job(job_id)
        self.assertEqual(job["locked_by"], "worker-1")

    # 3. Test expired lease can be reclaimed
    def test_03_expired_lease_can_be_reclaimed(self) -> None:
        expired_ts = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Expired Lease Job",
            state="active",
            locked_by="dead-worker",
            lease_until=expired_ts,
        ))

        # Worker 2 claims the job with expired lease
        claimed = self.repo.claim_discovery_job(job_id, worker_id="worker-2", lease_seconds=120)
        self.assertTrue(claimed)

        job = self.repo.get_discovery_job(job_id)
        self.assertEqual(job["locked_by"], "worker-2")

    # 4. Test active lease cannot be stolen
    def test_04_active_lease_cannot_be_stolen(self) -> None:
        active_until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Protected Lease Job",
            state="active",
            locked_by="worker-primary",
            lease_until=active_until,
        ))

        # Attempt to release or claim with another worker fails
        released = self.repo.release_discovery_job_lease(job_id, worker_id="worker-intruder")
        self.assertFalse(released)

        claimed = self.repo.claim_discovery_job(job_id, worker_id="worker-intruder", lease_seconds=60)
        self.assertFalse(claimed)

        # Same worker can re-claim / renew
        renewed = self.repo.claim_discovery_job(job_id, worker_id="worker-primary", lease_seconds=60)
        self.assertTrue(renewed)

    # 5. Test worker successful execution
    def test_05_worker_successful_execution(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Successful Worker Job",
            adapter_type="mock",
            requested_limit=2,
            auto_qualify=True,
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-success")
        res = worker.execute_job(job_id)

        self.assertEqual(res["status"], "completed")
        self.assertGreaterEqual(res["candidates_discovered"], 2)
        self.assertEqual(res["candidates_saved"], 2)
        self.assertGreaterEqual(res["candidates_qualified"], 1)
        self.assertIsNotNone(res["run_id"])

        # Check job status & lease cleared
        job = self.repo.get_discovery_job(job_id)
        self.assertIsNone(job["locked_by"])
        self.assertIsNone(job["lease_until"])
        self.assertEqual(job["run_count"], 1)
        self.assertEqual(job["consecutive_failures"], 0)
        self.assertIsNotNone(job["next_run_at"])

    # 6. Test worker partial execution
    def test_06_worker_partial_execution(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Partial Execution Job",
        ))

        worker = DiscoveryJobWorker(
            self.repo,
            worker_id="worker-partial",
            adapter_override=PartialFailingAdapter(),
        )
        res = worker.execute_job(job_id)

        self.assertEqual(res["status"], "partial")
        job = self.repo.get_discovery_job(job_id)
        self.assertEqual(job["consecutive_failures"], 0)
        self.assertIsNone(job["locked_by"])

    # 7. Test transient failure schedules retry
    def test_07_transient_failure_schedules_retry(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Transient Fail Job",
            max_retries=3,
        ))

        worker = DiscoveryJobWorker(
            self.repo,
            worker_id="worker-retry",
            adapter_override=TransientFailingAdapter(),
            base_retry_delay=30,
        )
        res = worker.execute_job(job_id)

        self.assertEqual(res["status"], "failed")
        self.assertIn("RETRY_SCHEDULED", str(res["retry_decision"]))
        self.assertEqual(res["attempt"], 1)

        job = self.repo.get_discovery_job(job_id)
        self.assertEqual(job["consecutive_failures"], 1)
        self.assertIsNone(job["locked_by"])
        self.assertIsNotNone(job["next_run_at"])

        # Check audit event
        audits = self.repo.list_audit_logs()
        retry_events = [a for a in audits if a["action"] == "discovery_job_retry_scheduled" and a["entity_id"] == job_id]
        self.assertEqual(len(retry_events), 1)

    # 8. Test permanent failure does not retry
    def test_08_permanent_failure_does_not_retry(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Permanent Fail Job",
            max_retries=3,
        ))

        worker = DiscoveryJobWorker(
            self.repo,
            worker_id="worker-perm",
            adapter_override=PermanentFailingAdapter(),
        )
        res = worker.execute_job(job_id)

        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["retry_decision"], "NO_RETRY_PERMANENT")

        job = self.repo.get_discovery_job(job_id)
        self.assertIsNone(job["locked_by"])

    # 9. Test retry backoff is bounded
    def test_09_retry_backoff_is_bounded(self) -> None:
        self.assertEqual(compute_retry_delay(1, base_delay=60, max_delay=300), 60)
        self.assertEqual(compute_retry_delay(2, base_delay=60, max_delay=300), 120)
        self.assertEqual(compute_retry_delay(3, base_delay=60, max_delay=300), 240)
        self.assertEqual(compute_retry_delay(4, base_delay=60, max_delay=300), 300)  # Capped at max_delay
        self.assertEqual(compute_retry_delay(10, base_delay=60, max_delay=300), 300)

    # 10. Test worker does not auto promote
    def test_10_worker_does_not_auto_promote(self) -> None:
        initial_leads = len(self.repo.list_leads())
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Safe Worker Job",
            adapter_type="mock",
            auto_qualify=True,
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-nopromo")
        worker.execute_job(job_id)

        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 11. Test worker never sends SMTP
    def test_11_worker_never_sends_smtp(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="No SMTP Job",
            adapter_type="mock",
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-nosmtp")
        worker.execute_job(job_id)

        send_logs = self.repo.list_send_logs()
        self.assertEqual(len(send_logs), 0)

    # 12. Test worker creates DiscoveryRun
    def test_12_worker_creates_discovery_run(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="job-run-check",
            name="Run Creator Job",
            query="neurology coordination",
            market="DE",
            adapter_type="mock",
            requested_limit=3,
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-runner")
        res = worker.execute_job(job_id)

        run_id = res["run_id"]
        self.assertIsNotNone(run_id)
        run = self.repo.get_discovery_run(run_id)
        self.assertEqual(run["job_id"], job_id)
        self.assertEqual(run["query"], "neurology coordination")

    # 13. Test worker updates job next run
    def test_13_worker_updates_job_next_run(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Next Run Job",
            schedule="daily",
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-next")
        worker.execute_job(job_id)

        job = self.repo.get_discovery_job(job_id)
        self.assertIsNotNone(job["last_run_at"])
        self.assertIsNotNone(job["next_run_at"])
        self.assertGreater(job["next_run_at"], now())

    # 14. Test worker releases lease
    def test_14_worker_releases_lease(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Lease Release Job",
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-releaser")
        worker.execute_job(job_id)

        job = self.repo.get_discovery_job(job_id)
        self.assertIsNone(job["locked_by"])
        self.assertIsNone(job["lease_until"])

    # 15. Test two workers one execution concurrency
    def test_15_two_workers_one_execution_concurrency(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="job-race-1",
            name="Race Condition Job",
            adapter_type="mock",
            requested_limit=1,
        ))

        worker_a_in_flight = threading.Event()
        worker_b_done = threading.Event()

        class PausingAdapter(MockPublicDirectoryAdapter):
            def discover(self, query: str, **kwargs: Any) -> list[DiscoveryCandidate]:
                worker_a_in_flight.set()
                worker_b_done.wait(timeout=2.0)
                return super().discover(query, **kwargs)

        results: list[str] = []
        errors: list[str] = []

        def worker_task_a() -> None:
            local_repo = Repository(self.db_path)
            try:
                w = DiscoveryJobWorker(local_repo, worker_id="worker-A", adapter_override=PausingAdapter())
                w.execute_job(job_id)
                results.append("worker-A")
            except Exception as exc:
                errors.append(f"worker-A: {str(exc)}")
            finally:
                local_repo.close()

        def worker_task_b() -> None:
            worker_a_in_flight.wait(timeout=2.0)
            local_repo = Repository(self.db_path)
            try:
                w = DiscoveryJobWorker(local_repo, worker_id="worker-B")
                w.execute_job(job_id)
                results.append("worker-B")
            except Exception as exc:
                errors.append(f"worker-B: {str(exc)}")
            finally:
                worker_b_done.set()
                local_repo.close()

        t1 = threading.Thread(target=worker_task_a)
        t2 = threading.Thread(target=worker_task_b)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Worker A succeeded, Worker B was rejected due to active lease / running run
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "worker-A")
        self.assertEqual(len(errors), 1)
        self.assertIn("JOB_ALREADY_RUNNING", errors[0])
        runs = self.repo.list_job_executions(job_id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "completed")

    # 16. Test worker recovery after stale lease
    def test_16_worker_recovery_after_stale_lease(self) -> None:
        past_lease = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="stale-lease-job",
            name="Stale Crashed Job",
            locked_by="crashed-worker-99",
            lease_until=past_lease,
        ))

        # Create an orphaned running DiscoveryRun for this job
        orphan_run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=orphan_run_id,
            started_at=past_lease,
            status="running",
            job_id=job_id,
        ))

        recovery_res = self.repo.recover_expired_job_leases()
        self.assertIn(job_id, recovery_res["recovered_jobs"])
        self.assertIn(orphan_run_id, recovery_res["recovered_runs"])

        # Check job lease is cleared
        job = self.repo.get_discovery_job(job_id)
        self.assertIsNone(job["locked_by"])
        self.assertIsNone(job["lease_until"])

        # Check run status updated to failed
        run = self.repo.get_discovery_run(orphan_run_id)
        self.assertEqual(run["status"], "failed")

    # 17. Test no duplicate audit on idempotent completion
    def test_17_no_duplicate_audit_on_idempotent_completion(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Audit Verification Job",
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-audit")
        worker.execute_job(job_id)

        audits = self.repo.list_audit_logs()
        completed_events = [a for a in audits if a["action"] == "discovery_job_completed" and a["entity_id"] == job_id]
        self.assertEqual(len(completed_events), 1)

    # 18. Test no secrets in worker result
    def test_18_no_secrets_in_worker_result(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Secret Guard Job",
        ))

        worker = DiscoveryJobWorker(self.repo, worker_id="worker-sec")
        res = worker.execute_job(job_id)

        res_str = json.dumps(res).lower()
        for forbidden in ["password", "secret", "token", "traceback", "private_key"]:
            self.assertNotIn(forbidden, res_str)

    # 19. Test no real network requests
    def test_19_no_real_network_requests(self) -> None:
        adapter = MockPublicDirectoryAdapter()
        metrics = DiscoveryMetrics()
        candidates = adapter.discover("medical tourism", market="DE", limit=3, metrics=metrics)
        self.assertGreater(len(candidates), 0)
        self.assertEqual(metrics.ssrf_blocked_count, 0)
        self.assertEqual(metrics.fetch_error_count, 0)

    # 20. Test API endpoints (claim, recover, executions)
    def test_20_existing_phase_regression(self) -> None:
        # Create job
        res_create = self.client.post("/discovery/jobs", json={
            "name": "API Hardening Job",
            "schedule": "daily",
            "max_retries": 4,
        })
        self.assertEqual(res_create.status_code, 201)
        job_id = res_create.json()["id"]
        self.assertEqual(res_create.json()["max_retries"], 4)

        # Claim job via API
        res_claim = self.client.post(f"/discovery/jobs/{job_id}/claim", json={
            "worker_id": "api-worker-1",
            "lease_seconds": 180,
        })
        self.assertEqual(res_claim.status_code, 200)
        self.assertTrue(res_claim.json()["claimed"])

        # Conflicting claim via API fails
        res_claim_conflict = self.client.post(f"/discovery/jobs/{job_id}/claim", json={
            "worker_id": "api-worker-2",
            "lease_seconds": 180,
        })
        self.assertEqual(res_claim_conflict.status_code, 409)

        # Recover API
        res_recover = self.client.post("/discovery/jobs/recover")
        self.assertEqual(res_recover.status_code, 200)
        self.assertIn("recovered_jobs", res_recover.json())

        # Run job manually via API by the claiming worker
        res_run = self.client.post(f"/discovery/jobs/{job_id}/run", json={"actor": "api-worker-1"})
        self.assertEqual(res_run.status_code, 200)
        self.assertEqual(res_run.json()["status"], "completed")

        # List executions API
        res_execs = self.client.get(f"/discovery/jobs/{job_id}/executions")
        self.assertEqual(res_execs.status_code, 200)
        self.assertGreaterEqual(len(res_execs.json()), 1)


if __name__ == "__main__":
    unittest.main()
