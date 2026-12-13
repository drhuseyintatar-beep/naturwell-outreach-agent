"""Helpers shared by the repository mixins."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# Every status value the codebase writes for a draft that did not pass the
# hallucination guard. Approval must reject all of them, not only "failed".
FAILED_VALIDATION_STATUSES = frozenset({"failed", "validation_failed", "error"})


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_next_run(schedule: str, from_time: datetime | str | None = None) -> str | None:
    """Deterministically calculate next run ISO timestamp based on schedule."""
    if schedule == "manual":
        return None

    if from_time is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(from_time, str):
        clean_ts = from_time.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(clean_ts)
        except Exception:
            dt = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    elif isinstance(from_time, datetime):
        dt = from_time
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.now(timezone.utc)

    if schedule == "daily":
        return (dt + timedelta(days=1)).isoformat()
    elif schedule == "weekly":
        return (dt + timedelta(days=7)).isoformat()
    return None
