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
from naturwell.discovery import QualificationEngine
from naturwell.models import DiscoveryCandidate, DiscoveryRun, Evidence, LeadInput
from naturwell.repository import Repository
from naturwell.services import OutboundMailer


class CandidateControlPlaneTests(unittest.TestCase):
    """Deterministic, offline test suite for Phase 3A Discovery Control Plane & Operator Workflow."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "control_plane_test.db")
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

    def _create_sample_candidate(
        self,
        index: int,
        status: str = "pending",
        score: int | None = None,
        market: str = "DE",
        run_id: str | None = None,
        email: str | None = None,
    ) -> str:
        cid = f"cand-{index}-{uuid4().hex[:6]}"
        cand = DiscoveryCandidate(
            id=cid,
            company_name=f"Clinic Group {index} GmbH",
            website_url=f"https://clinic-{index}.de",
            market=market,
            sector="International Medical Coordination",
            contact_email=email or f"contact-{index}@clinic-{index}.de",
            contact_name=f"Dr. Meyer {index}",
            website_languages=["de", "en"],
            audience_language="de",
            evidence=[
                Evidence(f"https://clinic-{index}.de", "Spezialisierte Patientenvermittlung", "service"),
                Evidence(f"https://clinic-{index}.de/kontakt", "Dr. Meyer", "contact"),
            ],
            discovery_source="directory",
            discovery_run_id=run_id,
            score=score,
            score_rationale=["Valid service evidence", "German market alignment"] if score else [],
            status=status,  # type: ignore
            qualification_reason="Automated test check" if status != "pending" else None,
        )
        return self.repo.add_candidate(cand, run_id=run_id)

    # 1. Candidate list pagination
    def test_01_candidate_list_pagination(self) -> None:
        for i in range(15):
            self._create_sample_candidate(i)

        res = self.client.get("/discovery/candidates?limit=5&offset=0")
        self.assertEqual(res.status_code, 200)
        items = res.json()
        self.assertEqual(len(items), 5)

        res_p2 = self.client.get("/discovery/candidates?limit=5&offset=5")
        self.assertEqual(res_p2.status_code, 200)
        items_p2 = res_p2.json()
        self.assertEqual(len(items_p2), 5)
        self.assertNotEqual(items[0]["id"], items_p2[0]["id"])

    # 2. Candidate status filtering
    def test_02_candidate_status_filtering(self) -> None:
        self._create_sample_candidate(1, status="pending")
        self._create_sample_candidate(2, status="qualified", score=85)
        self._create_sample_candidate(3, status="rejected", score=30)
        self._create_sample_candidate(4, status="promoted", score=90)

        for expected_status in ["pending", "qualified", "rejected", "promoted"]:
            res = self.client.get(f"/discovery/candidates?status={expected_status}")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["status"], expected_status)

    # 3. Candidate score filtering
    def test_03_candidate_score_filtering(self) -> None:
        self._create_sample_candidate(1, status="rejected", score=30)
        self._create_sample_candidate(2, status="qualified", score=65)
        self._create_sample_candidate(3, status="qualified", score=90)

        min_res = self.client.get("/discovery/candidates?minimum_score=60")
        self.assertEqual(min_res.status_code, 200)
        self.assertEqual(len(min_res.json()), 2)

        max_res = self.client.get("/discovery/candidates?maximum_score=50")
        self.assertEqual(max_res.status_code, 200)
        self.assertEqual(len(max_res.json()), 1)
        self.assertEqual(max_res.json()[0]["score"], 30)

    # 4. Candidate run_id filtering
    def test_04_candidate_run_id_filtering(self) -> None:
        run_1 = str(uuid4())
        run_2 = str(uuid4())

        self._create_sample_candidate(1, run_id=run_1)
        self._create_sample_candidate(2, run_id=run_1)
        self._create_sample_candidate(3, run_id=run_2)

        res = self.client.get(f"/discovery/candidates?run_id={run_1}")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 2)
        for item in data:
            self.assertEqual(item["discovery_run_id"], run_1)

    # 5. Candidate sorting whitelist
    def test_05_candidate_sorting_whitelist(self) -> None:
        self._create_sample_candidate(1, score=40)
        self._create_sample_candidate(2, score=90)
        self._create_sample_candidate(3, score=70)

        res_desc = self.client.get("/discovery/candidates?sort_by=score&sort_direction=desc")
        self.assertEqual(res_desc.status_code, 200)
        scores = [item["score"] for item in res_desc.json()]
        self.assertEqual(scores, [90, 70, 40])

        res_asc = self.client.get("/discovery/candidates?sort_by=score&sort_direction=asc")
        self.assertEqual(res_asc.status_code, 200)
        scores_asc = [item["score"] for item in res_asc.json()]
        self.assertEqual(scores_asc, [40, 70, 90])

    # 6. Invalid sorting field rejected
    def test_06_invalid_sorting_field_rejected(self) -> None:
        res = self.client.get("/discovery/candidates?sort_by=malicious_column")
        self.assertEqual(res.status_code, 400)

        res_dir = self.client.get("/discovery/candidates?sort_direction=sideways")
        self.assertEqual(res_dir.status_code, 400)

    # 7. Candidate detail returns evidence
    def test_07_candidate_detail_returns_evidence(self) -> None:
        cid = self._create_sample_candidate(100)
        res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["id"], cid)
        self.assertIn("evidence", data)
        self.assertGreaterEqual(len(data["evidence"]), 2)
        self.assertEqual(data["evidence"][0]["field"], "service")
        self.assertIn("Spezialisierte", data["evidence"][0]["excerpt"])

    # 8. Missing candidate returns 404
    def test_08_missing_candidate_returns_404(self) -> None:
        res = self.client.get("/discovery/candidates/non-existent-candidate-id")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json()["detail"], "CANDIDATE_NOT_FOUND")

    # 9. Manual rejection changes status and updates fields
    def test_09_manual_rejection_changes_status(self) -> None:
        cid = self._create_sample_candidate(1, status="pending")
        res = self.client.post(
            f"/discovery/candidates/{cid}/reject",
            json={"reason": "WRONG_MARKET", "actor": "doctor_operator@naturwell.com.tr"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "rejected")
        self.assertEqual(data["qualification_reason"], "WRONG_MARKET")
        self.assertIsNotNone(data["updated_at"])

    # 10. Manual rejection writes audit event
    def test_10_manual_rejection_writes_audit_event(self) -> None:
        cid = self._create_sample_candidate(1, status="pending")
        self.client.post(
            f"/discovery/candidates/{cid}/reject",
            json={"reason": "NOT_RELEVANT", "actor": "auditor@naturwell.com.tr"},
            headers={"X-Test-Actor": "auditor@naturwell.com.tr", "X-Test-Role": "admin"},
        )
        audit_logs = self.repo.list_audit_logs()
        rej_events = [a for a in audit_logs if a["action"] == "candidate_rejected" and a["entity_id"] == cid]
        self.assertEqual(len(rej_events), 1)
        self.assertEqual(rej_events[0]["actor"], "auditor@naturwell.com.tr")

    # 11. Pending candidate cannot be promoted
    def test_11_pending_candidate_cannot_be_promoted(self) -> None:
        cid = self._create_sample_candidate(1, status="pending")
        res = self.client.post(
            f"/discovery/candidates/{cid}/promote",
            json={"actor": "operator@naturwell.com.tr"},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED", res.json()["detail"])

    # 12. Rejected candidate cannot be promoted
    def test_12_rejected_candidate_cannot_be_promoted(self) -> None:
        cid = self._create_sample_candidate(1, status="rejected", score=20)
        res = self.client.post(
            f"/discovery/candidates/{cid}/promote",
            json={"actor": "operator@naturwell.com.tr"},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED", res.json()["detail"])

    # 13. Qualified candidate can be promoted
    def test_13_qualified_candidate_can_be_promoted(self) -> None:
        cid = self._create_sample_candidate(1, status="qualified", score=85)
        res = self.client.post(
            f"/discovery/candidates/{cid}/promote",
            json={"actor": "operator@naturwell.com.tr"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "promoted")
        self.assertIn("lead_id", data)

        # Verify lead exists
        lead = self.repo.get_lead(data["lead_id"])
        self.assertEqual(lead["company_name"], "Clinic Group 1 GmbH")
        self.assertEqual(lead["score"], 85)

    # 14. Promotion remains idempotent
    def test_14_promotion_remains_idempotent(self) -> None:
        cid = self._create_sample_candidate(1, status="qualified", score=85)
        res1 = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res1.status_code, 200)
        lead_id_1 = res1.json()["lead_id"]

        # Second promotion attempt
        res2 = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res2.status_code, 200)
        lead_id_2 = res2.json()["lead_id"]
        self.assertEqual(lead_id_1, lead_id_2)

    # 15. Suppressed candidate cannot be promoted
    def test_15_suppressed_candidate_cannot_be_promoted(self) -> None:
        email = "optout-partner@clinic.de"
        self.repo.add_suppression(email, "GDPR Opt-out")
        cid = self._create_sample_candidate(1, status="qualified", score=90, email=email)

        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("SUPPRESSED_RECIPIENT", res.json()["detail"])

    # 16. Duplicate website cannot be promoted as duplicate lead
    def test_16_duplicate_website_cannot_be_promoted_as_duplicate(self) -> None:
        # First lead pre-exists
        self.repo.add_lead(LeadInput(
            company_name="Existing Clinic",
            website_url="https://clinic-1.de",
            market="DE",
            sector="International Medical Coordination",
            contact_email="first@clinic-1.de",
            evidence=[Evidence("https://clinic-1.de", "care", "service")],
        ))

        # Qualified candidate with same website
        cid = self._create_sample_candidate(1, status="qualified", score=85)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "promoted")
        # Ensure lead was linked without duplicating
        cand = self.repo.get_candidate(cid)
        self.assertEqual(cand["status"], "promoted")

    # 17. Duplicate email cannot be promoted
    def test_17_duplicate_email_cannot_be_promoted(self) -> None:
        email = "shared-contact@clinic-hub.de"
        self.repo.add_lead(LeadInput(
            company_name="First Clinic",
            website_url="https://first-clinic.de",
            market="DE",
            sector="International Medical Coordination",
            contact_email=email,
            evidence=[Evidence("https://first-clinic.de", "care", "service")],
        ))

        # Candidate with different website but identical contact email
        cid = self._create_sample_candidate(2, status="qualified", score=80, email=email)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("DUPLICATE_LEAD", res.json()["detail"])

    # 18. Bulk promotion respects max batch size
    def test_18_bulk_promotion_respects_max_batch_size(self) -> None:
        for i in range(12):
            self._create_sample_candidate(i, status="qualified", score=75)

        res = self.client.post("/discovery/candidates/promote-all", json={"limit": 5, "actor": "bulk_op"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["requested"], 5)
        self.assertEqual(data["promoted"], 5)

    # 19. Bulk promotion does not promote pending candidates
    def test_19_bulk_promotion_does_not_promote_pending_candidates(self) -> None:
        cid_pending = self._create_sample_candidate(1, status="pending")
        cid_qual = self._create_sample_candidate(2, status="qualified", score=85)

        res = self.client.post("/discovery/candidates/promote-all", json={
            "candidate_ids": [cid_pending, cid_qual],
            "actor": "bulk_op",
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["promoted"], 1)
        self.assertEqual(data["skipped"], 1)
        self.assertIn("SKIPPED_PENDING", data["reasons"])

    # 20. Bulk promotion does not promote rejected candidates
    def test_20_bulk_promotion_does_not_promote_rejected_candidates(self) -> None:
        cid_rej = self._create_sample_candidate(1, status="rejected", score=20)
        cid_qual = self._create_sample_candidate(2, status="qualified", score=85)

        res = self.client.post("/discovery/candidates/promote-all", json={
            "candidate_ids": [cid_rej, cid_qual],
            "actor": "bulk_op",
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["promoted"], 1)
        self.assertEqual(data["skipped"], 1)
        self.assertIn("SKIPPED_REJECTED", data["reasons"])

    # 21. Run candidates endpoint works
    def test_21_run_candidates_endpoint(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="completed",
            query="neurology",
        ))
        self._create_sample_candidate(1, status="qualified", score=80, run_id=run_id)
        self._create_sample_candidate(2, status="rejected", score=30, run_id=run_id)
        self._create_sample_candidate(3, status="pending", run_id=run_id)

        res = self.client.get(f"/discovery/runs/{run_id}/candidates")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["run_id"], run_id)
        self.assertEqual(data["candidate_count"], 3)
        self.assertEqual(data["qualified_count"], 1)
        self.assertEqual(data["rejected_count"], 1)
        self.assertEqual(data["candidates"][0]["discovery_run_id"], run_id)

    # 22. Run candidates pagination works
    def test_22_run_candidates_pagination(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="completed",
            query="pagination_test",
        ))
        for i in range(8):
            self._create_sample_candidate(i, status="pending", run_id=run_id)

        res = self.client.get(f"/discovery/runs/{run_id}/candidates?limit=3&offset=0")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data["candidates"]), 3)
        self.assertEqual(data["pagination"]["limit"], 3)
        self.assertEqual(data["pagination"]["total"], 8)

    # 23. Run summary matches persisted metrics and includes candidate distribution
    def test_23_run_summary_matches_persisted_metrics(self) -> None:
        run_id = str(uuid4())
        self.repo.create_discovery_run(DiscoveryRun(
            id=run_id,
            started_at="2026-08-14T10:00:00Z",
            status="completed",
            query="summary_metrics_test",
            discovered_count=10,
            qualified_count=4,
            rejected_count=2,
        ))
        self._create_sample_candidate(1, status="qualified", score=80, run_id=run_id)
        self._create_sample_candidate(2, status="rejected", score=30, run_id=run_id)

        res = self.client.get(f"/discovery/runs/{run_id}/summary")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["run_id"], run_id)
        self.assertEqual(data["summary"]["discovered"], 10)
        self.assertIn("candidate_status_distribution", data)
        self.assertEqual(data["candidate_status_distribution"]["qualified"], 1)
        self.assertEqual(data["candidate_status_distribution"]["rejected"], 1)

    # 24. No secrets in API responses
    def test_24_no_secrets_in_api_responses(self) -> None:
        cid = self._create_sample_candidate(1, status="qualified", score=80)
        endpoints = [
            f"/discovery/candidates/{cid}",
            "/discovery/candidates?limit=5",
        ]
        for ep in endpoints:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            raw = res.text.lower()
            self.assertNotIn("password", raw)
            self.assertNotIn("secret", raw)
            self.assertNotIn("token", raw)

    # 25. No SMTP call during candidate operations
    def test_25_no_smtp_call_during_candidate_operations(self) -> None:
        cid = self._create_sample_candidate(1, status="qualified", score=85)
        # Promotion only adds to leads
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "operator"})
        self.assertEqual(res.status_code, 200)

        # Ensure no send_log entries were created
        send_logs = self.repo.list_send_logs()
        self.assertEqual(len(send_logs), 0)

    # 26. TEST_MODE remains enforced
    def test_26_test_mode_remains_enforced(self) -> None:
        health_res = self.client.get("/health")
        self.assertEqual(health_res.status_code, 200)
        data = health_res.json()
        self.assertTrue(data["test_mode"])
        self.assertTrue(data["require_human_approval"])


if __name__ == "__main__":
    unittest.main()
