from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Any, Callable
from fastapi import HTTPException, Request, status

from .logging import logger


class RateLimiter:
    """
    Thread-safe, sliding-window rate limiter supporting dedicated rate buckets
    (API, Discovery, AI generation, Simulation, Campaign batches).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # bucket_name -> key -> list of float timestamps
        self._events: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        self._rate_limit_events_count: int = 0

    @property
    def total_rate_limit_events(self) -> int:
        with self._lock:
            return self._rate_limit_events_count

    def check(self, bucket: str, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        """
        Evaluate if an event is allowed under sliding window limits.
        Returns: (is_allowed: bool, retry_after_seconds: int)
        """
        now = time.time()
        cutoff = now - window_seconds

        with self._lock:
            timestamps = self._events[bucket][key]
            # Prune events older than window
            valid_timestamps = [ts for ts in timestamps if ts > cutoff]
            self._events[bucket][key] = valid_timestamps

            if len(valid_timestamps) >= limit:
                # Calculate retry after
                oldest_event = valid_timestamps[0]
                retry_after = max(1, int(window_seconds - (now - oldest_event)))
                self._rate_limit_events_count += 1
                logger.warning(
                    event="rate_limit_exceeded",
                    component="rate_limiter",
                    action="reject_request",
                    entity_type="rate_bucket",
                    entity_id=f"{bucket}:{key}",
                    details={"bucket": bucket, "key": key, "limit": limit, "window_seconds": window_seconds, "retry_after": retry_after},
                )
                return False, retry_after

            # Record event
            valid_timestamps.append(now)
            return True, 0

    def reset(self) -> None:
        """Reset all rate limit tracking data (useful for test isolation)."""
        with self._lock:
            self._events.clear()
            self._rate_limit_events_count = 0


# Global in-process rate limiter
rate_limiter = RateLimiter()


def check_and_enforce_rate_limit(
    bucket: str,
    key: str,
    limit: int,
    window_seconds: int = 60,
) -> None:
    """Check rate limit for a specific bucket and key, raising HTTP 429 on breach."""
    allowed, retry_after = rate_limiter.check(bucket, key, limit, window_seconds)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"RATE_LIMIT_EXCEEDED: Bucket '{bucket}' limit of {limit} requests per {window_seconds}s exceeded.",
            headers={"Retry-After": str(retry_after)},
        )


def enforce_rate_limit(
    bucket: str,
    limit: int,
    window_seconds: int = 60,
    *,
    key: str | None = None,
    actor: str | None = None,
) -> None:
    """
    Immediately enforce rate limits for a specific bucket and actor/key.
    Raises TypeError if bucket/limit types are invalid or neither key nor actor is provided,
    preventing accidental no-op calls.
    """
    if not isinstance(bucket, str) or not bucket.strip():
        raise TypeError("enforce_rate_limit requires a non-empty string 'bucket'.")
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("enforce_rate_limit requires an integer 'limit'.")
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, int):
        raise TypeError("enforce_rate_limit requires an integer 'window_seconds'.")

    target_key = (key or actor or "").strip()
    if not target_key:
        raise TypeError(
            "enforce_rate_limit requires a non-empty 'actor' or 'key' keyword argument "
            "(use rate_limit_dependency(...) for FastAPI Depends)."
        )
    check_and_enforce_rate_limit(bucket, target_key, limit, window_seconds)


def rate_limit_dependency(
    bucket: str,
    limit: int,
    window_seconds: int = 60,
    key_func: Callable[[Request], str] | None = None,
) -> Callable[[Request], None]:
    """FastAPI dependency factory enforcing sliding-window rate limits per actor/client."""
    if not isinstance(bucket, str) or not bucket.strip():
        raise TypeError("rate_limit_dependency requires a non-empty string 'bucket'.")

    def dependency(request: Request) -> None:
        if key_func is not None:
            k = key_func(request)
        else:
            k = (
                request.headers.get("X-Actor-Name")
                or request.headers.get("X-User")
                or (request.client.host if request.client else "unknown")
            )
        check_and_enforce_rate_limit(bucket, k, limit, window_seconds)

    return dependency
