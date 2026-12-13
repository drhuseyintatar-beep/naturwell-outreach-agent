"""Outreach campaigns, recipients, email drafts, versions and AI generations.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from ..logging import get_request_id
from ..models import (
    AIGenerationRecord,
    CampaignRecipient,
    EmailDraft,
    EmailDraftVersion,
    OutreachCampaign,
)
from .common import FAILED_VALIDATION_STATUSES, now


class OutreachMixin:

    # ========================================================================
    # Phase 4.2: Outreach Campaigns, Recipients, Drafts & Versioning
    # ========================================================================

    def create_outreach_campaign(self, campaign: OutreachCampaign, lead_ids: list[str] | None = None) -> str:
        """Transaction-safe creation of an outreach campaign and associated recipient records."""
        lead_ids = lead_ids or []
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            # Validate lead IDs
            seen_lead_ids: set[str] = set()
            seen_emails: set[str] = set()
            recipients_to_insert: list[tuple[str, str, str, str, str, str, str, str]] = []

            for lid in lead_ids:
                if lid in seen_lead_ids:
                    raise ValueError(f"DUPLICATE_LEAD_IN_CAMPAIGN: {lid}")
                seen_lead_ids.add(lid)

                # Check if this ID is a raw candidate
                cursor.execute("SELECT id, promoted_lead_id FROM discovery_candidates WHERE id = ?", (lid,))
                cand_row = cursor.fetchone()
                if cand_row:
                    raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")

                cursor.execute("SELECT * FROM leads WHERE id = ?", (lid,))
                lead_row = cursor.fetchone()
                if not lead_row:
                    raise ValueError(f"LEAD_NOT_FOUND: {lid}")

                email = (lead_row["contact_email"] or "").strip().lower()
                if not email:
                    raise ValueError(f"LEAD_MISSING_EMAIL: {lid}")
                if email in seen_emails:
                    raise ValueError(f"DUPLICATE_EMAIL_IN_CAMPAIGN: {email}")
                seen_emails.add(email)

                # Check suppression
                cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (email,))
                if cursor.fetchone():
                    raise ValueError(f"RECIPIENT_SUPPRESSED: {email}")

                rec_id = str(uuid4())
                company_name = lead_row["company_name"]
                contact_name = lead_row["contact_name"]
                recipients_to_insert.append((
                    rec_id,
                    campaign.id,
                    lid,
                    email,
                    company_name,
                    contact_name,
                    "queued",
                    curr_ts,
                ))

            # Insert campaign
            cursor.execute(
                """
                INSERT INTO outreach_campaigns (
                    id, name, description, market, language, status,
                    created_at, updated_at, created_by, approved_at, approved_by,
                    execution_enabled, send_kill_switch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign.id,
                    campaign.name,
                    campaign.description,
                    campaign.market,
                    campaign.language,
                    campaign.status,
                    campaign.created_at or curr_ts,
                    campaign.updated_at or curr_ts,
                    campaign.created_by,
                    campaign.approved_at,
                    campaign.approved_by,
                    1 if campaign.execution_enabled else 0,
                    1 if campaign.send_kill_switch else 0,
                ),
            )

            # Insert recipients
            for r_data in recipients_to_insert:
                cursor.execute(
                    """
                    INSERT INTO campaign_recipients (
                        id, campaign_id, lead_id, email, company_name,
                        contact_name, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (r_data[0], r_data[1], r_data[2], r_data[3], r_data[4], r_data[5], r_data[6], r_data[7], r_data[7]),
                )

            # Audit log
            self._insert_audit_cursor(
                cursor=cursor,
                action="campaign_created",
                entity_type="outreach_campaign",
                entity_id=campaign.id,
                actor=campaign.created_by,
                details={
                    "name": campaign.name,
                    "market": campaign.market,
                    "language": campaign.language,
                    "recipient_count": len(recipients_to_insert),
                },
                created_at=curr_ts,
            )

            for r_data in recipients_to_insert:
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="campaign_recipient_added",
                    entity_type="campaign_recipient",
                    entity_id=r_data[0],
                    actor=campaign.created_by,
                    details={
                        "campaign_id": campaign.id,
                        "lead_id": r_data[2],
                        "email": r_data[3],
                    },
                    created_at=curr_ts,
                )

            conn.commit()
            return campaign.id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_outreach_campaign(self, campaign_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM outreach_campaigns WHERE id = ?", (campaign_id,))
        if not row:
            raise KeyError(f"CAMPAIGN_NOT_FOUND: {campaign_id}")
        return row

    def list_outreach_campaigns(self, limit: int = 50, offset: int = 0, status: str | None = None) -> list[sqlite3.Row]:
        bounded_limit = min(max(1, limit), 100)
        if status:
            return self._fetchall(
                "SELECT * FROM outreach_campaigns WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM outreach_campaigns ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (bounded_limit, offset),
        )
    def update_outreach_campaign(
        self,
        campaign_id: str,
        name: str | None = None,
        description: str | None = None,
        market: str | None = None,
        language: str | None = None,
        execution_enabled: bool | None = None,
        send_kill_switch: bool | None = None,
        actor: str = "operator",
    ) -> sqlite3.Row:
        current = self.get_outreach_campaign(campaign_id)
        if current["status"] in ("completed", "cancelled"):
            raise ValueError(f"CANNOT_UPDATE_TERMINAL_CAMPAIGN: {current['status']}")

        updates: list[str] = []
        params: list[Any] = []
        changes: dict[str, Any] = {}

        if name is not None and name.strip():
            updates.append("name = ?")
            params.append(name.strip())
            changes["name"] = name.strip()
        if description is not None:
            updates.append("description = ?")
            params.append(description.strip() if description else None)
            changes["description"] = description
        if market is not None and market.strip():
            updates.append("market = ?")
            params.append(market.strip().upper())
            changes["market"] = market.strip().upper()
        if language is not None and language.strip():
            updates.append("language = ?")
            params.append(language.strip().lower())
            changes["language"] = language.strip().lower()
        if execution_enabled is not None:
            updates.append("execution_enabled = ?")
            params.append(1 if execution_enabled else 0)
            changes["execution_enabled"] = execution_enabled
        if send_kill_switch is not None:
            updates.append("send_kill_switch = ?")
            params.append(1 if send_kill_switch else 0)
            changes["send_kill_switch"] = send_kill_switch

        if not updates:
            return current

        curr_ts = now()
        updates.append("updated_at = ?")
        params.append(curr_ts)
        params.append(campaign_id)

        sql = f"UPDATE outreach_campaigns SET {', '.join(updates)} WHERE id = ?"
        self._write(sql, tuple(params))
        self.audit("campaign_updated", "outreach_campaign", campaign_id, actor=actor, **changes)
        return self.get_outreach_campaign(campaign_id)

    def change_outreach_campaign_status(self, campaign_id: str, new_status: str, actor: str = "operator") -> sqlite3.Row:
        valid_transitions = {
            "draft": {"review", "cancelled"},
            "review": {"approved", "draft", "cancelled"},
            "approved": {"running", "cancelled"},
            "running": {"paused", "completed"},
            "paused": {"running", "cancelled"},
            "completed": set(),
            "cancelled": set(),
        }

        current = self.get_outreach_campaign(campaign_id)
        current_status = current["status"]

        if current_status == new_status:
            return current

        allowed = valid_transitions.get(current_status, set())
        if new_status not in allowed:
            raise ValueError(f"INVALID_CAMPAIGN_STATUS_TRANSITION: {current_status} -> {new_status}")

        curr_ts = now()
        if new_status == "approved":
            self._write(
                "UPDATE outreach_campaigns SET status = ?, updated_at = ?, approved_at = ?, approved_by = ? WHERE id = ?",
                (new_status, curr_ts, curr_ts, actor, campaign_id),
            )
        else:
            self._write(
                "UPDATE outreach_campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, curr_ts, campaign_id),
            )

        self.audit(
            "campaign_status_changed",
            "outreach_campaign",
            campaign_id,
            actor=actor,
            from_status=current_status,
            to_status=new_status,
        )
        return self.get_outreach_campaign(campaign_id)

    def get_outreach_campaign_summary(self, campaign_id: str) -> dict[str, Any]:
        self.get_outreach_campaign(campaign_id)
        rows = self._fetchall(
            "SELECT status, COUNT(*) as count FROM campaign_recipients WHERE campaign_id = ? GROUP BY status",
            (campaign_id,),
        )
        status_counts = {r["status"]: r["count"] for r in rows}
        total = sum(status_counts.values())

        return {
            "campaign_id": campaign_id,
            "total_recipients": total,
            "queued": status_counts.get("queued", 0),
            "drafted": status_counts.get("drafted", 0),
            "in_review": status_counts.get("review", 0),
            "approved": status_counts.get("approved", 0),
            "simulated": status_counts.get("sent_simulated", 0),
            "rejected": status_counts.get("rejected", 0),
            "failed": status_counts.get("failed", 0),
        }

    # --- Campaign Recipients ---

    def add_campaign_recipient(self, recipient: CampaignRecipient) -> str:
        self.get_outreach_campaign(recipient.campaign_id)
        # Check if lead is a raw candidate
        cand = self._fetchone("SELECT id FROM discovery_candidates WHERE id = ?", (recipient.lead_id,))
        if cand:
            raise ValueError("CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")
        self.get_lead(recipient.lead_id)

        email = recipient.email.strip().lower()
        if self.is_suppressed(email):
            raise ValueError(f"RECIPIENT_SUPPRESSED: {email}")

        curr_ts = now()
        self._write(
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
                email,
                recipient.company_name,
                recipient.contact_name,
                recipient.status,
                recipient.created_at or curr_ts,
                recipient.updated_at or curr_ts,
                recipient.last_error,
            ),
        )
        self.audit(
            "campaign_recipient_added",
            "campaign_recipient",
            recipient.id,
            campaign_id=recipient.campaign_id,
            lead_id=recipient.lead_id,
            email=email,
        )
        return recipient.id

    def get_campaign_recipient(self, recipient_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM campaign_recipients WHERE id = ?", (recipient_id,))
        if not row:
            raise KeyError(f"RECIPIENT_NOT_FOUND: {recipient_id}")
        return row

    def get_campaign_recipient_by_email(self, campaign_id: str, email: str | None) -> sqlite3.Row | None:
        norm = self.normalize_email(email)
        if not norm:
            return None
        return self._fetchone(
            "SELECT * FROM campaign_recipients WHERE campaign_id = ? AND LOWER(email) = ?",
            (campaign_id, norm),
        )

    def list_campaign_recipients(
        self, campaign_id: str, limit: int = 100, offset: int = 0, status: str | None = None
    ) -> list[sqlite3.Row]:
        self.get_outreach_campaign(campaign_id)
        bounded_limit = min(max(1, limit), 200)
        if status:
            return self._fetchall(
                "SELECT * FROM campaign_recipients WHERE campaign_id = ? AND status = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
                (campaign_id, status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM campaign_recipients WHERE campaign_id = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
            (campaign_id, bounded_limit, offset),
        )

    def update_campaign_recipient_status(self, recipient_id: str, status: str, last_error: str | None = None) -> sqlite3.Row:
        current = self.get_campaign_recipient(recipient_id)
        valid_transitions = {
            "queued": {"drafted", "skipped"},
            "drafted": {"review"},
            "review": {"approved", "rejected", "skipped"},
            "approved": {"sent_simulated", "failed"},
            "sent_simulated": set(),
            "rejected": set(),
            "skipped": set(),
            "failed": set(),
        }
        current_status = current["status"]
        if current_status == status:
            return current

        allowed = valid_transitions.get(current_status, set())
        if status not in allowed:
            raise ValueError(f"INVALID_RECIPIENT_STATUS_TRANSITION: {current_status} -> {status}")

        curr_ts = now()
        self._write(
            "UPDATE campaign_recipients SET status = ?, updated_at = ?, last_error = ? WHERE id = ?",
            (status, curr_ts, last_error, recipient_id),
        )
        return self.get_campaign_recipient(recipient_id)

    # --- Email Drafts & Versioning ---

    def create_email_draft(self, draft: EmailDraft) -> str:
        """Create email draft and persist initial version 1."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            # Ensure recipient exists
            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft.recipient_id,))
            rec_row = cursor.fetchone()
            if not rec_row:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft.recipient_id}")

            # Check if draft already exists for this recipient
            cursor.execute("SELECT id FROM email_drafts WHERE recipient_id = ?", (draft.recipient_id,))
            existing = cursor.fetchone()
            if existing:
                raise ValueError(f"DRAFT_ALREADY_EXISTS_FOR_RECIPIENT: {draft.recipient_id}")

            variants_json = json.dumps(draft.subject_variants)
            context_json = json.dumps(draft.personalization_context)

            cursor.execute(
                """
                INSERT INTO email_drafts (
                    id, campaign_id, recipient_id, lead_id, subject,
                    subject_variants, selected_subject, body_text, language,
                    personalization_context, status, version, created_at,
                    updated_at, approved_at, approved_by, rejected_at,
                    rejected_by, rejection_reason, validation_status, validation_issues
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.id,
                    draft.campaign_id,
                    draft.recipient_id,
                    draft.lead_id,
                    draft.subject,
                    variants_json,
                    draft.selected_subject or draft.subject,
                    draft.body_text,
                    draft.language,
                    context_json,
                    draft.status,
                    draft.version,
                    draft.created_at or curr_ts,
                    draft.updated_at or curr_ts,
                    draft.approved_at,
                    draft.approved_by,
                    draft.rejected_at,
                    draft.rejected_by,
                    draft.rejection_reason,
                    draft.validation_status,
                    json.dumps(draft.validation_issues),
                ),
            )

            # Insert initial version 1
            ver_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO email_draft_versions (
                    id, draft_id, version, subject, body_text,
                    change_summary, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ver_id,
                    draft.id,
                    draft.version,
                    draft.subject,
                    draft.body_text,
                    "Initial draft generation",
                    curr_ts,
                    "system",
                ),
            )

            # Update recipient status to review
            if rec_row["status"] in ("queued", "drafted"):
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'review', updated_at = ? WHERE id = ?",
                    (curr_ts, draft.recipient_id),
                )

            # Audit log
            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_generated",
                entity_type="email_draft",
                entity_id=draft.id,
                actor="system",
                details={
                    "campaign_id": draft.campaign_id,
                    "recipient_id": draft.recipient_id,
                    "language": draft.language,
                    "version": draft.version,
                },
                created_at=curr_ts,
            )

            conn.commit()
            return draft.id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_email_draft(self, draft_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
        if not row:
            raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")
        return row

    def get_email_draft_by_recipient(self, recipient_id: str) -> sqlite3.Row | None:
        return self._fetchone("SELECT * FROM email_drafts WHERE recipient_id = ?", (recipient_id,))

    def list_email_drafts(
        self, campaign_id: str, limit: int = 100, offset: int = 0, status: str | None = None
    ) -> list[sqlite3.Row]:
        self.get_outreach_campaign(campaign_id)
        bounded_limit = min(max(1, limit), 200)
        if status:
            return self._fetchall(
                "SELECT * FROM email_drafts WHERE campaign_id = ? AND status = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
                (campaign_id, status, bounded_limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM email_drafts WHERE campaign_id = ? ORDER BY created_at ASC, id ASC LIMIT ? OFFSET ?",
            (campaign_id, bounded_limit, offset),
        )

    def update_email_draft(
        self,
        draft_id: str,
        subject: str | None = None,
        selected_subject: str | None = None,
        body_text: str | None = None,
        change_summary: str | None = None,
        actor: str = "operator",
        force_new_version: bool = False,
    ) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            current = cursor.fetchone()
            if not current:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if current["status"] == "simulated":
                raise ValueError("CANNOT_EDIT_SIMULATED_DRAFT")

            cur_subject = current["subject"]
            cur_body = current["body_text"]
            cur_selected = current["selected_subject"]
            cur_ver = current["version"]

            new_subject = subject.strip() if subject is not None else cur_subject
            new_body = body_text if body_text is not None else cur_body
            new_selected = selected_subject.strip() if selected_subject is not None else (new_subject if subject is not None else cur_selected)

            content_changed = (new_subject != cur_subject) or (new_body != cur_body) or force_new_version

            if content_changed:
                next_version = cur_ver + 1
                new_status = "edited" if current["status"] != "review" else "review"
                # If was approved or rejected, moving to review/edited
                if current["status"] in ("approved", "rejected"):
                    new_status = "edited"

                cursor.execute(
                    """
                    UPDATE email_drafts
                    SET subject = ?, selected_subject = ?, body_text = ?,
                        version = ?, status = ?, approved_at = NULL, approved_by = NULL,
                        approved_version = NULL, approved_version_id = NULL,
                        validation_status = 'pending', validation_issues = '[]', updated_at = ?
                    WHERE id = ?
                    """,
                    (new_subject, new_selected, new_body, next_version, new_status, curr_ts, draft_id),
                )

                # Persist new version
                ver_id = str(uuid4())
                cursor.execute(
                    """
                    INSERT INTO email_draft_versions (
                        id, draft_id, version, subject, body_text,
                        change_summary, created_at, created_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ver_id,
                        draft_id,
                        next_version,
                        new_subject,
                        new_body,
                        change_summary or "Draft content updated",
                        curr_ts,
                        actor,
                    ),
                )

                # Update recipient status if was approved/rejected
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'review', updated_at = ? WHERE id = ?",
                    (curr_ts, current["recipient_id"]),
                )

                # Audit logs
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_updated",
                    entity_type="email_draft",
                    entity_id=draft_id,
                    actor=actor,
                    details={"version": next_version, "summary": change_summary},
                    created_at=curr_ts,
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_version_created",
                    entity_type="email_draft_version",
                    entity_id=ver_id,
                    actor=actor,
                    details={"draft_id": draft_id, "version": next_version},
                    created_at=curr_ts,
                )
            elif new_selected != cur_selected:
                cursor.execute(
                    "UPDATE email_drafts SET selected_subject = ?, updated_at = ? WHERE id = ?",
                    (new_selected, curr_ts, draft_id),
                )
                self._insert_audit_cursor(
                    cursor=cursor,
                    action="draft_updated",
                    entity_type="email_draft",
                    entity_id=draft_id,
                    actor=actor,
                    details={"selected_subject": new_selected},
                    created_at=curr_ts,
                )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def create_email_draft_version(self, version: EmailDraftVersion) -> str:
        curr_ts = now()
        self._write(
            """
            INSERT INTO email_draft_versions (
                id, draft_id, version, subject, body_text,
                change_summary, created_at, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version.id,
                version.draft_id,
                version.version,
                version.subject,
                version.body_text,
                version.change_summary,
                version.created_at or curr_ts,
                version.created_by,
            ),
        )
        self.audit(
            "draft_version_created",
            "email_draft_version",
            version.id,
            actor=version.created_by,
            draft_id=version.draft_id,
            version=version.version,
        )
        return version.id

    def list_email_draft_versions(self, draft_id: str) -> list[sqlite3.Row]:
        self.get_email_draft(draft_id)
        return self._fetchall(
            "SELECT * FROM email_draft_versions WHERE draft_id = ? ORDER BY version ASC",
            (draft_id,),
        )

    def approve_email_draft(self, draft_id: str, actor: str) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] == "approved":
                conn.commit()
                return draft

            if draft["status"] not in ("generated", "edited", "review"):
                raise ValueError(f"INVALID_DRAFT_STATUS_FOR_APPROVAL: {draft['status']}")

            if not (draft["subject"] or "").strip():
                raise ValueError("CANNOT_APPROVE_EMPTY_SUBJECT")
            if not (draft["body_text"] or "").strip():
                raise ValueError("CANNOT_APPROVE_EMPTY_BODY")

            # Check Hallucination / Validation guard
            val_status = draft["validation_status"] if "validation_status" in draft.keys() else "pending"
            if val_status in FAILED_VALIDATION_STATUSES:
                issues = draft["validation_issues"] if "validation_issues" in draft.keys() else "[]"
                raise ValueError(f"CANNOT_APPROVE_FAILED_VALIDATION: Draft failed hallucination validation: {issues}")

            # Check suppression
            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft["recipient_id"],))
            rec = cursor.fetchone()
            if not rec:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft['recipient_id']}")

            cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (rec["email"].lower(),))
            if cursor.fetchone():
                raise ValueError(f"RECIPIENT_SUPPRESSED: {rec['email']}")

            # Resolve matching draft version ID
            cursor.execute(
                "SELECT id FROM email_draft_versions WHERE draft_id = ? AND version = ?",
                (draft_id, draft["version"]),
            )
            ver_row = cursor.fetchone()
            ver_id = ver_row["id"] if ver_row else None
            req_id = get_request_id()

            cursor.execute(
                """
                UPDATE email_drafts
                SET status = 'approved', approved_at = ?, approved_by = ?,
                    approved_version = ?, approved_version_id = ?, request_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (curr_ts, actor, draft["version"], ver_id, req_id, curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'approved', updated_at = ? WHERE id = ?",
                (curr_ts, draft["recipient_id"]),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_approved",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={
                    "recipient_id": draft["recipient_id"],
                    "approved_version": draft["version"],
                    "approved_version_id": ver_id,
                },
                created_at=curr_ts,
                request_id=req_id,
            )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def reject_email_draft(self, draft_id: str, actor: str, reason: str) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] == "rejected":
                conn.commit()
                return draft

            if draft["status"] == "simulated":
                raise ValueError("CANNOT_REJECT_SIMULATED_DRAFT")

            cursor.execute(
                """
                UPDATE email_drafts
                SET status = 'rejected', rejected_at = ?, rejected_by = ?,
                    rejection_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (curr_ts, actor, reason, curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'rejected', updated_at = ?, last_error = ? WHERE id = ?",
                (curr_ts, f"Draft rejected: {reason}", draft["recipient_id"]),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="draft_rejected",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={"reason": reason, "recipient_id": draft["recipient_id"]},
                created_at=curr_ts,
            )

            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def simulate_send_email_draft(self, draft_id: str, actor: str = "operator") -> dict[str, Any]:
        """Test-mode send simulation. Real SMTP is NEVER invoked."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()

            cursor.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,))
            draft = cursor.fetchone()
            if not draft:
                raise KeyError(f"DRAFT_NOT_FOUND: {draft_id}")

            if draft["status"] != "approved":
                raise ValueError(f"APPROVAL_REQUIRED_BEFORE_SIMULATION: current status is {draft['status']}")

            if "approved_version" in draft.keys() and draft["approved_version"] is not None:
                if draft["approved_version"] != draft["version"]:
                    raise ValueError(
                        f"APPROVAL_VERSION_MISMATCH: Draft was approved for version {draft['approved_version']} but current version is {draft['version']}"
                    )

            cursor.execute("SELECT * FROM campaign_recipients WHERE id = ?", (draft["recipient_id"],))
            rec = cursor.fetchone()
            if not rec:
                raise KeyError(f"RECIPIENT_NOT_FOUND: {draft['recipient_id']}")

            recipient_email = rec["email"].strip().lower()

            cursor.execute("SELECT email FROM suppressions WHERE LOWER(email) = ?", (recipient_email,))
            if cursor.fetchone():
                cursor.execute(
                    "UPDATE campaign_recipients SET status = 'failed', last_error = 'RECIPIENT_SUPPRESSED', updated_at = ? WHERE id = ?",
                    (curr_ts, draft["recipient_id"]),
                )
                conn.commit()
                raise ValueError(f"RECIPIENT_SUPPRESSED: {recipient_email}")

            cursor.execute(
                "UPDATE email_drafts SET status = 'simulated', updated_at = ? WHERE id = ?",
                (curr_ts, draft_id),
            )

            cursor.execute(
                "UPDATE campaign_recipients SET status = 'sent_simulated', updated_at = ? WHERE id = ?",
                (curr_ts, draft["recipient_id"]),
            )

            # Insert send log entry
            log_id = str(uuid4())
            cursor.execute(
                """
                INSERT INTO send_log (
                    id, draft_id, lead_id, recipient, mode, status, error_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (log_id, draft_id, draft["lead_id"], recipient_email, "simulated", "sent_simulated", None, curr_ts),
            )

            msg_id = f"sim-{uuid4()}"
            self._insert_audit_cursor(
                cursor=cursor,
                action="outreach_send_simulated",
                entity_type="email_draft",
                entity_id=draft_id,
                actor=actor,
                details={
                    "campaign_id": draft["campaign_id"],
                    "recipient_id": draft["recipient_id"],
                    "recipient": recipient_email,
                    "message_id": msg_id,
                    "simulated_version": draft["version"],
                },
                created_at=curr_ts,
            )

            conn.commit()
            return {
                "simulation": True,
                "sent": False,
                "recipient": recipient_email,
                "message_id": msg_id,
                "draft_id": draft_id,
                "timestamp": curr_ts,
            }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    # =========================================================================
    # Phase 4.3: AI Outreach Intelligence Engine Methods
    # =========================================================================

    def create_ai_generation_record(self, record: AIGenerationRecord) -> str:
        """Persists an AI generation record and links it to the email draft."""
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()
            rec_id = record.id or str(uuid4())

            cursor.execute(
                """
                INSERT INTO ai_generation_records (
                    id, draft_id, campaign_id, recipient_id, lead_id, provider, model,
                    prompt_version, subject_variants, body_text, personalization_context,
                    evidence_references, confidence_score, validation_status, validation_issues,
                    status, error_message, created_at, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    record.draft_id,
                    record.campaign_id,
                    record.recipient_id,
                    record.lead_id,
                    record.provider,
                    record.model,
                    record.prompt_version,
                    json.dumps(record.subject_variants),
                    record.body_text,
                    json.dumps(record.personalization_context),
                    json.dumps(record.evidence_references),
                    record.confidence_score,
                    record.validation_status,
                    json.dumps(record.validation_issues),
                    record.status,
                    record.error_message,
                    record.created_at or curr_ts,
                    record.created_by,
                ),
            )

            # Update email draft with latest validation status and AI link
            cursor.execute(
                """
                UPDATE email_drafts
                SET ai_generation_id = ?, validation_status = ?, validation_issues = ?, updated_at = ?
                WHERE id = ?
                """,
                (rec_id, record.validation_status, json.dumps(record.validation_issues), curr_ts, record.draft_id),
            )

            self._insert_audit_cursor(
                cursor=cursor,
                action="ai_generation_completed",
                entity_type="email_draft",
                entity_id=record.draft_id,
                actor=record.created_by,
                details={
                    "generation_id": rec_id,
                    "campaign_id": record.campaign_id,
                    "provider": record.provider,
                    "model": record.model,
                    "prompt_version": record.prompt_version,
                    "validation_status": record.validation_status,
                    "confidence_score": record.confidence_score,
                },
                created_at=curr_ts,
            )

            conn.commit()
            return rec_id
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def get_ai_generation_record(self, record_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM ai_generation_records WHERE id = ?", (record_id,))
        if not row:
            raise KeyError(f"AI_GENERATION_RECORD_NOT_FOUND: {record_id}")
        return row

    def get_latest_ai_generation_for_draft(self, draft_id: str) -> sqlite3.Row | None:
        return self._fetchone(
            "SELECT * FROM ai_generation_records WHERE draft_id = ? ORDER BY created_at DESC LIMIT 1",
            (draft_id,),
        )

    def list_ai_generations_for_draft(self, draft_id: str) -> list[sqlite3.Row]:
        return self._fetchall(
            "SELECT * FROM ai_generation_records WHERE draft_id = ? ORDER BY created_at DESC",
            (draft_id,),
        )

    def count_ai_generations_for_draft(self, draft_id: str) -> int:
        row = self._fetchone("SELECT COUNT(*) AS count FROM ai_generation_records WHERE draft_id = ?", (draft_id,))
        return row["count"] if row else 0

    def count_ai_generations_for_campaign(self, campaign_id: str) -> int:
        row = self._fetchone("SELECT COUNT(*) AS count FROM ai_generation_records WHERE campaign_id = ?", (campaign_id,))
        return row["count"] if row else 0

    def update_email_draft_validation(
        self, draft_id: str, validation_status: str, validation_issues: list[str]
    ) -> sqlite3.Row:
        conn = self._connection
        cursor = conn.cursor()
        try:
            cursor.execute("BEGIN IMMEDIATE;")
            curr_ts = now()
            cursor.execute(
                """
                UPDATE email_drafts
                SET validation_status = ?, validation_issues = ?, updated_at = ?
                WHERE id = ?
                """,
                (validation_status, json.dumps(validation_issues), curr_ts, draft_id),
            )
            self._insert_audit_cursor(
                cursor=cursor,
                action="ai_generation_validated",
                entity_type="email_draft",
                entity_id=draft_id,
                actor="operator",
                details={"validation_status": validation_status, "issues": validation_issues},
                created_at=curr_ts,
            )
            conn.commit()
            return self.get_email_draft(draft_id)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()
