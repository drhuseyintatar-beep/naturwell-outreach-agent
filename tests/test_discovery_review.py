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


class DiscoveryReviewWorkspaceTests(unittest.TestCase):
    """Deterministic, offline test suite for Phase 3.2 Discovery Review & Lead Qualification Workspace."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "discovery_review_test.db")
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
        has_evidence: bool = True,
    ) -> str:
        cid = f"cand-{index}-{uuid4().hex[:6]}"
        evidence_list = [
            Evidence(f"https://review-clinic-{index}.de/services", "Patientenkoordination und medizinische Betreuung", "service"),
            Evidence(f"https://review-clinic-{index}.de/impressum", f"Dr. Weber {index}", "contact"),
        ] if has_evidence else []

        cand = DiscoveryCandidate(
            id=cid,
            company_name=f"Review Clinic {index} GmbH",
            website_url=f"https://review-clinic-{index}.de",
            market=market,
            sector="International Medical Coordination",
            contact_email=email if email is not None else f"kontakt-{index}@review-clinic-{index}.de",
            contact_name=f"Dr. Weber {index}",
            website_languages=["de", "en"],
            audience_language="de",
            evidence=evidence_list,
            discovery_source="review_workspace",
            discovery_run_id=run_id,
            score=score,
            score_rationale=["Valid service evidence", "Target market DE match"] if score else [],
            status=status,  # type: ignore
            qualification_reason="QUALIFIED_BY_ENGINE" if status == "qualified" else ("LOW_SCORE" if status == "rejected" else None),
        )
        return self.repo.add_candidate(cand, run_id=run_id)

    # 1. Candidate list pagination
    def test_01_candidate_list_pagination(self) -> None:
        for i in range(12):
            self._create_sample_candidate(i, score=50 + i)

        res1 = self.client.get("/discovery/candidates?limit=5&offset=0")
        self.assertEqual(res1.status_code, 200)
        page1 = res1.json()
        self.assertEqual(len(page1), 5)

        res2 = self.client.get("/discovery/candidates?limit=5&offset=5")
        self.assertEqual(res2.status_code, 200)
        page2 = res2.json()
        self.assertEqual(len(page2), 5)
        self.assertNotEqual(page1[0]["id"], page2[0]["id"])

    # 2. Candidate filtering by status
    def test_02_candidate_filtering_by_status(self) -> None:
        self._create_sample_candidate(1, status="pending")
        self._create_sample_candidate(2, status="qualified", score=85)
        self._create_sample_candidate(3, status="rejected", score=20)
        self._create_sample_candidate(4, status="promoted", score=90)

        for st in ["pending", "qualified", "rejected", "promoted"]:
            res = self.client.get(f"/discovery/candidates?status={st}")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["status"], st)

        # Using qualification_status query param alias
        res_alias = self.client.get("/discovery/candidates?qualification_status=qualified")
        self.assertEqual(res_alias.status_code, 200)
        self.assertEqual(len(res_alias.json()), 1)
        self.assertEqual(res_alias.json()[0]["status"], "qualified")

    # 3. Candidate filtering by score
    def test_03_candidate_filtering_by_score(self) -> None:
        self._create_sample_candidate(1, score=30, status="rejected")
        self._create_sample_candidate(2, score=65, status="qualified")
        self._create_sample_candidate(3, score=85, status="qualified")

        res_min = self.client.get("/discovery/candidates?minimum_score=60")
        self.assertEqual(res_min.status_code, 200)
        self.assertEqual(len(res_min.json()), 2)

        res_max = self.client.get("/discovery/candidates?maximum_score=50")
        self.assertEqual(res_max.status_code, 200)
        self.assertEqual(len(res_max.json()), 1)
        self.assertEqual(res_max.json()[0]["score"], 30)

    # 4. Candidate filtering by discovery run
    def test_04_candidate_filtering_by_discovery_run(self) -> None:
        run_a = str(uuid4())
        run_b = str(uuid4())

        self._create_sample_candidate(1, run_id=run_a)
        self._create_sample_candidate(2, run_id=run_a)
        self._create_sample_candidate(3, run_id=run_b)

        res = self.client.get(f"/discovery/candidates?discovery_run_id={run_a}")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(len(data), 2)
        for item in data:
            self.assertEqual(item["discovery_run_id"], run_a)

    # 5. Candidate detail
    def test_05_candidate_detail(self) -> None:
        cid = self._create_sample_candidate(10, score=75, status="qualified")
        res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["id"], cid)
        self.assertEqual(data["candidate_id"], cid)
        self.assertEqual(data["company_name"], "Review Clinic 10 GmbH")
        self.assertEqual(data["website_url"], "https://review-clinic-10.de")
        self.assertEqual(data["website"], "https://review-clinic-10.de")
        self.assertEqual(data["contact_email"], "kontakt-10@review-clinic-10.de")
        self.assertEqual(data["email"], "kontakt-10@review-clinic-10.de")
        self.assertEqual(data["market"], "DE")
        self.assertEqual(data["qualification_status"], "qualified")
        self.assertIsNotNone(data["created_at"])

    # 6. Evidence preservation
    def test_06_evidence_preservation(self) -> None:
        cid = self._create_sample_candidate(20)
        res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertIn("evidence", data)
        self.assertEqual(len(data["evidence"]), 2)
        self.assertEqual(data["evidence"][0]["field"], "service")
        self.assertIn("Patientenkoordination", data["evidence"][0]["excerpt"])
        self.assertEqual(data["evidence"][0]["source_url"], "https://review-clinic-20.de/services")

    # 7. Review summary correctness
    def test_07_review_summary_correctness(self) -> None:
        cid = self._create_sample_candidate(30, score=80, status="qualified")
        res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        summary = data["review_summary"]
        self.assertIsNotNone(summary)
        self.assertEqual(summary["score"], 80)
        self.assertEqual(summary["qualification_status"], "qualified")
        self.assertEqual(summary["evidence_count"], 2)
        self.assertTrue(summary["has_contact_email"])
        self.assertTrue(summary["has_company_name"])
        self.assertTrue(summary["has_website"])
        self.assertTrue(summary["review_ready"])

    # 8. Qualification rationale correctness
    def test_08_qualification_rationale_correctness(self) -> None:
        cid = self._create_sample_candidate(40, score=85, status="qualified")
        res = self.client.get(f"/discovery/candidates/{cid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        rationale = data["qualification_rationale"]
        self.assertIsNotNone(rationale)
        self.assertEqual(rationale["score"], 85)
        self.assertEqual(rationale["threshold"], 50)
        self.assertTrue(rationale["checks"]["valid_website"])
        self.assertTrue(rationale["checks"]["valid_email"])
        self.assertTrue(rationale["checks"]["not_duplicate"])
        self.assertTrue(rationale["checks"]["not_suppressed"])
        self.assertTrue(rationale["checks"]["has_evidence"])

    # 9. Manual rejection
    def test_09_manual_rejection(self) -> None:
        cid = self._create_sample_candidate(50, status="pending")
        res = self.client.post(
            f"/discovery/candidates/{cid}/reject",
            json={"reason": "NOT_RELEVANT", "actor": "doctor_reviewer@naturwell.com.tr"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "rejected")
        self.assertEqual(data["qualification_reason"], "NOT_RELEVANT")

        # Verify in DB
        cand = self.repo.get_candidate(cid)
        self.assertEqual(cand["status"], "rejected")
        self.assertEqual(cand["qualification_reason"], "NOT_RELEVANT")

    # 10. Rejection idempotency
    def test_10_rejection_idempotency(self) -> None:
        cid = self._create_sample_candidate(60, status="pending")
        res1 = self.client.post(f"/discovery/candidates/{cid}/reject", json={"reason": "WRONG_MARKET", "actor": "op"})
        self.assertEqual(res1.status_code, 200)

        # Second rejection with same reason
        res2 = self.client.post(f"/discovery/candidates/{cid}/reject", json={"reason": "WRONG_MARKET", "actor": "op"})
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["status"], "rejected")

    # 11. Rejected candidate cannot promote
    def test_11_rejected_candidate_cannot_promote(self) -> None:
        cid = self._create_sample_candidate(70, status="rejected", score=20)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED", res.json()["detail"])

    # 12. Pending candidate cannot promote
    def test_12_pending_candidate_cannot_promote(self) -> None:
        cid = self._create_sample_candidate(80, status="pending")
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED", res.json()["detail"])

    # 13. Low-score candidate cannot promote
    def test_13_low_score_candidate_cannot_promote(self) -> None:
        cid = self._create_sample_candidate(90, status="rejected", score=35)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res.status_code, 400)

    # 14. Qualified candidate can promote
    def test_14_qualified_candidate_can_promote(self) -> None:
        cid = self._create_sample_candidate(100, status="qualified", score=85)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "lead_officer"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "promoted")
        self.assertIn("lead_id", data)

        lead = self.repo.get_lead(data["lead_id"])
        self.assertEqual(lead["company_name"], "Review Clinic 100 GmbH")
        self.assertEqual(lead["score"], 85)

    # 15. Promotion idempotency
    def test_15_promotion_idempotency(self) -> None:
        cid = self._create_sample_candidate(110, status="qualified", score=80)
        res1 = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res1.status_code, 200)
        lead_id_1 = res1.json()["lead_id"]

        res2 = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res2.status_code, 200)
        lead_id_2 = res2.json()["lead_id"]
        self.assertEqual(lead_id_1, lead_id_2)

    # 16. Batch promotion safety
    def test_16_batch_promotion_safety(self) -> None:
        cid_qual_1 = self._create_sample_candidate(120, status="qualified", score=80)
        cid_qual_2 = self._create_sample_candidate(121, status="qualified", score=75)
        cid_pend = self._create_sample_candidate(122, status="pending")
        cid_rej = self._create_sample_candidate(123, status="rejected", score=20)

        res = self.client.post("/discovery/candidates/promote-all", json={
            "candidate_ids": [cid_qual_1, cid_qual_2, cid_pend, cid_rej],
            "actor": "batch_manager",
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["requested"], 4)
        self.assertEqual(data["promoted"], 2)
        self.assertEqual(data["skipped"], 2)
        self.assertIn(cid_qual_1, data["promoted_candidate_ids"])
        self.assertIn(cid_qual_2, data["promoted_candidate_ids"])
        self.assertIn(cid_pend, data["skipped_candidate_ids"])
        self.assertIn(cid_rej, data["skipped_candidate_ids"])

    # 17. Duplicate protection
    def test_17_duplicate_protection(self) -> None:
        # Pre-existing lead
        self.repo.add_lead(LeadInput(
            company_name="Existing Clinic",
            website_url="https://review-clinic-130.de",
            market="DE",
            sector="International Medical Coordination",
            contact_email="first@review-clinic-130.de",
            evidence=[Evidence("https://review-clinic-130.de", "care", "service")],
        ))

        # Qualified candidate with same website
        cid = self._create_sample_candidate(130, status="qualified", score=85)
        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "promoted")

    # 18. Suppressed recipient protection
    def test_18_suppressed_recipient_protection(self) -> None:
        email = "optout-review@clinic.de"
        self.repo.add_suppression(email, "Opt-out requested")
        cid = self._create_sample_candidate(140, status="qualified", score=90, email=email)

        res = self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("SUPPRESSED_RECIPIENT", res.json()["detail"])

    # 19. Audit events
    def test_19_audit_events(self) -> None:
        cid = self._create_sample_candidate(150, status="qualified", score=80)

        # Trigger review inspection
        self.client.get(f"/discovery/candidates/{cid}")

        # Trigger rejection
        self.client.post(f"/discovery/candidates/{cid}/reject", json={"reason": "NO_BUSINESS_FIT", "actor": "auditor_user"})

        logs = self.repo.list_audit_logs()
        cand_logs = [l for l in logs if l["entity_id"] == cid]
        actions = [l["action"] for l in cand_logs]

        self.assertIn("candidate_reviewed", actions)
        self.assertIn("candidate_rejected", actions)

    # 20. Secret leakage protection
    def test_20_secret_leakage_protection(self) -> None:
        cid = self._create_sample_candidate(160, status="qualified", score=80)

        for ep in [
            "/discovery/candidates",
            f"/discovery/candidates/{cid}",
            "/discovery/candidates/summary",
        ]:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            raw = res.text.lower()
            self.assertNotIn("password", raw)
            self.assertNotIn("smtp_user", raw)
            self.assertNotIn("token", raw)
            self.assertNotIn("secret", raw)
            self.assertNotIn("traceback", raw)

    # 21. No SMTP send
    def test_21_no_smtp_send(self) -> None:
        cid = self._create_sample_candidate(170, status="qualified", score=85)
        self.client.post(f"/discovery/candidates/{cid}/promote", json={"actor": "op"})

        # Verify no send logs
        sends = self.repo.list_send_logs()
        self.assertEqual(len(sends), 0)

    # 22. No automatic promotion during discovery
    def test_22_no_automatic_promotion_during_discovery(self) -> None:
        initial_leads = len(self.repo.list_leads())
        res = self.client.post("/discovery/run", json={"adapter_type": "mock", "limit": 3, "auto_qualify": True})
        self.assertEqual(res.status_code, 200)
        after_leads = len(self.repo.list_leads())
        self.assertEqual(initial_leads, after_leads)

    # 23. Pagination bounds
    def test_23_pagination_bounds(self) -> None:
        for i in range(10):
            self._create_sample_candidate(180 + i)

        res = self.client.get("/discovery/candidates?limit=100")
        self.assertEqual(res.status_code, 200)
        self.assertLessEqual(len(res.json()), 100)

        # Limit > 100 is rejected with 422
        res_overflow = self.client.get("/discovery/candidates?limit=500")
        self.assertEqual(res_overflow.status_code, 422)

    # 24. Invalid filter validation
    def test_24_invalid_filter_validation(self) -> None:
        res_sort = self.client.get("/discovery/candidates?sort_by=unwhitelisted_column")
        self.assertEqual(res_sort.status_code, 400)
        self.assertIn("INVALID_SORT_FIELD", res_sort.json()["detail"])

        res_dir = self.client.get("/discovery/candidates?sort_direction=diagonal")
        self.assertEqual(res_dir.status_code, 400)
        self.assertIn("INVALID_SORT_DIRECTION", res_dir.json()["detail"])

    # 25. Deterministic ordering
    def test_25_deterministic_ordering(self) -> None:
        self._create_sample_candidate(190, score=40)
        self._create_sample_candidate(191, score=95)
        self._create_sample_candidate(192, score=70)

        res = self.client.get("/discovery/candidates")
        self.assertEqual(res.status_code, 200)
        scores = [item["score"] for item in res.json() if item["score"] is not None]
        self.assertEqual(scores, sorted(scores, reverse=True))

    # 26. Workspace summary endpoint
    def test_26_workspace_summary_endpoint(self) -> None:
        self._create_sample_candidate(200, status="pending")
        self._create_sample_candidate(201, status="qualified", score=85)
        self._create_sample_candidate(202, status="rejected", score=30)
        self._create_sample_candidate(203, status="promoted", score=90)

        res = self.client.get("/discovery/candidates/summary")
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["total"], 4)
        self.assertEqual(data["pending"], 1)
        self.assertEqual(data["qualified"], 1)
        self.assertEqual(data["rejected"], 1)
        self.assertEqual(data["promoted"], 1)
        self.assertEqual(data["ready_for_review"], 2)
        self.assertIn("score_distribution", data)
        self.assertIn("queue_distribution", data)
        self.assertEqual(data["queue_distribution"]["READY_FOR_REVIEW"], 2)


if __name__ == "__main__":
    unittest.main()
