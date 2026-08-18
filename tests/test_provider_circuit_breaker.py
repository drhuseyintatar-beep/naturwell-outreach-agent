from __future__ import annotations

import concurrent.futures
import time
import unittest

from naturwell.provider_gateway import CircuitBreaker, CircuitBreakerState, registry


class TestProviderCircuitBreaker(unittest.TestCase):
    """Deterministic verification of CircuitBreaker state transitions, cooldowns, and concurrency."""

    def setUp(self):
        registry.reset_all_circuits()

    def tearDown(self):
        registry.reset_all_circuits()

    def test_initial_state_is_closed(self):
        cb = CircuitBreaker("test:ai", threshold=3, cooldown_seconds=1.0)
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)
        can_exec, reason = cb.can_execute()
        self.assertTrue(can_exec)
        self.assertIsNone(reason)

    def test_trips_to_open_after_threshold_consecutive_failures(self):
        cb = CircuitBreaker("test:ai", threshold=3, cooldown_seconds=10.0)

        # 1st failure
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)
        self.assertEqual(cb.failure_count, 1)

        # 2nd failure
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)
        self.assertEqual(cb.failure_count, 2)

        # 3rd failure -> Trips to OPEN
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)
        self.assertEqual(cb.failure_count, 3)

        can_exec, reason = cb.can_execute()
        self.assertFalse(can_exec)
        self.assertIn("is OPEN", reason or "")

    def test_success_in_closed_resets_failure_count(self):
        cb = CircuitBreaker("test:ai", threshold=3, cooldown_seconds=10.0)
        cb.record_failure(error_code="PROVIDER_TIMEOUT")
        cb.record_failure(error_code="PROVIDER_TIMEOUT")
        self.assertEqual(cb.failure_count, 2)

        cb.record_success()
        self.assertEqual(cb.failure_count, 0)
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)

    def test_cooldown_transitions_to_half_open(self):
        cb = CircuitBreaker("test:ai", threshold=2, cooldown_seconds=0.1)
        cb.record_failure(error_code="PROVIDER_RATE_LIMITED")
        cb.record_failure(error_code="PROVIDER_RATE_LIMITED")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)

        # Before cooldown
        can_exec, _ = cb.can_execute()
        self.assertFalse(can_exec)

        # Wait for cooldown
        time.sleep(0.15)
        can_exec, reason = cb.can_execute()
        self.assertTrue(can_exec)
        self.assertEqual(cb.state, CircuitBreakerState.HALF_OPEN)

    def test_half_open_success_closes_circuit(self):
        cb = CircuitBreaker("test:ai", threshold=2, cooldown_seconds=0.05)
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)

        time.sleep(0.06)
        can_exec, _ = cb.can_execute()
        self.assertTrue(can_exec)
        self.assertEqual(cb.state, CircuitBreakerState.HALF_OPEN)

        cb.record_success()
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)
        self.assertEqual(cb.failure_count, 0)

    def test_half_open_failure_immediately_reopens_circuit(self):
        cb = CircuitBreaker("test:ai", threshold=2, cooldown_seconds=0.05)
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)

        time.sleep(0.06)
        can_exec, _ = cb.can_execute()
        self.assertTrue(can_exec)
        self.assertEqual(cb.state, CircuitBreakerState.HALF_OPEN)

        cb.record_failure(error_code="PROVIDER_TIMEOUT")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)

    def test_manual_reset(self):
        cb = CircuitBreaker("test:ai", threshold=2, cooldown_seconds=60.0)
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        cb.record_failure(error_code="PROVIDER_UNAVAILABLE")
        self.assertEqual(cb.state, CircuitBreakerState.OPEN)

        cb.reset()
        self.assertEqual(cb.state, CircuitBreakerState.CLOSED)
        self.assertEqual(cb.failure_count, 0)
        can_exec, _ = cb.can_execute()
        self.assertTrue(can_exec)

    def test_thread_safety_under_concurrent_failures(self):
        cb = CircuitBreaker("test:concurrent", threshold=10, cooldown_seconds=5.0)

        def report_failure():
            cb.record_failure(error_code="ERR")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(report_failure) for _ in range(50)]
            concurrent.futures.wait(futures)

        self.assertEqual(cb.state, CircuitBreakerState.OPEN)
        self.assertGreaterEqual(cb.failure_count, 10)


if __name__ == "__main__":
    unittest.main()
