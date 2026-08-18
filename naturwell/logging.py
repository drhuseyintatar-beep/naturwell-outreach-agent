from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

# Context variable for correlating request IDs across asynchronous tasks and thread contexts
_request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="system")

SENSITIVE_KEY_PATTERNS = [
    re.compile(r"password", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"api[_-]?key", re.IGNORECASE),
    re.compile(r"auth(orization)?", re.IGNORECASE),
    re.compile(r"token", re.IGNORECASE),
    re.compile(r"cookie", re.IGNORECASE),
    re.compile(r"credential", re.IGNORECASE),
]


def get_request_id() -> str:
    """Return the current context request ID, or 'system' if outside a request lifecycle."""
    return _request_id_ctx.get()


def set_request_id(request_id: str) -> None:
    """Set the current context request ID."""
    _request_id_ctx.set(request_id)


def generate_request_id() -> str:
    """Generate a random UUID4 string for request correlation."""
    return str(uuid4())


def redact_sensitive_data(data: Any) -> Any:
    """
    Recursively sanitize dictionaries, lists, and strings.
    Replaces sensitive credentials, tokens, and authorization headers with '[REDACTED]'.
    """
    if isinstance(data, dict):
        sanitized: dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            if any(p.search(key_str) for p in SENSITIVE_KEY_PATTERNS):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_sensitive_data(v)
        return sanitized
    elif isinstance(data, (list, tuple, set)):
        return [redact_sensitive_data(item) for item in data]
    elif isinstance(data, str):
        # Redact embedded bearer tokens or basic auth patterns if present
        if "Bearer " in data:
            data = re.sub(r"Bearer\s+[A-Za-z0-9\-\._~\+\/]+=*", "Bearer [REDACTED]", data)
        return data
    return data


class StructuredLogger:
    """
    Structured JSON Logger emitting machine-parseable log records
    with guaranteed request correlation and recursive secret redaction.
    """

    def __init__(self, name: str = "naturwell", max_memory_records: int = 1000):
        self.name = name
        self.logger = logging.getLogger(name)
        self.max_memory_records = max_memory_records
        self.memory_logs: list[dict[str, Any]] = []

    def log(
        self,
        level: str,
        event: str,
        component: str,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Format, redact, and emit a structured log record."""
        current_req = request_id or get_request_id()
        timestamp = datetime.now(timezone.utc).isoformat()

        safe_details = redact_sensitive_data(details or {})

        record: dict[str, Any] = {
            "timestamp": timestamp,
            "level": level.upper(),
            "event": event,
            "request_id": current_req,
            "component": component,
            "action": action,
            "entity_type": entity_type or "system",
            "entity_id": str(entity_id) if entity_id is not None else None,
            "details": safe_details,
        }

        # Maintain bounded in-memory ring buffer for tests/observability
        self.memory_logs.append(record)
        if len(self.memory_logs) > self.max_memory_records:
            self.memory_logs.pop(0)

        json_str = json.dumps(record, default=str)
        lvl_num = getattr(logging, level.upper(), logging.INFO)
        self.logger.log(lvl_num, json_str)
        return record

    def info(
        self,
        event: str,
        component: str,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.log("INFO", event, component, action, entity_type, entity_id, request_id, details)

    def warning(
        self,
        event: str,
        component: str,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.log("WARNING", event, component, action, entity_type, entity_id, request_id, details)

    def error(
        self,
        event: str,
        component: str,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.log("ERROR", event, component, action, entity_type, entity_id, request_id, details)

    def debug(
        self,
        event: str,
        component: str,
        action: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.log("DEBUG", event, component, action, entity_type, entity_id, request_id, details)

    def get_recent_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return a slice of the most recent structured logs."""
        return list(self.memory_logs[-limit:])

    def clear_memory_logs(self) -> None:
        """Clear memory buffer (useful between test cases)."""
        self.memory_logs.clear()


# Global logger instance
logger = StructuredLogger("naturwell.outreach")
