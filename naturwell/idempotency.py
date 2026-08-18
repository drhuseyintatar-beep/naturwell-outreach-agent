from __future__ import annotations

import hashlib
import json
from typing import Any
from fastapi import Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .logging import logger
from .repository import Repository


class IdempotencyEngine:
    """
    Manages idempotent execution of mutation endpoints using SQLite persistence.
    Ensures repeated requests with the same Idempotency-Key return cached responses
    without repeating side effects.
    """

    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    @staticmethod
    def compute_request_hash(payload: Any) -> str:
        """Compute SHA256 hash of payload representation."""
        if payload is None:
            return "empty"
        if isinstance(payload, bytes):
            return hashlib.sha256(payload).hexdigest()
        if isinstance(payload, str):
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        try:
            serialized = json.dumps(payload, sort_keys=True, default=str)
            return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        except Exception:
            return hashlib.sha256(str(payload).encode("utf-8")).hexdigest()

    def get_cached_response(self, idempotency_key: str, endpoint: str) -> dict[str, Any] | None:
        """Retrieve stored idempotent response if existing."""
        if not idempotency_key:
            return None
        row = self.repo.get_idempotency_record(idempotency_key)
        if not row:
            return None

        if row["endpoint"] != endpoint:
            # Key reused across different endpoints is invalid
            raise HTTPException(
                status_code=400,
                detail=f"IDEMPOTENCY_KEY_MISMATCH: Key '{idempotency_key}' was previously used for endpoint '{row['endpoint']}'",
            )

        try:
            body_obj = json.loads(row["response_body"])
        except Exception:
            body_obj = row["response_body"]

        return {
            "status_code": row["status_code"],
            "body": body_obj,
            "cached": True,
        }

    def store_response(
        self,
        idempotency_key: str,
        endpoint: str,
        request_hash: str,
        status_code: int,
        response_body: Any,
    ) -> None:
        """Persist response in idempotency store."""
        if not idempotency_key:
            return

        body_str = json.dumps(response_body, default=str) if not isinstance(response_body, str) else response_body
        self.repo.save_idempotency_record(
            key=idempotency_key,
            endpoint=endpoint,
            request_hash=request_hash,
            status_code=status_code,
            response_body=body_str,
        )
        logger.info(
            event="idempotency_record_saved",
            component="idempotency",
            action="cache_response",
            entity_type="idempotency_key",
            entity_id=idempotency_key,
            details={"endpoint": endpoint, "status_code": status_code},
        )
