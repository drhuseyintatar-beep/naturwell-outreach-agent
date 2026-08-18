import gc
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
import threading

from fastapi.testclient import TestClient
import naturwell.api as api_module
from naturwell.api import app, set_repository
from naturwell.models import Evidence, LeadInput, OutreachCampaign, CampaignRecipient, EmailDraft, ExecutionIntent
from naturwell.repository import Repository
from naturwell.config import Settings
from naturwell.auth import Role


class TestExecutionIdempotency(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "test_exec_idemp.db")
        self.repo = Repository(self.db_path)
        self.orig_repo = api_module.repo
        set_repository(self.repo)

        # Setup standard rows
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Idemp Klinik",
                website_url="https://www.idemp-klinik.de",
                market="DE",
                sector="reha",
                contact_email="kontakt@idemp-klinik.de",
                evidence=[Evidence(source_url="http://1", excerpt="service", field="service")],
            )
        )
        self.camp = OutreachCampaign(
            id=str(uuid4()),
            name="Idemp Campaign",
            market="DE",
            language="de",
            status="running",
            execution_enabled=True,
            send_kill_switch=False,
        )
        self.repo.create_outreach_campaign(self.camp, [self.lead_id])
        recs = self.repo.list_campaign_recipients(self.camp.id)
        self.rec_id = recs[0]["id"]

        self.draft_id = str(uuid4())
        self.repo._write(
            """
            INSERT INTO email_drafts (
                id, campaign_id, recipient_id, lead_id, subject, body_text, language, status,
                validation_status, approved_by, approved_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (self.draft_id, self.camp.id, self.rec_id, self.lead_id, "Subject", "Body text", "de", "approved", "passed", "operator", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z", "2026-08-15T12:00:00Z")
        )

        self.admin_headers = {
            "X-Actor-Role": Role.ADMIN.value,
            "X-Actor-Id": "admin-1",
        }
        self.client = TestClient(app)

        api_module.settings = Settings(
            database_path=self.db_path,
            test_mode=True,
            require_human_approval=True,
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
        )

    def tearDown(self):
        set_repository(self.orig_repo)
        self.repo.close()
        gc.collect()
        try:
            self.temp.cleanup()
        except Exception:
            pass

    def test_simulation_idempotency(self):
        idem_key = "simulation-idem-123"

        # First simulate request
        resp1 = self.client.post(
            "/outreach/execution/simulate",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id, "idempotency_key": idem_key}
        )
        self.assertEqual(resp1.status_code, 200)
        data1 = resp1.json()
        self.assertEqual(data1["status"], "simulated")

        # Second simulate request with same key
        resp2 = self.client.post(
            "/outreach/execution/simulate",
            headers=self.admin_headers,
            json={"draft_id": self.draft_id, "idempotency_key": idem_key}
        )
        self.assertEqual(resp2.status_code, 200)
        data2 = resp2.json()

        # Must return the same intent ID
        self.assertEqual(data1["intent_id"], data2["intent_id"])

    def test_concurrent_idempotency_db_locks(self):
        # Verify get_or_create_execution_intent can run concurrently without crash
        intent_id = str(uuid4())
        intent = ExecutionIntent(
            id=intent_id,
            campaign_id=self.camp.id,
            recipient_id=self.rec_id,
            draft_id=self.draft_id,
            approval_id=None,
            created_at="2026-08-15T12:00:00Z",
            status="created",
            policy_version="v1",
            eligibility_snapshot={},
            simulation_only=True,
            provider="mock",
            idempotency_key="concurrent-key-789",
        )

        threads = []
        errors = []
        results = []

        def worker():
            local_repo = Repository(self.db_path)
            try:
                row, created = local_repo.get_or_create_execution_intent(intent)
                results.append((row["id"], created))
            except Exception as e:
                errors.append(e)
            finally:
                local_repo.close()

        for _ in range(5):
            t = threading.Thread(target=worker)
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Encountered DB errors: {errors}")
        self.assertEqual(len(results), 5)
        # Exactly one thread should create it, others should retrieve it
        creates = [res[1] for res in results]
        self.assertEqual(creates.count(True), 1)
        self.assertEqual(creates.count(False), 4)
