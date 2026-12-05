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
        setup_headers = {"X-Test-Actor": "test-admin", "X-Test-Role": "admin"}
        res_camp = self.client.post(
            "/outreach/campaigns",
            json={
                "name": "Auth Test Campaign",
                "market": "DE",
                "language": "de",
                "lead_ids": [self.lead_id],
            },
            headers=setup_headers,
        )
        self.assertEqual(res_camp.status_code, 201)
        self.campaign_id = res_camp.json()["id"]
        res_rec = self.client.get(f"/outreach/campaigns/{self.campaign_id}/recipients", headers=setup_headers)
        self.recipient_id = res_rec.json()[0]["id"]
        self.client.post(f"/outreach/campaigns/{self.campaign_id}/generate-drafts", headers=setup_headers)
        res_drafts = self.client.get(f"/outreach/campaigns/{self.campaign_id}/drafts", headers=setup_headers)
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

    # 4. Verified Bearer Token Role Extraction
    def test_04_bearer_token_role_extraction(self) -> None:
        from unittest.mock import patch

        token_env = {
            "NATURWELL_OPERATOR_API_KEY": "token-operator-123",
            "NATURWELL_REVIEWER_API_KEY": "token-reviewer-456",
        }
        with patch.dict(os.environ, token_env, clear=False):
            # Verified operator token fails approval
            res_op = self.client.post(
                f"/outreach/drafts/{self.draft_id}/approve",
                headers={"Authorization": "Bearer token-operator-123"},
            )
            self.assertEqual(res_op.status_code, 403)

            # Verified reviewer token succeeds approval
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

    # 6. Route-level RBAC Guardrail: Every non-public route MUST carry require_permission
    def test_06_all_non_public_routes_enforce_require_permission(self) -> None:
        import inspect
        from fastapi.routing import APIRoute, Mount

        public_allowlist = {
            ("GET", "/"),
            ("GET", "/control-center"),
            ("GET", "/openapi.json"),
            ("GET", "/docs"),
            ("GET", "/docs/oauth2-redirect"),
            ("GET", "/redoc"),
            ("GET", "/health"),
            ("GET", "/health/liveness"),
            ("GET", "/health/readiness"),
            ("GET", "/health/config"),
            ("GET", "/health/providers"),
            ("GET", "/metrics/summary"),
        }
        allowed_mounts = {"/static"}

        def extract_permissions(dependant) -> list[Permission]:
            found: list[Permission] = []
            if dependant.call is not None:
                closure = inspect.getclosurevars(dependant.call)
                perm = closure.nonlocals.get("perm_enum")
                if isinstance(perm, Permission):
                    found.append(perm)
            for sub in dependant.dependencies:
                found.extend(extract_permissions(sub))
            return found

        unprotected_routes: list[tuple[str, str]] = []
        unexpected_mounts: list[str] = []

        for route in app.routes:
            if isinstance(route, Mount):
                if route.path not in allowed_mounts:
                    unexpected_mounts.append(route.path)
                continue
            if isinstance(route, APIRoute):
                perms = extract_permissions(route.dependant)
                for method in sorted(m for m in route.methods if m not in {"HEAD", "OPTIONS"}):
                    if (method, route.path) in public_allowlist:
                        continue
                    if not perms:
                        unprotected_routes.append((method, route.path))

        self.assertEqual(unexpected_mounts, [], f"Unexpected unauthenticated mounts: {unexpected_mounts}")
        self.assertEqual(
            unprotected_routes,
            [],
            f"Routes missing require_permission dependency: {unprotected_routes}",
        )

    # 7. Kill-switch and execution_enabled modifications require SYSTEM_ADMIN
    def test_07_campaign_kill_switch_and_execution_flags_require_system_admin(self) -> None:
        op_headers = {"X-Actor-Role": "operator", "X-Actor-Name": "op_user"}
        rev_headers = {"X-Actor-Role": "reviewer", "X-Actor-Name": "rev_user"}
        admin_headers = {"X-Actor-Role": "admin", "X-Actor-Name": "admin_user"}

        # Operator can update benign metadata
        ok_meta = self.client.patch(
            f"/outreach/campaigns/{self.campaign_id}",
            json={"name": "Operator Renamed Campaign"},
            headers=op_headers,
        )
        self.assertEqual(ok_meta.status_code, 200)

        # Reviewer cannot manage campaign metadata
        rev_meta = self.client.patch(
            f"/outreach/campaigns/{self.campaign_id}",
            json={"name": "Reviewer Renamed Campaign"},
            headers=rev_headers,
        )
        self.assertEqual(rev_meta.status_code, 403)

        # Operator and Reviewer CANNOT toggle execution_enabled or send_kill_switch via PATCH
        for hdrs in (op_headers, rev_headers):
            res_kill = self.client.patch(
                f"/outreach/campaigns/{self.campaign_id}",
                json={"execution_enabled": True, "send_kill_switch": False},
                headers=hdrs,
            )
            self.assertEqual(res_kill.status_code, 403)

        # Operator CANNOT create a campaign with execution_enabled=True or send_kill_switch=False
        res_create_bypass = self.client.post(
            "/outreach/campaigns",
            json={
                "name": "Bypass Kill Switch Camp",
                "market": "DE",
                "language": "de",
                "execution_enabled": True,
                "send_kill_switch": False,
            },
            headers=op_headers,
        )
        self.assertEqual(res_create_bypass.status_code, 403)

        # Admin CAN update execution_enabled and send_kill_switch
        res_admin = self.client.patch(
            f"/outreach/campaigns/{self.campaign_id}",
            json={"execution_enabled": True, "send_kill_switch": False},
            headers=admin_headers,
        )
        self.assertEqual(res_admin.status_code, 200)
        self.assertTrue(res_admin.json()["execution_enabled"])
        self.assertFalse(res_admin.json()["send_kill_switch"])

    # 8. Sensitive status transitions, SMTP, suppressions delete, and legacy draft approve enforce RBAC
    def test_08_sensitive_status_and_admin_endpoints_enforce_rbac(self) -> None:
        op_headers = {"X-Actor-Role": "operator", "X-Actor-Name": "op_user"}
        rev_headers = {"X-Actor-Role": "reviewer", "X-Actor-Name": "rev_user"}
        admin_headers = {"X-Actor-Role": "admin", "X-Actor-Name": "admin_user"}

        # Operator can submit campaign to review, but cannot approve or start running
        r_rev = self.client.post(
            f"/outreach/campaigns/{self.campaign_id}/status",
            json={"status": "review", "actor": "op_user"},
            headers=op_headers,
        )
        self.assertEqual(r_rev.status_code, 200)

        r_app_op = self.client.post(
            f"/outreach/campaigns/{self.campaign_id}/status",
            json={"status": "approved", "actor": "op_user"},
            headers=op_headers,
        )
        self.assertEqual(r_app_op.status_code, 403)

        # Admin approves, then operator cannot transition approved -> running
        r_app_admin = self.client.post(
            f"/outreach/campaigns/{self.campaign_id}/status",
            json={"status": "approved", "actor": "admin_user"},
            headers=admin_headers,
        )
        self.assertEqual(r_app_admin.status_code, 200)

        r_run_op = self.client.post(
            f"/outreach/campaigns/{self.campaign_id}/status",
            json={"status": "running", "actor": "op_user"},
            headers=op_headers,
        )
        self.assertEqual(r_run_op.status_code, 403)

        # Suppressions delete & SMTP endpoints require SYSTEM_ADMIN
        self.repo.add_suppression("optout@example.de", "opt_out")
        for hdrs in (op_headers, rev_headers):
            self.assertEqual(self.client.delete("/suppressions/optout@example.de", headers=hdrs).status_code, 403)
            self.assertEqual(self.client.post("/smtp/verify", headers=hdrs).status_code, 403)
            self.assertEqual(self.client.post("/smtp/send-internal-test", headers=hdrs).status_code, 403)
            self.assertEqual(self.client.post("/discovery/jobs/recover", headers=hdrs).status_code, 403)

        # Legacy draft approve forbids operator
        leg_camp = self.repo.add_campaign("Legacy Camp", "DE")
        leg_draft = self.repo.create_draft(self.lead_id, leg_camp, "de", ["Sub"], "Body", [])
        self.assertEqual(
            self.client.post(f"/drafts/{leg_draft}/approve", json={"actor": "op_user"}, headers=op_headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/drafts/{leg_draft}/send", headers=op_headers).status_code,
            403,
        )


if __name__ == "__main__":
    unittest.main()
