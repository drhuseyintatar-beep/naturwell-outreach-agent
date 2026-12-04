from __future__ import annotations

import unittest
from fastapi import HTTPException

from naturwell.rate_limiter import (
    RateLimiter,
    check_and_enforce_rate_limit,
    enforce_rate_limit,
    rate_limiter,
)


class RateLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.limiter = RateLimiter()
        rate_limiter.reset()

    def tearDown(self) -> None:
        rate_limiter.reset()

    def test_01_sliding_window_rate_limiting(self) -> None:
        bucket = "test_bucket"
        key = "user_1"
        limit = 3
        window = 60

        # First 3 requests are allowed
        for _ in range(limit):
            allowed, retry_after = self.limiter.check(bucket, key, limit, window)
            self.assertTrue(allowed)
            self.assertEqual(retry_after, 0)

        # 4th request within window is blocked with retry_after > 0
        allowed, retry_after = self.limiter.check(bucket, key, limit, window)
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)

    def test_02_bucket_isolation(self) -> None:
        key = "user_1"
        limit = 2
        window = 60

        # Exhaust bucket A
        self.limiter.check("bucket_a", key, limit, window)
        self.limiter.check("bucket_a", key, limit, window)
        allowed_a, _ = self.limiter.check("bucket_a", key, limit, window)
        self.assertFalse(allowed_a)

        # Bucket B remains unaffected
        allowed_b, _ = self.limiter.check("bucket_b", key, limit, window)
        self.assertTrue(allowed_b)

    def test_03_key_isolation(self) -> None:
        bucket = "api"
        limit = 2
        window = 60

        # Exhaust user A
        self.limiter.check(bucket, "user_a", limit, window)
        self.limiter.check(bucket, "user_a", limit, window)
        allowed_a, _ = self.limiter.check(bucket, "user_a", limit, window)
        self.assertFalse(allowed_a)

        # User B is allowed
        allowed_b, _ = self.limiter.check(bucket, "user_b", limit, window)
        self.assertTrue(allowed_b)

    def test_04_enforce_rate_limit_helper_raises_429(self) -> None:
        bucket = "strict_bucket"
        key = "actor_x"

        # Check and enforce directly
        check_and_enforce_rate_limit(bucket, key, limit=1, window_seconds=60)

        with self.assertRaises(HTTPException) as ctx:
            check_and_enforce_rate_limit(bucket, key, limit=1, window_seconds=60)

        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Retry-After", ctx.exception.headers)

    def test_05_rate_limiter_reset(self) -> None:
        bucket = "reset_bucket"
        key = "user_reset"
        limit = 1

        self.limiter.check(bucket, key, limit, 60)
        allowed_blocked, _ = self.limiter.check(bucket, key, limit, 60)
        self.assertFalse(allowed_blocked)

        self.limiter.reset()
        allowed_fresh, _ = self.limiter.check(bucket, key, limit, 60)
        self.assertTrue(allowed_fresh)

    def test_06_enforce_rate_limit_forbids_silent_noop_on_missing_actor_or_bad_args(self) -> None:
        with self.assertRaises(TypeError):
            enforce_rate_limit("ai_pilot_real", 10, 60)  # missing actor/key must not silently return callable

        with self.assertRaises(TypeError):
            enforce_rate_limit(object(), "ai_pilot_real", 10, 60)  # type: ignore[arg-type]

    def test_07_pilot_and_probe_endpoints_enforce_limit_plus_one_429_and_actor_isolation(self) -> None:
        import gc
        import tempfile
        from pathlib import Path
        from fastapi.testclient import TestClient
        import naturwell.api as api_module
        from naturwell.config import Settings
        from naturwell.provider_gateway import registry
        from naturwell.repository import Repository

        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db_path = str(Path(temp.name) / "rate_limit_api_test.db")
        repo = Repository(db_path)
        orig_repo = api_module.repo
        orig_settings = api_module.settings
        api_module.set_repository(repo)
        api_module.settings = Settings(
            database_path=db_path,
            external_provider_mode=True,
            search_provider_enabled=True,
            live_search_pilot_enabled=True,
            search_provider="mock",
        )
        registry.reset_all_circuits()
        client = TestClient(api_module.app)

        alice_headers = {"X-Actor-Role": "admin", "X-Actor-Name": "admin_alice"}
        bob_headers = {"X-Actor-Role": "admin", "X-Actor-Name": "admin_bob"}

        try:
            # 1. /ops/providers/mock/probe has limit=5 per 60s
            for _ in range(5):
                res = client.post("/ops/providers/mock/probe", json={"category": "ai"}, headers=alice_headers)
                self.assertEqual(res.status_code, 200)

            res_429 = client.post("/ops/providers/mock/probe", json={"category": "ai"}, headers=alice_headers)
            self.assertEqual(res_429.status_code, 429)

            # Different actor is unaffected
            res_bob = client.post("/ops/providers/mock/probe", json={"category": "ai"}, headers=bob_headers)
            self.assertEqual(res_bob.status_code, 200)

            # 2. /ops/search/pilot/real has limit=10 per 60s
            for i in range(10):
                res_s = client.post(
                    "/ops/search/pilot/real",
                    json={"query": f"reha bayern {i}", "market": "DE", "limit": 2},
                    headers=alice_headers,
                )
                self.assertEqual(res_s.status_code, 200)

            res_s_429 = client.post(
                "/ops/search/pilot/real",
                json={"query": "reha bayern overflow", "market": "DE", "limit": 2},
                headers=alice_headers,
            )
            self.assertEqual(res_s_429.status_code, 429)

            res_s_bob = client.post(
                "/ops/search/pilot/real",
                json={"query": "reha bayern bob", "market": "DE", "limit": 2},
                headers=bob_headers,
            )
            self.assertEqual(res_s_bob.status_code, 200)
        finally:
            api_module.set_repository(orig_repo)
            api_module.settings = orig_settings
            repo.close()
            gc.collect()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
