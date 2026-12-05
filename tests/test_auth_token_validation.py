from __future__ import annotations

import hmac
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from naturwell.api import app, set_repository
from naturwell.repository import Repository


class AuthTokenValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_r2_auth_test_")
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.repo = Repository(self.db_path)
        set_repository(self.repo)
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_01_unsigned_fake_admin_bearer_token_returns_401(self) -> None:
        for test_mode_val in ("true", "false"):
            with patch.dict(os.environ, {"TEST_MODE": test_mode_val}, clear=False):
                headers = {"Authorization": "Bearer fake-admin-token"}
                res_ops = self.client.get("/ops/db-check", headers=headers)
                self.assertEqual(res_ops.status_code, 401, f"Expected 401 in TEST_MODE={test_mode_val}")
                res_leads = self.client.get("/leads", headers=headers)
                self.assertEqual(res_leads.status_code, 401, f"Expected 401 in TEST_MODE={test_mode_val}")

    def test_02_test_mode_false_rejects_headerless_and_unverified_role_headers_with_401(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "false"}, clear=False):
            self.assertEqual(self.client.get("/ops/db-check").status_code, 401)
            self.assertEqual(self.client.get("/leads").status_code, 401)

            for spoof_headers in (
                {"X-Test-Role": "admin", "X-Test-Actor": "spoof-admin"},
                {"X-Actor-Role": "admin", "X-Actor-Name": "spoof-admin"},
                {"X-User-Role": "admin", "X-User": "spoof-admin"},
            ):
                self.assertEqual(
                    self.client.get("/ops/db-check", headers=spoof_headers).status_code,
                    401,
                    f"Expected 401 for unverified header {spoof_headers} when TEST_MODE=false",
                )
                self.assertEqual(
                    self.client.get("/leads", headers=spoof_headers).status_code,
                    401,
                    f"Expected 401 for unverified header {spoof_headers} when TEST_MODE=false",
                )

    def test_03_test_mode_true_never_auto_admins_headerless_requests(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "true"}, clear=False):
            # Completely headerless requests must NOT auto-admin
            self.assertEqual(self.client.get("/ops/db-check").status_code, 401)
            self.assertEqual(self.client.get("/leads").status_code, 401)

            # Actor name without explicit role must also be rejected
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"X-Test-Actor": "alice"}).status_code,
                401,
            )

            # Explicit test actor + role headers succeed in TEST_MODE=true
            ok_res = self.client.get(
                "/ops/db-check",
                headers={"X-Test-Actor": "test-admin", "X-Test-Role": "admin"},
            )
            self.assertEqual(ok_res.status_code, 200)

    def test_04_configured_api_keys_and_signed_tokens_verified_with_hmac_compare_digest(self) -> None:
        import naturwell.auth as auth_module

        env = {
            "TEST_MODE": "false",
            "NATURWELL_ADMIN_API_KEY": "adm_key_secret_9001",
            "NATURWELL_OPERATOR_API_KEY": "ops_key_secret_9002",
            "NATURWELL_REVIEWER_API_KEY": "rev_key_secret_9003",
            "NATURWELL_VIEWER_API_KEY": "view_key_secret_9004",
            "NATURWELL_AUTH_SIGNING_SECRET": "signing_secret_r2_test_key",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(
            auth_module.hmac, "compare_digest", wraps=hmac.compare_digest
        ) as compare_spy:
            # 1. Admin API key
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"Authorization": "Bearer adm_key_secret_9001"}).status_code,
                200,
            )
            self.assertGreater(compare_spy.call_count, 0)

            # 2. Operator API key: AUDIT_READ OK on /leads, SYSTEM_ADMIN forbidden on /ops/db-check
            self.assertEqual(
                self.client.get("/leads", headers={"Authorization": "Bearer ops_key_secret_9002"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"Authorization": "Bearer ops_key_secret_9002"}).status_code,
                403,
            )

            # 3. Reviewer API key: AUDIT_READ OK on /outreach/review-queue, DISCOVERY_RUN forbidden on /discovery/run
            self.assertEqual(
                self.client.get("/outreach/review-queue", headers={"Authorization": "Bearer rev_key_secret_9003"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/discovery/run",
                    json={"adapter_type": "mock", "limit": 1, "query": "test"},
                    headers={"Authorization": "Bearer rev_key_secret_9003"},
                ).status_code,
                403,
            )

            # 4. Viewer API key: AUDIT_READ OK on /audit-logs, LEAD_MANAGE forbidden on POST /leads
            self.assertEqual(
                self.client.get("/audit-logs", headers={"Authorization": "Bearer view_key_secret_9004"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    "/leads",
                    json={
                        "company_name": "Viewer Fail Clinic",
                        "website_url": "https://viewer-fail.de",
                        "contact_email": "info@viewer-fail.de",
                        "market": "DE",
                        "sector": "clinic",
                    },
                    headers={"Authorization": "Bearer view_key_secret_9004"},
                ).status_code,
                403,
            )

            # 5. X-API-Key header verified identically
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"X-API-Key": "adm_key_secret_9001"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"X-API-Key": "wrong-key"}).status_code,
                401,
            )

            # 6. Signed tokens via create_signed_token work for all 4 roles
            create_signed_token = getattr(auth_module, "create_signed_token")
            for role_name, allowed_path in (
                ("admin", "/ops/db-check"),
                ("operator", "/leads"),
                ("reviewer", "/outreach/review-queue"),
                ("viewer", "/audit-logs"),
            ):
                tok = create_signed_token(f"signed-{role_name}", role_name, env["NATURWELL_AUTH_SIGNING_SECRET"])
                res = self.client.get(allowed_path, headers={"Authorization": f"Bearer {tok}"})
                self.assertEqual(res.status_code, 200, f"Signed token failed for role {role_name}")

            # 7. Tampered signature or unknown bearer rejected with 401
            valid_tok = create_signed_token("signed-admin", "admin", env["NATURWELL_AUTH_SIGNING_SECRET"])
            tampered_tok = valid_tok[:-4] + ("AAAA" if not valid_tok.endswith("AAAA") else "BBBB")
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"Authorization": f"Bearer {tampered_tok}"}).status_code,
                401,
            )
            self.assertEqual(
                self.client.get("/ops/db-check", headers={"Authorization": "Bearer unknown-token"}).status_code,
                401,
            )


if __name__ == "__main__":
    unittest.main()
