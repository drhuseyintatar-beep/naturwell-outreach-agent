"""Send attempt log.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import sqlite3
from typing import Any
from uuid import uuid4

from .common import now


class SendLogMixin:

    # --- Send Log ---
    def log_send(
        self,
        draft_id: str | None,
        lead_id: str | None,
        recipient: str,
        mode: str,
        status: str,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        result = {
            "id": str(uuid4()),
            "draft_id": draft_id,
            "lead_id": lead_id,
            "recipient": recipient,
            "mode": mode,
            "status": status,
            "error_code": error_code,
            "created_at": now(),
        }
        self._write(
            "INSERT INTO send_log VALUES (:id, :draft_id, :lead_id, :recipient, :mode, :status, :error_code, :created_at)",
            result,
        )
        self.audit(
            "send_attempt",
            "draft" if draft_id else "smtp-test",
            draft_id or "smtp-test",
            actor=None,
            recipient=recipient,
            mode=mode,
            status=status,
            error_code=error_code,
        )
        return result

    def list_send_logs(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM send_log ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))
