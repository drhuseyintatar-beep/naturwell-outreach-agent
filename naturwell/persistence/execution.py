"""Review queue, orchestrated leads and execution intents (live-send claims).

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from ..models import (
    CampaignRecipient,
    EmailDraft,
    ExecutionIntent,
    OutreachReviewQueueItem,
)
from .common import now


class ExecutionMixin:

    def create_review_queue_item(self, item: OutreachReviewQueueItem) -> str:
        item_id = item.id or str(uuid4())
        c_at = item.created_at or now()
        u_at = item.updated_at or c_at
        v_issues = json.dumps(item.validation_issues or [])
        self._write(
            """
            INSERT INTO outreach_review_queue (
                id, draft_id, campaign_id, recipient_id, lead_id, priority_score,
                priority_band, status, validation_status, validation_issues, assigned_to,
                decision_by, decision_at, decision_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(draft_id) DO UPDATE SET
                priority_score = excluded.priority_score,
                priority_band = excluded.priority_band,
                status = excluded.status,
                validation_status = excluded.validation_status,
                validation_issues = excluded.validation_issues,
                updated_at = excluded.updated_at
            """,
            (
                item_id,
                item.draft_id,
                item.campaign_id,
                item.recipient_id,
                item.lead_id,
                item.priority_score,
                item.priority_band,
                item.status,
                item.validation_status,
                v_issues,
                item.assigned_to,
                item.decision_by,
                item.decision_at,
                item.decision_reason,
                c_at,
                u_at,
            ),
        )
        return item_id

    def get_review_queue_item(self, item_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM outreach_review_queue WHERE id = ?", (item_id,))
        if not row:
            raise KeyError("REVIEW_QUEUE_ITEM_NOT_FOUND")
        return row

    def get_review_queue_item_by_draft(self, draft_id: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM outreach_review_queue WHERE draft_id = ?", (draft_id,))

    def list_review_queue_items(
        self,
        status: str | None = None,
        campaign_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[sqlite3.Row]:
        conditions: list[str] = []
        params: list[Any] = []
        if status:
            conditions.append("status = ?")
            params.append(status)
        if campaign_id:
            conditions.append("campaign_id = ?")
            params.append(campaign_id)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"SELECT * FROM outreach_review_queue {where_clause} ORDER BY priority_score DESC, created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        return self._fetchall(query, tuple(params))

    def update_review_queue_item_status(
        self,
        item_id: str,
        status: str,
        actor: str,
        reason: str | None = None,
    ) -> None:
        row = self.get_review_queue_item(item_id)
        if not row:
            raise KeyError("REVIEW_QUEUE_ITEM_NOT_FOUND")
        now_ts = now()
        self._write(
            """
            UPDATE outreach_review_queue
            SET status = ?, decision_by = ?, decision_at = ?, decision_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, actor, now_ts, reason, now_ts, item_id),
        )

    def save_orchestrated_lead(
        self,
        recipient: CampaignRecipient,
        draft: EmailDraft,
        review_item: OutreachReviewQueueItem,
    ) -> None:
        norm_email = (recipient.email or "").strip().lower()
        if self.is_suppressed(norm_email):
            raise ValueError(f"RECIPIENT_SUPPRESSED: {norm_email}")

        conn = self._connection
        cursor = conn.cursor()
        curr_ts = now()
        try:
            cursor.execute("BEGIN IMMEDIATE")

            cursor.execute("SELECT id FROM discovery_candidates WHERE id = ?", (recipient.lead_id,))
            if cursor.fetchone():
                raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")

            rec_created = recipient.created_at or curr_ts
            rec_updated = recipient.updated_at or rec_created

            # 1. Recipient (mapped to real campaign_recipients schema)
            cursor.execute(
                """
                INSERT INTO campaign_recipients (
                    id, campaign_id, lead_id, email, company_name,
                    contact_name, status, created_at, updated_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    recipient.id,
                    recipient.campaign_id,
                    recipient.lead_id,
                    norm_email,
                    recipient.company_name,
                    recipient.contact_name,
                    recipient.status,
                    rec_created,
                    rec_updated,
                    recipient.last_error,
                ),
            )

            draft_created = draft.created_at or curr_ts
            draft_updated = draft.updated_at or draft_created

            # 2. Draft (mapped to real email_drafts schema + initial version row)
            cursor.execute(
                """
                INSERT INTO email_drafts (
                    id, campaign_id, recipient_id, lead_id, subject,
                    subject_variants, selected_subject, body_text, language,
                    personalization_context, status, version, created_at,
                    updated_at, approved_at, approved_by, approved_version,
                    approved_version_id, request_id, rejected_at, rejected_by,
                    rejection_reason, validation_status, validation_issues
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.id,
                    draft.campaign_id,
                    draft.recipient_id,
                    draft.lead_id,
                    draft.subject,
                    json.dumps(draft.subject_variants or []),
                    draft.selected_subject or draft.subject,
                    draft.body_text,
                    draft.language,
                    json.dumps(draft.personalization_context or {}),
                    draft.status,
                    draft.version,
                    draft_created,
                    draft_updated,
                    draft.approved_at,
                    draft.approved_by,
                    draft.approved_version,
                    draft.approved_version_id,
                    draft.request_id,
                    draft.rejected_at,
                    draft.rejected_by,
                    draft.rejection_reason,
                    review_item.validation_status or "passed",
                    json.dumps(review_item.validation_issues or []),
                ),
            )

            cursor.execute(
                """
                INSERT INTO email_draft_versions (
                    id, draft_id, version, subject, body_text,
                    change_summary, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    draft.id,
                    draft.version,
                    draft.subject,
                    draft.body_text,
                    "Initial orchestrated draft",
                    draft_created,
                    "orchestrator",
                ),
            )

            q_created = review_item.created_at or curr_ts
            q_updated = review_item.updated_at or q_created

            # 3. Review Item (all OutreachReviewQueueItem fields preserved)
            cursor.execute(
                """
                INSERT INTO outreach_review_queue (
                    id, draft_id, campaign_id, recipient_id, lead_id,
                    priority_score, priority_band, status,
                    validation_status, validation_issues,
                    assigned_to, decision_by, decision_at, decision_reason,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_item.id,
                    review_item.draft_id,
                    review_item.campaign_id,
                    review_item.recipient_id,
                    review_item.lead_id,
                    review_item.priority_score,
                    review_item.priority_band,
                    review_item.status,
                    review_item.validation_status,
                    json.dumps(review_item.validation_issues or []),
                    review_item.assigned_to,
                    review_item.decision_by,
                    review_item.decision_at,
                    review_item.decision_reason,
                    q_created,
                    q_updated,
                ),
            )

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        except ValueError:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def create_execution_intent(self, intent: ExecutionIntent) -> str:
        intent_id = intent.id or str(uuid4())
        curr_ts = now()
        e_snap = json.dumps(intent.eligibility_snapshot)
        self._write(
            """
            INSERT INTO execution_intents (
                id, campaign_id, recipient_id, draft_id, approval_id, created_at,
                status, policy_version, eligibility_snapshot, simulation_only,
                provider, idempotency_key, executed_at, error_code, requested_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                intent_id,
                intent.campaign_id,
                intent.recipient_id,
                intent.draft_id,
                intent.approval_id,
                intent.created_at or curr_ts,
                intent.status,
                intent.policy_version,
                e_snap,
                1 if intent.simulation_only else 0,
                intent.provider,
                intent.idempotency_key,
                intent.executed_at,
                intent.error_code,
                intent.requested_by
            ),
        )
        return intent_id

    def get_execution_intent(self, intent_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM execution_intents WHERE id = ?", (intent_id,))
        if not row:
            raise KeyError("EXECUTION_INTENT_NOT_FOUND")
        return row

    def get_execution_intent_by_idempotency_key(self, idempotency_key: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM execution_intents WHERE idempotency_key = ?", (idempotency_key,))

    def list_execution_intents(self, limit: int = 50, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall(
            "SELECT * FROM execution_intents ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )

    def get_or_create_execution_intent(self, intent: ExecutionIntent) -> tuple[sqlite3.Row, bool]:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            if intent.idempotency_key:
                cursor.execute(
                    "SELECT * FROM execution_intents WHERE idempotency_key = ?",
                    (intent.idempotency_key,)
                )
                row = cursor.fetchone()
                if row:
                    conn.rollback()
                    return row, False

            # Insert new
            intent_id = intent.id or str(uuid4())
            curr_ts = now()
            e_snap = json.dumps(intent.eligibility_snapshot)
            cursor.execute(
                """
                INSERT INTO execution_intents (
                    id, campaign_id, recipient_id, draft_id, approval_id, created_at,
                    status, policy_version, eligibility_snapshot, simulation_only,
                    provider, idempotency_key, executed_at, error_code, requested_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intent_id,
                    intent.campaign_id,
                    intent.recipient_id,
                    intent.draft_id,
                    intent.approval_id,
                    intent.created_at or curr_ts,
                    intent.status,
                    intent.policy_version,
                    e_snap,
                    1 if intent.simulation_only else 0,
                    intent.provider,
                    intent.idempotency_key,
                    intent.executed_at,
                    intent.error_code,
                    intent.requested_by
                )
            )
            # Fetch the newly inserted
            cursor.execute("SELECT * FROM execution_intents WHERE id = ?", (intent_id,))
            new_row = cursor.fetchone()
            conn.commit()
            return new_row, True
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            cursor.close()

    def claim_execution_intent_for_send(self, intent_id: str) -> bool:
        """Atomically reserve the right to transmit a live intent (no daily cap)."""
        return self.reserve_live_send(intent_id) is None

    def reserve_live_send(self, intent_id: str, daily_cap: int | None = None) -> str | None:
        """Atomically reserve the right to transmit a live intent.

        Returns None when the caller won the claim and may contact SMTP, else
        the blocking code: ``SEND_ALREADY_IN_PROGRESS`` or, when ``daily_cap``
        is given and that many live intents were created in the last 24 hours,
        ``DAILY_SEND_CAP_REACHED``. The cap is checked under the same write lock
        as the claim, so concurrent sends cannot overshoot it.

        Moves the intent to ``sending`` only if it is still ``created`` or
        ``eligible`` and no other intent for the same recipient is ``sending``
        or ``executed``. ``BEGIN IMMEDIATE`` takes SQLite's write lock before
        the check, so two concurrent requests cannot both pass it: exactly one
        caller gets True and may contact SMTP.
        """
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            cursor.execute("SELECT recipient_id, status FROM execution_intents WHERE id = ?", (intent_id,))
            row = cursor.fetchone()
            if not row or row["status"] not in ("created", "eligible"):
                conn.rollback()
                return "SEND_ALREADY_IN_PROGRESS"
            cursor.execute(
                """
                SELECT 1 FROM execution_intents
                WHERE recipient_id = ? AND id != ? AND status IN ('sending', 'executed')
                LIMIT 1
                """,
                (row["recipient_id"], intent_id),
            )
            if cursor.fetchone():
                conn.rollback()
                return "SEND_ALREADY_IN_PROGRESS"
            if daily_cap is not None:
                since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
                cursor.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM execution_intents
                    WHERE id != ? AND status IN ('sending', 'executed') AND created_at >= ?
                    """,
                    (intent_id, since),
                )
                if cursor.fetchone()["cnt"] >= daily_cap:
                    conn.rollback()
                    return "DAILY_SEND_CAP_REACHED"
            cursor.execute(
                "UPDATE execution_intents SET status = 'sending' WHERE id = ? AND status IN ('created', 'eligible')",
                (intent_id,),
            )
            claimed = cursor.rowcount == 1
            conn.commit()
            return None if claimed else "SEND_ALREADY_IN_PROGRESS"
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def update_execution_intent_status(
        self,
        intent_id: str,
        status: str,
        executed_at: str | None = None,
        error_code: str | None = None,
    ) -> None:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT status FROM execution_intents WHERE id = ?", (intent_id,))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                raise KeyError("EXECUTION_INTENT_NOT_FOUND")

            curr_status = row["status"]
            if curr_status == status:
                conn.rollback()
                return

            # Terminal states: simulated, executed, failed, cancelled, blocked
            terminal_states = {"simulated", "executed", "failed", "cancelled", "blocked"}
            if curr_status in terminal_states:
                conn.rollback()
                raise ValueError("TERMINAL_STATE_IMMUTABLE")

            # Validate transitions
            allowed = False
            if curr_status == "created" and status in ("eligible", "blocked", "cancelled"):
                allowed = True
            elif curr_status == "eligible" and status in ("simulated", "executed", "failed", "cancelled", "blocked"):
                allowed = True
            elif curr_status == "sending" and status in ("executed", "failed"):
                # Set only by claim_execution_intent_for_send; resolves to the SMTP outcome.
                allowed = True

            if not allowed:
                conn.rollback()
                raise ValueError("INVALID_STATE_TRANSITION")

            cursor.execute(
                """
                UPDATE execution_intents
                SET status = ?, executed_at = ?, error_code = ?
                WHERE id = ?
                """,
                (status, executed_at, error_code, intent_id)
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            cursor.close()
