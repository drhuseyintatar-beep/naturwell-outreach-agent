from __future__ import annotations

import unittest
from fastapi import HTTPException

from naturwell.rate_limiter import RateLimiter, check_and_enforce_rate_limit


class RateLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.limiter = RateLimiter()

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


if __name__ == "__main__":
    unittest.main()
