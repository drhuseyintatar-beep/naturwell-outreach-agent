"""Role headers (X-Actor-Role etc.) must never authenticate a public request.

They are a local-development convenience for TEST_MODE only: a request through the
nginx proxy, from a non-loopback client, or in a production environment needs a real
API key or signed token, even when TEST_MODE is on (or left unset).
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from naturwell.api import app, set_repository
from naturwell.repository import Repository

ADMIN_HEADERS = {"X-Actor-Role": "admin", "X-Actor-Name": "attacker"}


class TestHeaderAuthScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_header_scope_")
        self.repo = Repository(os.path.join(self.test_dir, "test.db"))
        set_repository(self.repo)
        self.client = TestClient(app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_local_request_in_test_mode_still_accepts_role_headers(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "true", "ENVIRONMENT": "development"}):
            self.assertEqual(self.client.get("/leads", headers=ADMIN_HEADERS).status_code, 200)

    def test_proxied_request_is_refused_even_in_test_mode(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "true", "ENVIRONMENT": "development"}):
            for proxy_header in ({"X-Forwarded-For": "203.0.113.7"}, {"X-Real-IP": "203.0.113.7"}, {"Forwarded": "for=203.0.113.7"}):
                res = self.client.get("/ops/db-check", headers={**ADMIN_HEADERS, **proxy_header})
                self.assertEqual(res.status_code, 401, proxy_header)

    def test_production_environment_refuses_role_headers_even_with_test_mode_on(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "true", "ENVIRONMENT": "production"}):
            self.assertEqual(self.client.get("/leads", headers=ADMIN_HEADERS).status_code, 401)

    def test_unset_test_mode_in_production_refuses_role_headers(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "TEST_MODE"}
        env["ENVIRONMENT"] = "production"
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.client.get("/leads", headers=ADMIN_HEADERS).status_code, 401)

    def test_non_loopback_client_is_refused(self) -> None:
        remote = TestClient(app, raise_server_exceptions=False, client=("198.51.100.20", 50000))
        with patch.dict(os.environ, {"TEST_MODE": "true", "ENVIRONMENT": "development"}):
            self.assertEqual(remote.get("/leads", headers=ADMIN_HEADERS).status_code, 401)

    def test_api_key_still_works_through_proxy(self) -> None:
        with patch.dict(os.environ, {"TEST_MODE": "true", "ENVIRONMENT": "production", "API_KEY_ADMIN": "k" * 40}):
            res = self.client.get("/leads", headers={"X-API-Key": "k" * 40, "X-Forwarded-For": "203.0.113.7"})
            self.assertEqual(res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
