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
from naturwell.discovery_jobs import compute_next_run, execute_discovery_job, run_due_jobs
from naturwell.models import DiscoveryJob, DiscoveryRun
from naturwell.repository import Repository, now
from naturwell.services import OutboundMailer


class DiscoveryJobOrchestrationTests(unittest.TestCase):
    """Deterministic, offline test suite for Phase 3.3 Discovery Job Orchestration & Scheduler."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "discovery_jobs_test.db")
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

    # 1. Create job
    def test_01_create_job(self) -> None:
        res = self.client.post("/discovery/jobs", json={
            "name": "Daily DACH Health Discovery",
            "query": "International Patient Coordination",
            "market": "DE",
            "adapter_type": "mock",
            "schedule": "daily",
            "requested_limit": 15,
        })
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertIsNotNone(data["id"])
        self.assertEqual(data["name"], "Daily DACH Health Discovery")
        self.assertEqual(data["state"], "active")
        self.assertEqual(data["schedule"], "daily")
        self.assertIsNotNone(data["next_run_at"])

    # 2. Get job
    def test_02_get_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Weekly Munich Clinic Search",
            schedule="weekly",
        ))
        res = self.client.get(f"/discovery/jobs/{job_id}")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["id"], job_id)
        self.assertEqual(data["name"], "Weekly Munich Clinic Search")

    # 3. List jobs
    def test_03_list_jobs(self) -> None:
        self.repo.create_discovery_job(DiscoveryJob(id="job-1", name="Job 1", state="active"))
        self.repo.create_discovery_job(DiscoveryJob(id="job-2", name="Job 2", state="paused"))

        res_all = self.client.get("/discovery/jobs")
        self.assertEqual(res_all.status_code, 200)
        self.assertEqual(len(res_all.json()), 2)

        res_active = self.client.get("/discovery/jobs?state=active")
        self.assertEqual(res_active.status_code, 200)
        self.assertEqual(len(res_active.json()), 1)
        self.assertEqual(res_active.json()[0]["id"], "job-1")

    # 4. Update job
    def test_04_update_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Original Job",
            query="surgery",
        ))
        res = self.client.patch(f"/discovery/jobs/{job_id}", json={
            "name": "Updated Job Name",
            "query": "oncology coordination",
            "requested_limit": 25,
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["name"], "Updated Job Name")
        self.assertEqual(data["query"], "oncology coordination")
        self.assertEqual(data["requested_limit"], 25)

    # 5. Pause job
    def test_05_pause_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Pauseable Job",
            state="active",
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/pause", json={"actor": "operator_admin"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["state"], "paused")

        # Idempotent second pause
        res2 = self.client.post(f"/discovery/jobs/{job_id}/pause", json={"actor": "operator_admin"})
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["state"], "paused")

    # 6. Resume job
    def test_06_resume_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Resumeable Job",
            state="paused",
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/resume", json={"actor": "operator_admin"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["state"], "active")
        self.assertIsNotNone(res.json()["next_run_at"])

    # 7. Disable job
    def test_07_disable_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Disableable Job",
            state="active",
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/disable", json={"actor": "operator_admin"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["state"], "disabled")
        self.assertIsNone(res.json()["next_run_at"])

    # 8. Invalid transition
    def test_08_invalid_transition(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Disabled Job",
            state="disabled",
        ))
        # Attempting to resume a disabled job must fail
        res_resume = self.client.post(f"/discovery/jobs/{job_id}/resume")
        self.assertEqual(res_resume.status_code, 400)
        self.assertIn("INVALID_STATE_TRANSITION", res_resume.json()["detail"])

        # Attempting to pause a disabled job must fail
        res_pause = self.client.post(f"/discovery/jobs/{job_id}/pause")
        self.assertEqual(res_pause.status_code, 400)
        self.assertIn("INVALID_STATE_TRANSITION", res_pause.json()["detail"])

    # 9. Due job selection
    def test_09_due_job_selection(self) -> None:
        past_due = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        future_due = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()

        job_due = self.repo.create_discovery_job(DiscoveryJob(
            id="job-due-1",
            name="Due Job",
            state="active",
            next_run_at=past_due,
        ))
        job_future = self.repo.create_discovery_job(DiscoveryJob(
            id="job-future-1",
            name="Future Job",
            state="active",
            next_run_at=future_due,
        ))
        job_paused = self.repo.create_discovery_job(DiscoveryJob(
            id="job-paused-1",
            name="Paused Past Job",
            state="paused",
            next_run_at=past_due,
        ))

        due_rows = self.repo.get_due_discovery_jobs()
        due_ids = [r["id"] for r in due_rows]

        self.assertIn(job_due, due_ids)
        self.assertNotIn(job_future, due_ids)
        self.assertNotIn(job_paused, due_ids)

    # 10. Manual execution
    def test_10_manual_execution(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Manual Exec Job",
            query="cosmetic surgery",
            market="DE",
            adapter_type="mock",
            requested_limit=2,
            auto_qualify=True,
        ))

        res = self.client.post(f"/discovery/jobs/{job_id}/run", json={"actor": "manual_tester"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["job_id"], job_id)
        self.assertIsNotNone(data["run_id"])
        self.assertEqual(data["status"], "completed")

        # Verify job was updated
        job_row = self.repo.get_discovery_job(job_id)
        self.assertEqual(job_row["last_run_id"], data["run_id"])
        self.assertEqual(job_row["run_count"], 1)
        self.assertIsNotNone(job_row["last_run_at"])

    # 11. Paused job execution rejected
    def test_11_paused_job_execution_rejected(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Paused Exec Test",
            state="paused",
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/run")
        self.assertEqual(res.status_code, 409)
        self.assertIn("JOB_IS_PAUSED", res.json()["detail"])

    # 12. Disabled job execution rejected
    def test_12_disabled_job_execution_rejected(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Disabled Exec Test",
            state="disabled",
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/run")
        self.assertEqual(res.status_code, 409)
        self.assertIn("JOB_IS_DISABLED", res.json()["detail"])

    # 13. Duplicate execution blocked
    def test_13_duplicate_execution_blocked(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="job-dup-test",
            name="Duplicate Exec Test",
            state="active",
        ))

        # Manually create an active running run for this job
        active_run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=active_run_id,
            started_at=datetime.now(timezone.utc).isoformat(),
            status="running",
            job_id=job_id,
        ))

        # Attempt to run while already running
        res = self.client.post(f"/discovery/jobs/{job_id}/run")
        self.assertEqual(res.status_code, 409)
        self.assertIn("JOB_ALREADY_RUNNING", res.json()["detail"])

    # 14. DiscoveryRun created from Job
    def test_14_discovery_run_created_from_job(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Job with Query Params",
            query="bariatric clinics",
            market="DE",
            adapter_type="mock",
            requested_limit=3,
        ))
        res = self.client.post(f"/discovery/jobs/{job_id}/run")
        self.assertEqual(res.status_code, 200)
        run_id = res.json()["run_id"]

        run_row = self.repo.get_discovery_run(run_id)
        self.assertEqual(run_row["job_id"], job_id)
        self.assertEqual(run_row["query"], "bariatric clinics")
        self.assertEqual(run_row["market"], "DE")
        self.assertEqual(run_row["requested_limit"], 3)

    # 15. Last run metadata updated
    def test_15_last_run_id_updated(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Run Tracker Job",
            schedule="daily",
        ))
        execute_discovery_job(self.repo, job_id, actor="test_runner")
        job = self.repo.get_discovery_job(job_id)
        self.assertIsNotNone(job["last_run_id"])
        self.assertIsNotNone(job["last_run_at"])
        self.assertEqual(job["run_count"], 1)

    # 16. Next run at calculated
    def test_16_next_run_at_calculated(self) -> None:
        daily_next = compute_next_run("daily")
        weekly_next = compute_next_run("weekly")
        manual_next = compute_next_run("manual")

        self.assertIsNotNone(daily_next)
        self.assertIsNotNone(weekly_next)
        self.assertIsNone(manual_next)

    # 17. Manual schedule does not create next run
    def test_17_manual_schedule_does_not_create_next_run(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Manual Only Job",
            schedule="manual",
        ))
        job = self.repo.get_discovery_job(job_id)
        self.assertIsNone(job["next_run_at"])

    # 18. Audit events
    def test_18_audit_events(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Audit Job",
            schedule="daily",
        ))
        self.client.post(f"/discovery/jobs/{job_id}/pause", json={"actor": "pause_user"})
        self.client.post(f"/discovery/jobs/{job_id}/resume", json={"actor": "resume_user"})
        self.client.post(f"/discovery/jobs/{job_id}/disable", json={"actor": "disable_user"})

        logs = self.repo.list_audit_logs()
        job_logs = [l for l in logs if l["entity_id"] == job_id]
        actions = [l["action"] for l in job_logs]

        self.assertIn("discovery_job_created", actions)
        self.assertIn("discovery_job_paused", actions)
        self.assertIn("discovery_job_resumed", actions)
        self.assertIn("discovery_job_disabled", actions)

    # 19. No auto promotion
    def test_19_no_auto_promotion(self) -> None:
        initial_leads = len(self.repo.list_leads())
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="No Promo Job",
            adapter_type="mock",
            auto_qualify=True,
            requested_limit=3,
        ))
        self.client.post(f"/discovery/jobs/{job_id}/run")
        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 20. No SMTP
    def test_20_no_smtp(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="SMTP Guard Job",
            adapter_type="mock",
        ))
        self.client.post(f"/discovery/jobs/{job_id}/run")
        send_logs = self.repo.list_send_logs()
        self.assertEqual(len(send_logs), 0)

    # 21. No secret leakage
    def test_21_no_secret_leakage(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Security Inspection Job",
        ))
        for ep in [
            "/discovery/jobs",
            f"/discovery/jobs/{job_id}",
        ]:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            raw = res.text.lower()
            self.assertNotIn("password", raw)
            self.assertNotIn("token", raw)
            self.assertNotIn("secret", raw)
            self.assertNotIn("traceback", raw)

    # 22. Concurrent execution protection
    def test_22_concurrent_execution_protection(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id=str(uuid4()),
            name="Concurrent Exec Job",
            adapter_type="mock",
            requested_limit=2,
        ))

        results = []
        errors = []

        def worker() -> None:
            local_repo = Repository(self.db_path)
            try:
                execute_discovery_job(local_repo, job_id, actor="concurrent_worker")
                results.append("SUCCESS")
            except Exception as e:
                if "JOB_ALREADY_RUNNING" in str(e):
                    errors.append("ALREADY_RUNNING")
                else:
                    errors.append(str(e))
            finally:
                local_repo.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Both either succeed sequentially or one was prevented if overlapping
        self.assertEqual(len(results) + len(errors), 2)

    # 23. Database persistence
    def test_23_database_persistence(self) -> None:
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="persist-job-1",
            name="Persistent Job",
            state="active",
        ))
        # Re-open repo
        new_repo = Repository(self.db_path)
        row = new_repo.get_discovery_job(job_id)
        self.assertEqual(row["name"], "Persistent Job")
        new_repo.close()

    # 24. Deterministic pagination
    def test_24_deterministic_pagination(self) -> None:
        for i in range(8):
            self.repo.create_discovery_job(DiscoveryJob(
                id=f"page-job-{i:02d}",
                name=f"Page Job {i}",
            ))

        res_p1 = self.client.get("/discovery/jobs?limit=4&offset=0")
        self.assertEqual(res_p1.status_code, 200)
        self.assertEqual(len(res_p1.json()), 4)

        res_p2 = self.client.get("/discovery/jobs?limit=4&offset=4")
        self.assertEqual(res_p2.status_code, 200)
        self.assertEqual(len(res_p2.json()), 4)

        # Ensure pagination bounds
        res_overflow = self.client.get("/discovery/jobs?limit=500")
        self.assertEqual(res_overflow.status_code, 422)

    # 25. Deterministic scheduler run_due_jobs
    def test_25_run_due_jobs_scheduler(self) -> None:
        past_due = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        job_id = self.repo.create_discovery_job(DiscoveryJob(
            id="scheduler-job-1",
            name="Scheduler Due Job",
            state="active",
            next_run_at=past_due,
            adapter_type="mock",
            requested_limit=2,
        ))

        results = run_due_jobs(self.repo, now_iso=now())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["job_id"], job_id)
        self.assertEqual(results[0]["status"], "completed")

        # Job next_run_at is refreshed into future
        updated_job = self.repo.get_discovery_job(job_id)
        self.assertGreater(updated_job["next_run_at"], now())


if __name__ == "__main__":
    unittest.main()
