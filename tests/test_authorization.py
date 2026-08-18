from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from naturwell.api import app, set_repository
from naturwell.auth import AuthorizationService, Permission, Role
from naturwell.models import LeadInput, OutreachCampaign
from naturwell.repository import Repository


class AuthorizationRBACTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_auth_test_")
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.repo = Repository(self.db_path)
        set_repository(self.repo)
        self.client = TestClient(app, raise_server_exceptions=False)

        # Create sample lead, campaign, recipient, draft
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Auth Test Clinic",
                website_url="https://authtest-clinic.de",
                contact_email="contact@authtest-clinic.de",
                market="DE",
                sector="clinic",
            )
        )
        res_camp = self.client.post("/outreach/campaigns", json={
            "name": "Auth Test Campaign",
            "market": "DE",
            "language": "de",
            "lead_ids": [self.lead_id],
        })
        self.assertEqual(res_camp.status_code, 201)
        self.campaign_id = res_camp.json()["id"]
        res_rec = self.client.get(f"/outreach/campaigns/{self.campaign_id}/recipients")
        self.recipient_id = res_rec.json()[0]["id"]
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts")
        res_drafts = self.client.get(f"/outreach/campaigns/{self.campaign_id}/drafts")
        self.draft_id = res_drafts.json()[0]["id"]

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # 1. Role Permission Mapping Correctness
    def test_01_role_permission_mapping(self) -> None:
        # Operator has edit & discovery, but NOT draft_approve
        self.assertTrue(AuthorizationService.can(Role.OPERATOR, Permission.DRAFT_EDIT))
        self.assertTrue(AuthorizationService.can(Role.OPERATOR, Permission.DISCOVERY_RUN))
        self.assertFalse(AuthorizationService.can(Role.OPERATOR, Permission.DRAFT_APPROVE))

        # Reviewer has draft_approve, draft_edit, but NOT discovery_run
        self.assertTrue(AuthorizationService.can(Role.REVIEWER, Permission.DRAFT_APPROVE))
        self.assertTrue(AuthorizationService.can(Role.REVIEWER, Permission.DRAFT_EDIT))
        self.assertFalse(AuthorizationService.can(Role.REVIEWER, Permission.DISCOVERY_RUN))

        # Admin has all permissions
        self.assertTrue(AuthorizationService.can(Role.ADMIN, Permission.DRAFT_APPROVE))
        self.assertTrue(AuthorizationService.can(Role.ADMIN, Permission.DISCOVERY_RUN))
        self.assertTrue(AuthorizationService.can(Role.ADMIN, Permission.SYSTEM_ADMIN))

    # 2. Operator Role Forbidden on Draft Approval
    def test_02_operator_forbidden_on_draft_approval(self) -> None:
        res = self.client.post(
            f"/outreach/drafts/{self.draft_id}/approve",
            headers={"X-User-Role": "operator", "X-Actor-Name": "operator_bob"},
        )
        self.assertEqual(res.status_code, 403)
        self.assertIn("FORBIDDEN", res.json()["detail"])

    # 3. Reviewer Role Permitted on Draft Approval
    def test_03_reviewer_permitted_on_draft_approval(self) -> None:
        res = self.client.post(
            f"/outreach/drafts/{self.draft_id}/approve",
            headers={"X-User-Role": "reviewer", "X-Actor-Name": "reviewer_alice"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "approved")

    # 4. Bearer Token Role Extraction
    def test_04_bearer_token_role_extraction(self) -> None:
        # Bearer token containing 'operator' fails approval
        res_op = self.client.post(
            f"/outreach/drafts/{self.draft_id}/approve",
            headers={"Authorization": "Bearer token-operator-123"},
        )
        self.assertEqual(res_op.status_code, 403)

        # Bearer token containing 'reviewer' succeeds approval
        res_rev = self.client.post(
            f"/outreach/drafts/{self.draft_id}/approve",
            headers={"Authorization": "Bearer token-reviewer-456"},
        )
        self.assertEqual(res_rev.status_code, 200)

    # 5. Admin Role Accesses Ops Endpoints
    def test_05_admin_access_ops(self) -> None:
        res = self.client.get(
            "/health/config",
            headers={"X-User-Role": "admin", "X-Actor-Name": "admin_root"},
        )
        self.assertEqual(res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
